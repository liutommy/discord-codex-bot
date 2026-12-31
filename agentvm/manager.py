#!/usr/bin/env python3
"""Runs the agent VMs on the Mac: one workspace per member, a few VMs at a time. Usage: manager.py
CONFIG.json

POST /start /poll /put /get /files /stop /reset on 127.0.0.1, bearer secret, JSON in and out. `ws`
is the member's Discord ID; the caller says nothing else about the VM. Every end of a VM is a
SIGKILL of vfkit, then a wait until nobody has its disk open. Python 3.9, standard library only. See
README.md."""

import base64
import collections
import fcntl
import hashlib
import hmac
import json
import os
import re
import select
import shutil
import signal
import socket
import struct
import subprocess
import sys
import threading
import time
import traceback
from collections import namedtuple
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

MACOS = sys.platform == "darwin"

# ---- operator config: read once from a file, no caller can set any of it -------------------------
REQUIRED = ["state", "secret_file", "vfkit", "net", "kernel", "initrd", "base"]
DEFAULTS = {
    "deny_file": "",  # further addresses that the VMs may not reach, see net/
    "copies": "",  # a folder on the volume of `state` for a daily copy of each disk; empty = none
    "port": 8099,
    "max_conns": 16,
    "max_vms": 2,
    "max_workspaces": 10,
    "disk_mb": 10240,
    "mem_mb": 3072,
    "cpus": 2,
    "boot_s": 30,
    "file_s": 20,
    "idle_s": 300,  # a VM without a job and without requests ends after this
    "unwatched_s": 900,  # a job that nobody polls ends after this, because its caller is gone
    "ping_s": 5,  # how long a VM may go without a request before the manager sends one
    "answer_s": 30,  # for an answer to a request that needs no time by itself
    "wait_s": 3,  # how long a request waits for the one before it in the same workspace
    "release_s": 5,  # how long a killed VM may keep its disk open
    "max_file": 50_000_000,
    "min_free_gb": 25,
    "max_pressure": 1,
}
Config = namedtuple("Config", REQUIRED + list(DEFAULTS), defaults=DEFAULTS.values())
WS = re.compile(r"[0-9]{1,20}")
SIZE = re.compile(r"[0-9]{1,15}")  # from the guest, and converting a longer one costs seconds


def load_config(path):
    with open(path) as f:
        cfg = Config(**json.load(f))
    cfg = cfg._replace(
        state=os.path.realpath(cfg.state)
    )  # one spelling: leftover VMs are found by this path
    # vfkit splits its options at ",", reads the socket path as a URL and strips quotes. Plain paths
    # avoid all of that.
    for name in ("state", "vfkit", "net", "kernel", "initrd", "base"):
        path = getattr(cfg, name)
        if not re.fullmatch(r"/[A-Za-z0-9._/-]+", path):
            raise SystemExit(
                f"{name}: only an absolute path of letters, digits and . _ / - is accepted"
            )
        if name != "state" and not os.path.isfile(path):
            raise SystemExit(f"{name}: no file {path}")
    if cfg.copies and not os.path.isabs(cfg.copies):
        raise SystemExit("copies: only an absolute path is accepted")
    if (
        len(run_path(cfg, "9" * 20, "net")) > 90
    ):  # macOS allows 103 bytes, and vfkit adds a name of its own to it
        raise SystemExit("state: the path is too long for the sockets in it")
    return cfg


# ---- command lines -------------------------------------------------------------------------------
def run_path(cfg, ws, kind):
    return f"{cfg.state}/run/{ws}.{kind}"


def vfkit_argv(cfg, ws, disk, image):
    cmdline = (
        "root=/dev/vda ro rootfstype=ext4 init=/usr/sbin/agent panic=-1 quiet net.ifnames=0 "
        f"ws.ip=192.168.127.2/24 ws.gateway=192.168.127.1 ws.image={image}"
    )
    return [
        cfg.vfkit,
        "--cpus",
        str(cfg.cpus),
        "--memory",
        str(cfg.mem_mb),
        "--bootloader",
        f'linux,kernel={cfg.kernel},initrd={cfg.initrd},cmdline="{cmdline}"',
        "--device",
        f"virtio-blk,path={cfg.base},readonly",
        "--device",
        f"virtio-blk,path={disk}",
        "--device",
        f"virtio-vsock,port=1024,socketURL={run_path(cfg, ws, 'vm')},connect",
        "--device",
        f"virtio-net,unixSocketPath={run_path(cfg, ws, 'net')},mac=5a:94:ef:e4:0c:ee",
        "--device",
        "virtio-rng",
    ]


def net_argv(cfg, ws):
    deny = ["-deny-file", cfg.deny_file] if cfg.deny_file else []
    return [
        cfg.net,
        "-socket",
        run_path(cfg, ws, "net"),
        "-member",
        ws,
        "-record",
        f"{cfg.state}/record/{ws}.jsonl",
        *deny,
    ]


# ---- questions to this Mac. An answer that does not list this process itself is a failure
LSOF = "/usr/sbin/lsof" if MACOS else "/usr/bin/lsof"
TOOL_ENV = {"PATH": "/usr/bin:/bin:/usr/sbin:/sbin", "LC_ALL": "C"}
TOOL_S = 5
# The copy shares its blocks with the original (APFS), so it is there at once and needs space only
# for what changes later.
COPY = ["/bin/cp", "-c"] if MACOS else ["/bin/cp", "--reflink=auto", "--sparse=always"]
COPY_EVERY_S = 20 * 3600


def run_tool(*argv):
    """Output of a system tool, or "" if it cannot run or takes too long."""
    try:
        done = subprocess.run(
            argv,
            env=TOOL_ENV,
            timeout=TOOL_S,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return done.stdout.decode("utf-8", "replace")


def leftover_pids(cfg):
    """vfkit and network processes on this state dir, found by their command line: a pid file can be
    stale."""
    # One -o for each column: after "pid=" the ps of macOS takes the rest of that argument as the
    # title of the column.
    table = run_tool("/bin/ps", "-axww", "-o", "pid=", "-o", "stat=", "-o", "command=")
    rows = [row for row in (line.split(None, 2) for line in table.splitlines()) if len(row) == 3]
    if str(os.getpid()) not in [pid for pid, stat, command in rows]:
        raise SystemExit("ps does not work here, so leftover VMs cannot be found")
    return [
        int(pid)
        for pid, stat, command in rows
        if stat[0] != "Z"
        and f"{cfg.state}/run/" in command
        and int(pid) != os.getpid()
        and any(program in command.split(" -", 1)[0] for program in (cfg.vfkit, cfg.net))
    ]


def is_held(lock_path, disks):
    """False only if lsof proves that no process has one of these disks open.

    lsof exits 1 both when nobody has a file open and when it fails, so its exit code proves
    nothing. We also ask about our own lock file, which this process holds open, and expect exactly
    our own pid."""
    if not all(os.path.exists(disk) for disk in disks):
        return True  # lsof goes by the path, so it could not tell
    return run_tool(LSOF, "-nPt", "--", lock_path, *disks).split() != [str(os.getpid())]


def pressure_is_high(cfg):
    if not MACOS:
        return False
    # 1 is normal, 2 warning, 4 critical
    level = run_tool("/usr/sbin/sysctl", "-n", "kern.memorystatus_vm_pressure_level").strip()
    return not level.isdigit() or int(level) > cfg.max_pressure


def unwritten(disk, size):
    """How many bytes a VM can still add to its sparse disk file."""
    try:
        return max(0, size - os.stat(disk).st_blocks * 512)
    except FileNotFoundError:
        return size


# ---- guest channel: every byte from the guest is hostile -----------------------------------------
class GuestFault(Exception):
    """This VM cannot be used any more. The text is the reason that the caller sees."""


BANNER = b"WSAGENT2"
# nonce, status, a job runs, exit code, truncated, quiet_s, run_s, size of out, size of err
REPLY_HEAD = struct.Struct(">16sB?i?IIII")
Reply = namedtuple("Reply", "status busy exit truncated quiet_s run_s out err")
OK, RUNNING, TIMED_OUT, DISK_BROKEN, NO_JOB, OTHER_JOB = range(6)
MAX_OUT = 100_000  # more than the guest keeps of the output of a job
CHUNK = 65536
TRY_S = 1  # one try to connect: a call that vfkit makes too early may never return
PAUSE_S = 0.05


def exchange(sock, unsent, got, want, deadline):
    """Sends `unsent` while it reads until `got` holds `want` bytes. Returns what is left of it."""
    while len(got) < want:
        left = deadline - time.monotonic()
        if left <= 0:
            raise GuestFault("no_answer")
        try:
            readable, writable, _ = select.select([sock], [sock] if unsent else [], [], left)
            if writable:
                unsent = unsent[sock.send(unsent[:CHUNK]) :]
            if readable:
                chunk = sock.recv(min(CHUNK, want - len(got)))
                if not chunk:
                    raise GuestFault("vm_gone")
                got += chunk
        except BlockingIOError:
            continue
        except OSError:
            raise GuestFault("vm_gone") from None
    return unsent


def open_channel(vm, path, deadline):
    """vfkit creates the socket late and closes each connection until the guest listens, so both are
    tried again."""
    while time.monotonic() < deadline:
        if vm.why or not vm.alive():
            raise GuestFault(vm.why or "vm_gone")
        sock = socket.socket(socket.AF_UNIX)
        sock.setblocking(False)
        got = bytearray()
        try:
            sock.connect(path)
            exchange(sock, b"", got, len(BANNER), min(deadline, time.monotonic() + TRY_S))
        except (OSError, GuestFault):
            sock.close()
            time.sleep(PAUSE_S)
            continue
        if got != BANNER:
            raise GuestFault("bad_banner")
        return sock
    raise GuestFault("no_answer")


def ask(sock, fields, stdin, cap, deadline):
    """One request, one reply, one deadline over both directions. Any surprise is a GuestFault:
    never resynchronise."""
    nonce = os.urandom(16)
    head = json.dumps({**fields, "id": nonce.hex()}).encode()
    unsent = memoryview(struct.pack(">II", len(head), len(stdin)) + head + stdin)
    if select.select([sock], [], [], 0)[0]:
        raise GuestFault("vm_gone")  # its end, or bytes that nobody asked for
    got = bytearray()
    unsent = exchange(sock, unsent, got, REPLY_HEAD.size, deadline)
    if got[17] > 1 or got[22] > 1:  # the two bools
        raise GuestFault("bad_reply")
    echoed, status, busy, code, truncated, quiet_s, run_s, n_out, n_err = REPLY_HEAD.unpack(got)
    if (
        echoed != nonce or status > OTHER_JOB or max(n_out, n_err) > cap
    ):  # so a guest cannot fill our memory
        raise GuestFault("bad_reply")
    middle = REPLY_HEAD.size + n_out
    if exchange(sock, unsent, got, middle + n_err, deadline):
        raise GuestFault("bad_reply")
    if (
        status == DISK_BROKEN
    ):  # it cannot use its disk, or something that was written did not reach it
        raise GuestFault("disk_broken")
    return Reply(
        status,
        busy,
        code,
        truncated,
        quiet_s,
        run_s,
        bytes(got[REPLY_HEAD.size : middle]),
        bytes(got[middle:]),
    )


# ---- lifecycle -----------------------------------------------------------------------------------
class Refused(Exception):
    def __init__(self, http, error, **more):
        self.http = http
        self.body = {"error": error, **more}


@dataclass(eq=False)
class VM:
    ws: str
    disk: str  # ends in ".new" until the first boot worked
    proc: subprocess.Popen
    net: subprocess.Popen
    born: float
    heard_at: float  # the last answer
    used_at: float  # the last request of a caller, or the end of the last job
    watched_at: float  # the last start or poll
    busy: bool = False  # a job runs
    ready: bool = False
    sock: socket.socket = None
    why: str = ""  # reason of the end. Once it is set, no request may use this VM.
    killed_at: float = None
    ending: threading.Lock = field(default_factory=threading.Lock)

    def alive(self):
        return self.proc.poll() is None and self.net.poll() is None

    def ask(self, fields, stdin=b"", cap=0, seconds=0):
        reply = ask(self.sock, fields, stdin, cap, time.monotonic() + seconds)
        self.heard_at = time.monotonic()
        if self.busy and not reply.busy:
            self.used_at = self.heard_at
        self.busy = reply.busy
        return reply


class Manager:
    """`vms` holds every VM that is not proven gone, at most max_vms. Locks, always taken in this
    order:
    turn(ws)   held for one request of a workspace end to end, with its boot, and for a ping or an
               idle end
    placing    held while a slot is found and filled, so two workspaces cannot take the same one.
               A VM that has to make room is taken only if its turn is free at once, so two of
               these never wait for each other.
    vm.ending  held by the one thread that waits for the end of this VM
    mu         guards the tables and the disk files. Held for moments, never while waiting for a
               guest or a process, so a stop never waits for anything but the end of the VM."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.vms = {}
        self.turns = collections.defaultdict(threading.Lock)
        self.stops = (
            collections.Counter()
        )  # so that a request which came before a stop does not boot after it
        self.ended = {}  # ws: why its last VM ended
        self.closing = False
        self.placing, self.mu = threading.Lock(), threading.Lock()
        self.disks = cfg.state + "/disks"
        for path in (self.disks, cfg.state + "/run", cfg.state + "/record"):
            os.makedirs(path, mode=0o700, exist_ok=True)
            os.chmod(path, 0o700)  # whoever can open the socket or a disk owns that VM
        self.lock_path = cfg.state + "/lock"
        self.lock = open(self.lock_path, "w")
        try:
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another manager runs on this state dir") from None
        digest = hashlib.sha256()
        with open(cfg.base, "rb") as f:
            while chunk := f.read(1 << 20):
                digest.update(chunk)
        self.image = digest.hexdigest()[:16]
        self.log("start", image=self.image, orphans_killed=self._clean_up())

    def log(self, event, **more):
        with suppress(OSError):  # a full disk must not stop us from ending VMs
            print(
                json.dumps({"t": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "event": event, **more}),
                file=sys.stderr,
                flush=True,
            )

    def _disk(self, ws):
        return f"{self.disks}/{ws}.img"

    def _copy(self, ws):
        return f"{self.cfg.copies}/{ws}.img"

    def _copy_disk(self, vm):
        """Needs mu and a disk that nobody has open. One copy for each workspace, a day old at most
        when its VM is in use every day."""
        copy = self._copy(vm.ws)
        if not self.cfg.copies or not vm.ready or vm.why == "disk_broken":
            return
        with suppress(FileNotFoundError):
            if time.time() - os.path.getmtime(copy) < COPY_EVERY_S:
                return
        os.makedirs(self.cfg.copies, mode=0o700, exist_ok=True)
        run_tool(*COPY, vm.disk, copy + ".new")
        try:
            if os.path.getsize(copy + ".new") != os.path.getsize(vm.disk):
                raise OSError("incomplete")
            os.utime(copy + ".new")  # the time of the copy, not the one of the disk
            os.replace(copy + ".new", copy)
        except OSError as e:
            self.log("no_copy", ws=vm.ws, detail=str(e))

    def _disk_files(self):
        return [
            f"{self.disks}/{name}"
            for name in os.listdir(self.disks)
            if name.endswith((".img", ".img.new"))
        ]

    def _clean_up(self):
        """Ends what a previous manager left. Without proof that it is gone we do not start: launchd
        tries again."""
        orphans = left = leftover_pids(self.cfg)
        deadline = time.monotonic() + self.cfg.release_s
        while left or is_held(self.lock_path, self._disk_files()):
            if time.monotonic() > deadline:
                raise SystemExit(
                    "disk_in_use: a VM of a previous manager is not gone, or lsof does not work"
                )
            for pid in left:
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            time.sleep(PAUSE_S)
            left = leftover_pids(self.cfg)
        for disk in self._disk_files():
            if disk.endswith(".new"):
                os.unlink(disk)  # never became ready, so it holds nothing of the member
        return orphans

    def state(self, ws):
        with self.mu:
            vm = self.vms.get(ws)
            if vm:
                return "stopping" if vm.why else "running" if vm.ready else "starting"
            return "stopped" if os.path.exists(self._disk(ws)) else "absent"

    # ---- the end of a VM
    def _end(self, vm, why):
        """Kills a VM. True once it is really gone, False if somebody still has its disk open after
        release_s.

        On False the slot stays taken, and each later call here looks once more. Any number of
        threads may call this: the first one kills and waits, the others wait for it. The channel is
        not closed here, because the thread of a request may be waiting on that file number, and a
        reused number would be someone else's connection."""
        with self.mu:
            vm.why = vm.why or why
        with vm.ending:
            if self.vms.get(vm.ws) is not vm:
                return True
            if vm.killed_at is None:
                vm.proc.kill()
                vm.net.kill()
                vm.killed_at = time.monotonic()
            while (
                vm.proc.poll() is None
                or vm.net.poll() is None
                or is_held(self.lock_path, [vm.disk])
            ):
                if time.monotonic() > vm.killed_at + self.cfg.release_s:
                    self.log("disk_in_use", ws=vm.ws, why=vm.why, pid=vm.proc.pid)
                    return False
                time.sleep(0.01)
            with self.mu:
                if vm.disk.endswith(".new"):
                    os.unlink(vm.disk)
                self._copy_disk(vm)
                del self.vms[vm.ws]
                self.ended[vm.ws] = vm.why
            self.log(
                "stopped",
                ws=vm.ws,
                why=vm.why,
                pid=vm.proc.pid,
                release_ms=round(1000 * (time.monotonic() - vm.killed_at)),
            )
            return True

    def _retire(self, vm, why):
        """An end that nobody asked for: first what background processes wrote after the last job
        goes to the disk."""
        if not vm.why:
            try:
                vm.ask({"op": "sync"}, seconds=self.cfg.answer_s)
            except GuestFault as fault:
                why = str(fault)  # a broken disk must not replace the copy
        return self._end(vm, why)

    def _watch(self, vm):
        """Ends a VM that is idle, abandoned or gone, and pings it: neither side is told when the
        other one is gone, because vfkit does not pass on that one end of the channel closed. If
        this thread failed, a VM could run for ever, so then the manager ends instead, and the
        next start kills what is left."""
        try:
            while not vm.why:
                time.sleep(0.5)
                if not vm.alive():
                    self._end(vm, "vm_gone")
                elif self.turns[vm.ws].acquire(blocking=False):
                    try:
                        self._look_after(vm)
                    finally:
                        self.turns[vm.ws].release()
        except BaseException:
            with suppress(OSError):
                traceback.print_exc()
            os._exit(1)

    def _look_after(self, vm):
        now = time.monotonic()
        if vm.why:
            return
        if vm.busy and now > vm.watched_at + self.cfg.unwatched_s:
            self._retire(vm, "unwatched")
        elif not vm.busy and now > vm.used_at + self.cfg.idle_s:
            self._retire(vm, "idle")
        elif now > vm.heard_at + self.cfg.ping_s:
            try:
                vm.ask({"op": "ping"}, seconds=self.cfg.answer_s)
            except GuestFault as fault:
                self._end(vm, str(fault))

    # ---- the start of a VM
    def _check_disk(self, ws):
        """Refuses a disk that vfkit or macOS could take for another image format. Needs mu.

        Such a format has its magic number at one end of the file, and guest root can write one
        there. An honest guest leaves both ends zero: ext4 skips the start, guest/agent.py the end.
        The host reads nothing else of a member."""
        with suppress(FileNotFoundError), open(self._disk(ws), "rb") as f:
            ends = f.read(512)
            f.seek((self.cfg.disk_mb << 20) - 512)
            if ends + f.read(513) != bytes(1024):  # also if the file is too short or too long
                raise Refused(500, "disk_broken")

    def _check_host(self, ws):
        """Room for all that the running VMs and this one can still write, and no lack of memory."""
        size = self.cfg.disk_mb << 20
        with self.mu:
            self._check_disk(ws)  # or somebody would lose a VM for a disk that cannot start
            disk = self._disk(ws)
            if not os.path.exists(disk) and len(self._disk_files()) >= self.cfg.max_workspaces:
                raise Refused(507, "too_many_workspaces")
            promised = sum(
                unwritten(path, size) for path in {disk, *(vm.disk for vm in self.vms.values())}
            )
        if shutil.disk_usage(self.cfg.state).free - promised < self.cfg.min_free_gb * 2**30:
            raise Refused(503, "host_low", detail="disk")
        if pressure_is_high(self.cfg):
            raise Refused(503, "host_low", detail="memory")

    def _make_room(self):
        """Ends the VM that has been idle for longest if every slot is taken. Needs placing."""
        with self.mu:
            ending = [vm for vm in self.vms.values() if vm.why]
            idle = sorted(
                (vm for vm in self.vms.values() if not vm.why and not vm.busy),
                key=lambda vm: vm.used_at,
            )
            full = len(self.vms) >= self.cfg.max_vms
        if not full:
            return
        for vm in ending:  # it may have let go of its disk since somebody last looked
            if self._end(vm, vm.why):
                return
        for vm in idle:
            if self.turns[vm.ws].acquire(blocking=False):
                try:
                    if vm.busy:
                        continue
                    if not self._retire(vm, "other_workspace"):
                        raise Refused(503, "disk_in_use")
                    return
                finally:
                    self.turns[vm.ws].release()
        raise Refused(503, "disk_in_use") if ending else Refused(409, "all_busy")

    def _start_net(self, ws):
        """The network of the VM has to listen before vfkit starts."""
        path = run_path(self.cfg, ws, "net")
        with suppress(FileNotFoundError):
            os.unlink(path)
        net = subprocess.Popen(
            net_argv(self.cfg, ws),
            env=TOOL_ENV,
            cwd="/",
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + TOOL_S
        while not os.path.exists(path):
            if net.poll() is not None or time.monotonic() > deadline:
                net.kill()
                net.wait()
                raise OSError("the network program did not start")
            time.sleep(0.01)
        return net

    def _spawn(self, ws, stops):
        try:
            net = self._start_net(ws)
        except OSError as e:
            raise Refused(500, "vm_did_not_start", detail=str(e)) from e
        try:
            with self.mu:
                vm = self._spawn_vfkit(ws, stops, net)
        except BaseException:
            net.kill()
            net.wait()
            raise
        self.log("starting", ws=ws, pid=vm.proc.pid, net=net.pid)
        return vm

    def _spawn_vfkit(self, ws, stops, net):
        """Needs mu."""
        if self.closing:
            raise Refused(503, "manager_exit")
        if self.stops[ws] != stops:
            raise Refused(502, "stopped")
        self._check_disk(ws)  # now that nobody can write to it any more
        disk = self._disk(ws)
        fresh = not os.path.exists(disk)
        if fresh:
            disk += ".new"
        with suppress(FileNotFoundError):
            os.unlink(
                run_path(self.cfg, ws, "vm")
            )  # a killed vfkit leaves it, and the next cannot listen
        try:
            if fresh:
                with open(disk, "wb") as f:
                    f.truncate(self.cfg.disk_mb << 20)  # the guest formats it, the host never does
            # A guest can make vfkit print without end, so its output must not reach a file.
            proc = subprocess.Popen(
                vfkit_argv(self.cfg, ws, disk, self.image),
                env=TOOL_ENV,
                cwd="/",
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except OSError as e:
            with suppress(FileNotFoundError):
                os.unlink(self._disk(ws) + ".new")  # or it would count as a workspace
            raise Refused(500, "vm_did_not_start", detail=str(e)) from e
        now = time.monotonic()
        vm = self.vms[ws] = VM(
            ws, disk, proc, net, born=now, heard_at=now, used_at=now, watched_at=now
        )
        return vm

    def _boot(self, vm):
        deadline = vm.born + self.cfg.boot_s
        vm.sock = open_channel(vm, run_path(self.cfg, vm.ws, "vm"), deadline)
        vm.ask({"op": "ping"}, seconds=deadline - time.monotonic())
        with self.mu:
            if vm.why:
                raise GuestFault(vm.why)
            if vm.disk.endswith(".new"):
                os.rename(vm.disk, self._disk(vm.ws))
                vm.disk = self._disk(vm.ws)
            vm.ready = True
        threading.Thread(target=self._watch, args=(vm,), daemon=True).start()
        self.log("running", ws=vm.ws, boot_ms=round(1000 * (time.monotonic() - vm.born)))

    # ---- requests
    @contextmanager
    def _vm_for(self, ws, boot):
        """The VM of a workspace, for one request. A GuestFault inside ends the VM."""
        with self.mu:
            stops, turn = self.stops[ws], self.turns[ws]
        if not turn.acquire(timeout=self.cfg.wait_s):
            raise Refused(409, "busy")
        try:
            vm = self.vms.get(ws)
            if vm and (vm.why or not vm.alive()):
                if not self._end(vm, "vm_gone"):
                    raise Refused(503, "disk_in_use")
                vm = None
            if vm is None and not boot:
                raise Refused(409, "not_running", why=self.ended.get(ws, ""))
            try:
                if vm is None:
                    with self.placing:
                        self._check_host(ws)
                        self._make_room()
                        vm = self._spawn(ws, stops)
                    self._boot(vm)
                yield vm
            except GuestFault as fault:
                self._end(
                    vm, str(fault)
                )  # keeps the first reason: a cancel reads "stopped", not "vm_gone"
                raise Refused(500 if vm.why == "disk_broken" else 502, vm.why) from None
            except Refused:
                raise
            except (
                BaseException
            ):  # a fault of ours, so nobody knows how much of the channel is read
                if vm:
                    self._end(vm, "manager_error")
                raise
            vm.used_at = time.monotonic()
        finally:
            turn.release()

    def start(self, ws, job, cmd):
        """Starts a command. Sent twice with one job name, it runs once."""
        with self._vm_for(ws, boot=True) as vm:
            reply = vm.ask({"op": "start", "job": job, "cmd": cmd}, seconds=self.cfg.answer_s)
            vm.watched_at = time.monotonic()
            if reply.status == OTHER_JOB:
                raise Refused(409, "other_job")
            return {"state": "running"}

    def poll(self, ws, job):
        """What a job has done so far. It is lost when its VM ended before somebody saw its end."""
        try:
            with self._vm_for(ws, boot=False) as vm:
                reply = vm.ask({"op": "poll", "job": job}, cap=MAX_OUT, seconds=self.cfg.answer_s)
                vm.watched_at = time.monotonic()
        except Refused as refusal:
            if refusal.body["error"] == "busy":
                raise
            return {"state": "lost", "why": refusal.body.get("why") or refusal.body["error"]}
        if reply.status not in (OK, RUNNING):
            return {"state": "lost", "why": self.ended.get(ws) or "no_such_job"}
        return {
            "state": "running" if reply.status == RUNNING else "ended",
            "exit": reply.exit,
            "output": reply.out.decode("utf-8", "replace"),
            "truncated": reply.truncated,
            "quiet_s": reply.quiet_s,
            "run_s": reply.run_s,
        }

    def file(self, ws, op, boot, cap, stdin=b"", **fields):
        with self._vm_for(ws, boot) as vm:
            reply = vm.ask(
                {"op": op, "timeout": self.cfg.file_s, "cap": cap, **fields},
                stdin,
                cap,
                self.cfg.file_s + self.cfg.answer_s,
            )
            if reply.status or reply.exit:
                raise Refused(422, op + "_failed", detail=reply.err.decode("utf-8", "replace"))
            return reply.out

    def stop(self, ws):
        """Also the cancel, so it does not wait for its turn. Returns when the VM is really gone."""
        with self.mu:
            self.stops[ws] += 1
            vm = self.vms.get(ws)
        if vm and not self._end(vm, "stopped"):
            raise Refused(503, "disk_in_use")

    def reset(self, ws):
        while True:
            self.stop(ws)
            with self.mu:
                if ws in self.vms:
                    continue  # a newer request booted it again in between
                with suppress(FileNotFoundError):
                    os.unlink(self._disk(ws))
                if self.cfg.copies:
                    with suppress(FileNotFoundError):
                        os.unlink(self._copy(ws))
                return

    def close(self):
        with self.mu:
            self.closing = True  # no request can start a VM after this
            vms = list(self.vms.values())
        for vm in vms:
            self._end(vm, "manager_exit")


# ---- caller boundary -----------------------------------------------------------------------------
FIELDS = {  # call: its fields. "ws" is always required.
    "start": {"job": str, "cmd": str},
    "poll": {"job": str},
    "put": {"path": str, "data": str},
    "get": {"path": str},
    "files": {},
    "stop": {},
    "reset": {},
    "state": {},
}


def parse(call, raw):
    try:
        fields = json.loads(raw)
    except (ValueError, RecursionError):
        fields = None
    if not isinstance(fields, dict):
        raise Refused(400, "bad_json")
    ws = fields.pop("ws", None)
    if not isinstance(ws, str) or not WS.fullmatch(ws):
        raise Refused(400, "bad_ws")
    if set(fields) != set(FIELDS[call]):
        raise Refused(400, "bad_fields")
    for name, value in fields.items():
        if not isinstance(value, FIELDS[call][name]) or "\0" in value:
            raise Refused(400, "bad_" + name)
    if (
        len(fields.get("path", "")) > 1000
        or len(fields.get("job", "")) > 100
        or len(fields.get("cmd", "")) > 100_000
    ):
        raise Refused(400, "too_long")
    try:
        json.dumps(fields, ensure_ascii=False).encode()
    except UnicodeEncodeError:
        raise Refused(400, "bad_text") from None
    return ws, fields


def handle(manager, call, raw):
    ws, fields = parse(call, raw)
    if call == "start":
        return manager.start(ws, **fields)
    if call == "poll":
        return manager.poll(ws, **fields)
    if call == "put":
        try:
            data = base64.b64decode(fields["data"], validate=True)
        except ValueError:
            raise Refused(400, "bad_data") from None
        if len(data) > manager.cfg.max_file:
            raise Refused(413, "too_big")
        manager.file(ws, "put", True, 2000, data, path=fields["path"])
        return {"size": len(data)}
    if call == "get":
        cap = manager.cfg.max_file + 1
        data = manager.file(ws, "get", False, cap, path=fields["path"])
        if len(data) == cap:
            raise Refused(413, "too_big")
        return {"data": base64.b64encode(data).decode()}
    if call == "files":
        listing = manager.file(ws, "files", False, MAX_OUT * 10).decode("utf-8", "replace")
        rows = [row.split(" ", 2) for row in listing.split("\0") if row.count(" ") >= 2]
        return {
            "files": [
                {"name": name, "size": int(size), "changed": changed}
                for size, changed, name in rows
                if SIZE.fullmatch(size)
            ]
        }
    if call == "stop":
        manager.stop(ws)
    if call == "reset":
        manager.reset(ws)
    return {"state": manager.state(ws)}


# ---- HTTP ----------------------------------------------------------------------------------------
class Handler(BaseHTTPRequestHandler):
    timeout = 10  # for each read. Reading the whole request also gets 10 s, see below.

    def log_message(self, *args):
        pass

    def handle_one_request(self):
        self.late = threading.Timer(10, self.connection.shutdown, [socket.SHUT_RDWR])
        self.late.daemon = True
        self.late.start()
        try:
            super().handle_one_request()
        except (OSError, ValueError):
            self.close_connection = True
        finally:
            self.late.cancel()

    def do_POST(self):
        try:
            code, body = 200, self.answer()
        except Refused as refusal:
            code, body = refusal.http, refusal.body
        except Exception:
            traceback.print_exc()
            code, body = 500, {"error": "manager_error"}
        body = json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def answer(self):
        given = self.headers.get("Authorization", "").encode("utf-8", "replace")
        if not hmac.compare_digest(given, self.server.bearer):
            raise Refused(401, "unauthorized")
        if self.path[1:] not in FIELDS:
            raise Refused(404, "no_such_call")
        size = self.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,9}", size):
            raise Refused(411, "no_length")
        if int(size) > self.server.manager.cfg.max_file * 4 // 3 + 10_000:
            raise Refused(413, "too_big")
        raw = self.rfile.read(int(size))
        self.late.cancel()  # from here on the request has its own deadline
        return handle(self.server.manager, self.path[1:], raw)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, manager, secret):
        self.manager = manager
        self.bearer = b"Bearer " + secret.encode()
        self.slots = threading.BoundedSemaphore(manager.cfg.max_conns)
        super().__init__(("127.0.0.1", manager.cfg.port), Handler)

    def process_request_thread(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


def main():
    cfg = load_config(sys.argv[1])
    with open(cfg.secret_file) as f:
        secret = f.read().strip()
    if len(secret) < 32:
        raise SystemExit("secret_file: needs at least 32 characters")
    for number in (
        signal.SIGTERM,
        signal.SIGINT,
        signal.SIGHUP,
    ):  # from launchd, Ctrl-C, a closed terminal
        signal.signal(number, lambda *_: sys.exit(0))
    manager = Manager(cfg)
    try:
        Server(manager, secret).serve_forever()
    finally:
        manager.close()


if __name__ == "__main__":
    main()
