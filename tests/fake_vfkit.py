"""Stands in for vfkit and for agentvm-net in test_agentvm.py, so the manager runs without a VM.

As vfkit it opens the disk like a VM does and answers on the vsock socket with the real protocol
code of agentvm/guest/agent.py, but runs the commands on this machine. As agentvm-net it only
creates its socket.

fake.json next to this file says how, because the manager passes no environment on:
agent   the path of agentvm/guest/agent.py
guest   how the guest misbehaves, see `spoil`. Absent: it does not.
linger  seconds that the disk stays open after this process was killed.

While a file sync_fails is next to this file, a sync of the disk fails.
"""

import importlib.util
import json
import os
import pathlib
import socket
import subprocess
import sys
import time

HERE = pathlib.Path(__file__).parent
SETTINGS = json.loads((HERE / "fake.json").read_text())
MODE = SETTINGS.get("guest", "")


def listen(path, kind):
    sock = socket.socket(socket.AF_UNIX, kind)
    sock.bind(path)
    return sock


def spoil(reply):
    """One reply of a guest that a member has taken over."""
    if MODE == "other_nonce":
        return bytes(16) + reply[16:]
    if MODE == "unknown_status":
        return reply[:16] + b"\x63" + reply[17:]
    if MODE == "not_a_bool":
        return reply[:17] + b"\x02" + reply[18:]
    if MODE == "huge_output":
        return reply[:-8] + b"\xff\xff\xff\xff" + reply[-4:]
    if MODE == "unasked_bytes":
        return reply + b"more"
    if MODE == "hangs_up":
        return reply[:10]
    return reply


class Conn:
    """The connection as agent.py sees it."""

    def __init__(self, sock):
        self.sock, self.recv = sock, sock.recv

    def sendall(self, data):
        if MODE == "silent":
            return
        self.sock.sendall(spoil(data))
        if MODE == "hangs_up":
            os._exit(0)


def guest(argv):
    devices = [argv[i + 1] for i, word in enumerate(argv) if word == "--device"]
    disk = next(d for d in devices if "virtio-blk" in d and "readonly" not in d).split("path=")[1]
    path = next(d for d in devices if "virtio-vsock" in d).split("socketURL=")[1].split(",")[0]
    held = os.open(disk, os.O_RDWR)
    if "linger" in SETTINGS:
        subprocess.Popen(
            ["/bin/sleep", SETTINGS["linger"]], pass_fds=[held], start_new_session=True
        )
    if MODE == "never_ready":
        time.sleep(60)

    spec = importlib.util.spec_from_file_location("agent", SETTINGS["agent"])
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    agent.member = lambda *command: list(command)
    synced = disk.removesuffix(".new") + ".synced"

    def sync(self):
        pathlib.Path(synced).write_text("")
        return not (HERE / "sync_fails").exists()

    agent.Agent.sync = sync
    work = disk.removesuffix(".new") + ".work"  # the files on the disk of the member
    os.makedirs(work, exist_ok=True)
    os.chdir(work)

    listener = listen(path, socket.SOCK_STREAM)
    listener.listen(16)
    while True:
        sock, _ = listener.accept()
        sock.sendall(b"HTTP/1.1" if MODE == "other_banner" else agent.BANNER)
        request = agent.read_request(sock)
        if request is not None:
            agent.Agent(MODE != "disk_broken", held).serve(Conn(sock), request)
            return


def main(argv):
    with open(HERE / "variables", "a") as f:
        f.write(json.dumps(sorted(os.environ)) + "\n")
    if argv[0] == "-socket":
        if MODE == "no_network":
            sys.exit(1)
        kept = listen(argv[1], socket.SOCK_DGRAM)
        time.sleep(600)
        kept.close()
    else:
        guest(argv)


if __name__ == "__main__":
    main(sys.argv[1:])
