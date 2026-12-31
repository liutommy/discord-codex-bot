#!/usr/bin/python3 -I
"""Guest side of an agent VM. PID 1 mounts, reaps and ends with its child; the child serves the
host.

The member's commands run as root in a chroot: the image underneath, the member's disk on top. This
program stays on the read-only image, so a member who breaks their system does not break the
channel. The wall is the VM, not the chroot.

Channel:  AF_VSOCK port 1024, one connection, only from CID 2 (the host). The agent speaks first:
          WSAGENT2
Request:  u32 json_len, u32 stdin_len, json {id, op, ...}, stdin
Reply:    REPLY header (nonce, status, a job runs, exit, truncated, quiet_s, run_s, n_out, n_err),
          out, err
The host asks at least every few seconds. HOST_S without a request means that it is gone, and the
VM ends.
"""

import ctypes
import json
import os
import socket
import struct
import subprocess
import sys
import threading
import time

DISK, ROOT, CGROUPS = "/disk", "/member", "/sys/fs/cgroup"
MODULES = "/usr/lib/agentvm-modules"
PORT, BANNER = 1024, b"WSAGENT2"
FIRST_S, HOST_S = 2, 60
REPLY = struct.Struct(">16sB?i?IIII")
OK, RUNNING, TIMED_OUT, DISK_BROKEN, NO_JOB, OTHER_JOB = range(6)
FINIT_MODULE = 273  # arm64
POWER_OFF = 0x4321FEDC
EEXIST, EBUSY = 17, 16
BIND = 4096
KEEP = 32768  # bytes of a job's output kept from its start, and again from its end
ENV = {
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
    "HOME": "/work",
    "LANG": "C.UTF-8",
    "TERM": "dumb",
    "DEBIAN_FRONTEND": "noninteractive",
    "PIP_BREAK_SYSTEM_PACKAGES": "1",
    "PLAYWRIGHT_BROWSERS_PATH": "/opt/browsers",
}
# $1 is the cgroup. It is entered before the chroot, so every process of the member is in it.
ENTER = 'echo 0 > "$1/cgroup.procs" && shift && exec chroot "$@"'
PUT = 'mkdir -p -- "$(dirname -- "$1")" && cat > "$1.part" && mv -T -- "$1.part" "$1"'
libc = ctypes.CDLL(None, use_errno=True)


def mount(src, dst, kind="", flags=0, data=""):
    os.makedirs(dst, exist_ok=True)
    if libc.mount(src.encode(), dst.encode(), kind.encode(), flags, data.encode()):
        raise OSError(ctypes.get_errno(), f"mount {dst}")


def sh(*argv):
    done = subprocess.run(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT
    )
    with open("/run/boot.log", "ab") as f:
        f.write(b"$ %s -> %d\n%s" % (" ".join(argv).encode(), done.returncode, done.stdout))
    return done.returncode


def boot_words():
    """The kernel command line as {word: value}. The host writes it."""
    with open("/proc/cmdline") as f:
        return dict((word.split("=", 1) + [""])[:2] for word in f.read().split())


def load_modules():
    with open(f"{MODULES}/order") as f:
        names = f.read().split()
    for name in names:
        with open(f"{MODULES}/{name}", "rb") as f:
            if libc.syscall(FINIT_MODULE, f.fileno(), b"", 0) and ctypes.get_errno() != EEXIST:
                print(f"agent: {name}: errno {ctypes.get_errno()}", file=sys.stderr, flush=True)


def write(path, value):
    with open(path, "w") as f:
        f.write(str(value))


def init():
    os.environ["PATH"] = ENV["PATH"]
    for args in (
        ("proc", "/proc", "proc", 14),
        ("sys", "/sys", "sysfs", 14),
        ("dev", "/dev", "devtmpfs", 2),
        ("devpts", "/dev/pts", "devpts", 10, "mode=620,ptmxmode=666"),
        ("shm", "/dev/shm", "tmpfs", 6),
        ("run", "/run", "tmpfs", 6, "mode=755"),
        ("cg", CGROUPS, "cgroup2", 14),
    ):
        try:
            mount(*args)
        except OSError as e:
            if e.errno != EBUSY:  # devtmpfs is already mounted by the kernel
                raise
    for fd in (0, 1, 2):  # vfkit gives this VM no console, so these may be closed, and
        try:  # then the channel would become the stderr of some command
            os.fstat(fd)
        except OSError:
            os.set_inheritable(os.open("/dev/null", os.O_RDWR), True)
    load_modules()
    write(f"{CGROUPS}/cgroup.subtree_control", "+pids +memory")
    memory = os.sysconf("SC_PAGE_SIZE") * os.sysconf("SC_PHYS_PAGES") * 85 // 100
    os.mkdir(f"{CGROUPS}/member")
    write(f"{CGROUPS}/member/pids.max", 4096)
    write(f"{CGROUPS}/member/memory.max", memory)
    words = boot_words()
    socket.sethostname("workspace")
    sh("ip", "link", "set", "lo", "up")
    if "ws.ip" in words:
        # The network is IPv4 only. An IPv6 address of its own would become valid a second after
        # the boot, and Chromium then ends every request with ERR_NETWORK_CHANGED.
        write("/proc/sys/net/ipv6/conf/eth0/disable_ipv6", 1)
        sh("ip", "addr", "add", words["ws.ip"], "dev", "eth0")
        sh("ip", "link", "set", "eth0", "up")
        sh("ip", "route", "add", "default", "via", words["ws.gateway"])
    return mount_member(words.get("ws.image", "none"))


def mount_member(image):
    """The member's disk holds work/, their files, and system/<image>/, what they changed in the
    system. Changes made on top of another image do not fit this one and are dropped; the files
    stay."""
    with open("/dev/vdb", "rb") as d:
        blank = not any(d.read(65536))
        kb = d.seek(0, os.SEEK_END) // 1024
    if blank:  # the last 4 KB stay zero, the host checks that before a boot
        sh("mke2fs", "-q", "-t", "ext4", "-m", "0", "/dev/vdb", f"{kb - 4}k")
    elif sh("e2fsck", "-p", "/dev/vdb") >= 4:
        return False  # never wipes by itself: the caller must reset
    try:
        mount("/dev/vdb", DISK, "ext4", 0, "errors=remount-ro")
    except OSError:
        return False
    system = f"{DISK}/system/{image}"
    if os.path.isdir(f"{DISK}/system"):
        for name in os.listdir(f"{DISK}/system"):
            if name != image:
                sh("rm", "-rf", "--one-file-system", f"{DISK}/system/{name}")
    sh("rm", "-rf", "--one-file-system", f"{DISK}/tmp")
    for path, mode in (
        (f"{system}/upper", 0o755),
        (f"{system}/scratch", 0o755),
        (f"{DISK}/work", 0o755),
        (f"{DISK}/tmp", 0o1777),
    ):
        os.makedirs(path, exist_ok=True)
        os.chmod(path, mode)
    mount(
        "overlay",
        ROOT,
        "overlay",
        0,
        f"lowerdir=/,upperdir={system}/upper,workdir={system}/scratch",
    )
    mount(f"{DISK}/work", f"{ROOT}/work", flags=BIND)
    mount(f"{DISK}/tmp", f"{ROOT}/tmp", flags=BIND)
    for name in ("proc", "sys", "dev", "dev/pts", "dev/shm"):
        mount(f"/{name}", f"{ROOT}/{name}", flags=BIND)
    mount("run", f"{ROOT}/run", "tmpfs", 6, "mode=755")
    return True


def member(*argv):
    """argv as a command in the member's system, started in /work."""
    return [
        "/bin/sh",
        "-c",
        ENTER,
        "enter",
        f"{CGROUPS}/member",
        ROOT,
        "/usr/bin/env",
        "-C",
        "/work",
        *argv,
    ]


class Output:
    """The first and the last KEEP bytes of a stream, and when it last grew."""

    def __init__(self):
        self.head, self.tail, self.size, self.grew = bytearray(), bytearray(), 0, time.monotonic()

    def add(self, chunk):
        self.size += len(chunk)
        self.grew = time.monotonic()
        room = KEEP - len(self.head)
        self.head += chunk[:room]
        self.tail += chunk[room:]
        del self.tail[:-KEEP]

    def text(self):
        left_out = self.size - len(self.head) - len(self.tail)
        gap = b"\n[... %d bytes left out ...]\n" % left_out if left_out else b""
        return bytes(self.head) + gap + bytes(self.tail), bool(left_out)


class Job:
    """One command of the member. It has no time limit: it ends by itself or with the VM."""

    def __init__(self, name, cmd, sync):
        self.name, self.sync = name, sync
        self.output, self.lock = Output(), threading.Lock()
        self.code, self.status = None, RUNNING
        self.started = self.ended = time.monotonic()
        self.proc = subprocess.Popen(
            member("/bin/bash", "-c", cmd),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            env=ENV,
            start_new_session=True,
        )
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()
        threading.Thread(target=self._wait, daemon=True).start()

    def _read(self):
        """Reads until nobody holds the pipe: a server left in the background must not die of a
        closed one."""
        while chunk := os.read(self.proc.stdout.fileno(), 65536):
            with self.lock:
                if self.status == RUNNING:
                    self.output.add(chunk)
        self.proc.stdout.close()

    def _wait(self):
        code = self.proc.wait()
        self.reader.join(0.2)  # what the command wrote last
        synced = self.sync()  # ended means on disk, so the VM can be killed any time
        with self.lock:
            self.code, self.status, self.ended = (
                code,
                OK if synced else DISK_BROKEN,
                time.monotonic(),
            )

    def report(self):
        with self.lock:
            out, truncated = self.output.text()
            now = time.monotonic() if self.status == RUNNING else self.ended
            return {
                "status": self.status,
                "code": self.code or 0,
                "truncated": truncated,
                "out": out,
                "quiet_s": int(now - self.output.grew),
                "run_s": int(now - self.started),
            }


def newest(listing, cap):
    """The rows of `files`, last changed first, as many as fit: a longer reply ends the VM."""
    rows = sorted(
        listing.split(b"\0")[:-1], key=lambda row: float(row.split(b" ", 2)[1]), reverse=True
    )
    fits = b"".join(row + b"\0" for row in rows)[:cap]
    return fits[: fits.rfind(b"\0") + 1]


class Agent:
    def __init__(self, mounted, work):
        self.mounted, self.work, self.job = mounted, work, None

    def sync(self):
        return libc.syncfs(self.work) == 0

    def busy(self):
        return self.job is not None and self.job.status == RUNNING

    def answer(self, request, stdin):
        op = request["op"]
        if not self.mounted:
            return {"status": DISK_BROKEN}
        if op == "ping":
            return {"status": OK}
        if op == "sync":
            return {"status": OK if self.sync() else DISK_BROKEN}
        if op == "start":
            if self.job is None or self.job.name != request["job"]:  # sent twice means run once
                if self.busy():
                    return {"status": OTHER_JOB}
                self.job = Job(request["job"], request["cmd"], self.sync)
            return {"status": OK}
        if op == "poll":
            if self.job is None or self.job.name != request["job"]:
                return {"status": NO_JOB}
            return self.job.report()
        argv = {
            "put": ["/bin/sh", "-c", PUT, "put", request.get("path", "")],
            "get": ["head", "-c", str(request.get("cap", 0)), "--", request.get("path", "")],
            "files": ["find", "out", "-maxdepth", "1", "-type", "f", "-printf", "%s %T@ %f\\0"],
        }[op]
        reply = self.run(argv, stdin, request["timeout"])
        if op == "put" and not self.sync():
            return {"status": DISK_BROKEN}
        if op == "files" and "out" in reply:
            reply["out"] = newest(reply["out"], request["cap"])
        return reply

    def run(self, argv, stdin, timeout):
        """A short command of the host's own, whose output it bounds itself."""
        try:
            done = subprocess.run(
                member(*argv), input=stdin, capture_output=True, timeout=timeout, env=ENV
            )
        except subprocess.TimeoutExpired:
            return {"status": TIMED_OUT}
        return {
            "status": OK,
            "code": done.returncode,
            "out": done.stdout,
            "err": done.stderr[:2000],
        }

    def serve(self, conn, request):
        while request is not None:
            fields, stdin = request
            reply = {
                "status": OK,
                "code": 0,
                "truncated": False,
                "quiet_s": 0,
                "run_s": 0,
                "out": b"",
                "err": b"",
                **self.answer(fields, stdin),
            }
            conn.sendall(
                REPLY.pack(
                    bytes.fromhex(fields["id"]),
                    reply["status"],
                    self.busy(),
                    reply["code"],
                    reply["truncated"],
                    reply["quiet_s"],
                    reply["run_s"],
                    len(reply["out"]),
                    len(reply["err"]),
                )
                + reply["out"]
                + reply["err"]
            )
            request = read_request(conn)


def read_exactly(conn, n):
    """n bytes, or None if the connection ended or stayed silent."""
    got = bytearray()
    while len(got) < n:
        try:
            chunk = conn.recv(min(n - len(got), 65536))
        except OSError:
            return None
        if not chunk:
            return None
        got += chunk
    return bytes(got)


def read_request(conn):
    sizes = read_exactly(conn, 8)
    if sizes is None:
        return None
    n_json, n_stdin = struct.unpack(">II", sizes)
    body = read_exactly(conn, n_json + n_stdin)
    if body is None:
        return None
    return json.loads(body[:n_json]), body[n_json:]


def accept_host(listener):
    """The host's connection and its first request. A connection that drops or stays silent before
    that counts for nothing: the host may have given up on it without us being told."""
    while True:
        conn, (cid, _) = listener.accept()
        if cid != socket.VMADDR_CID_HOST:
            conn.close()
            continue
        conn.settimeout(FIRST_S)
        try:
            conn.sendall(BANNER)
        except OSError:
            conn.close()
            continue
        request = read_request(conn)
        if request is not None:
            conn.settimeout(HOST_S)
            return conn, request
        conn.close()


def main():
    mounted = init()
    listener = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
    listener.bind((socket.VMADDR_CID_ANY, PORT))
    listener.listen(16)
    child = os.fork()
    if not child:
        conn, request = accept_host(listener)
        # From here on member code can run. Nobody else gets in, and the port stays taken by a
        # socket that does not listen.
        listener.close()
        guard = socket.socket(socket.AF_VSOCK, socket.SOCK_STREAM)
        guard.bind((socket.VMADDR_CID_ANY, PORT))
        # Kept open, so that no failed write between two syncs goes unseen.
        Agent(mounted, os.open(DISK if mounted else "/", os.O_RDONLY)).serve(conn, request)
        return
    listener.close()
    while os.wait()[0] != child:  # reap orphans; if the agent ends, the VM ends
        pass
    libc.reboot(POWER_OFF)


if __name__ == "__main__":
    main()
