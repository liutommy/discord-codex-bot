#!/usr/bin/env python3
# ruff: noqa: E501, UP031 (shell commands kept on one line)
"""Acceptance test on the Mac: a real manager, real VMs, the real internet. Up to
6 GB of memory.

live.py --image DIR --net PROGRAM [--only name,name]

DIR holds what image/build.sh wrote. It uses a state folder of its own under ~/agentvm/live and
deletes it afterwards."""

import argparse
import base64
import hashlib
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
A, B, C = "1001", "1002", "1003"
PORT = 18089
failures = []


def check(what, ok, seen=""):
    print(
        ("PASS " if ok else "FAIL ") + what + (f": {str(seen)[:300]!r}" if seen != "" else ""),
        flush=True,
    )
    if not ok:
        failures.append(what)


class Rig:
    def __init__(self, args):
        self.state = os.path.expanduser(f"~/agentvm/live/{os.getpid()}")
        os.makedirs(self.state, mode=0o700)
        self.secret = secrets.token_hex(32)
        with open(self.state + "/secret", "w") as f:
            f.write(self.secret)
        image = os.path.realpath(args.image)
        config = {
            "state": self.state + "/s",
            "secret_file": self.state + "/secret",
            "vfkit": shutil.which("vfkit"),
            "net": os.path.realpath(args.net),
            "kernel": image + "/Image",
            "initrd": image + "/initrd.img",
            "base": image + "/base.img",
            "port": PORT,
            "idle_s": 25,
            "unwatched_s": 25,
        }
        with open(self.state + "/config.json", "w") as f:
            json.dump(config, f)
        self.log = open(self.state + "/log", "a")
        self.start()

    def start(self):
        self.manager = subprocess.Popen(
            ["/usr/bin/python3", HERE + "/../manager.py", self.state + "/config.json"],
            stderr=self.log,
        )
        for _ in range(200):
            try:
                if self.call("state", A)[0] == 200:
                    return
            except OSError:
                time.sleep(0.1)
        raise SystemExit("the manager did not start: " + open(self.state + "/log").read()[-500:])

    def call(self, name, ws, **fields):
        request = urllib.request.Request(
            f"http://127.0.0.1:{PORT}/{name}",
            json.dumps({"ws": ws, **fields}).encode(),
            {"Authorization": "Bearer " + self.secret},
        )
        try:
            with urllib.request.urlopen(request, timeout=120) as answer:
                return answer.status, json.load(answer)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def run(self, ws, cmd, limit=240):
        """One command, from its start to its end."""
        job = secrets.token_hex(4)
        code, answer = self.call("start", ws, job=job, cmd=cmd)
        if code != 200:
            return {"state": "refused", "exit": -1, "output": "", **answer}
        end = time.monotonic() + limit
        while time.monotonic() < end:
            code, answer = self.call("poll", ws, job=job)
            if answer.get("state") != "running":
                return {"exit": -1, "output": "", **answer}
            time.sleep(0.3)
        return {"state": "too_long", "exit": -1, "output": answer.get("output", "")}

    def vms(self):
        table = subprocess.run(
            ["ps", "-axww", "-o", "command="], capture_output=True, text=True
        ).stdout
        return sum(
            1 for line in table.splitlines() if self.state in line and "--bootloader" in line
        )

    def nets(self):
        table = subprocess.run(
            ["ps", "-axww", "-o", "command="], capture_output=True, text=True
        ).stdout
        return sum(1 for line in table.splitlines() if self.state in line and "-member" in line)

    def wait_state(self, ws, wanted, limit):
        begun = time.monotonic()
        while time.monotonic() < begun + limit:
            if self.call("state", ws)[1]["state"] == wanted:
                return round(time.monotonic() - begun, 1)
            time.sleep(0.5)
        return None

    def close(self):
        self.manager.terminate()
        self.manager.wait(20)
        check("no process left at the end", self.vms() + self.nets() == 0)
        self.log.close()
        if failures:
            print("log: " + self.state + "/log")
            shutil.rmtree(self.state + "/s/disks", ignore_errors=True)
        else:
            shutil.rmtree(self.state)


def basics(rig):
    begun = time.monotonic()
    got = rig.run(A, "echo hello; id -u; pwd; echo err >&2; exit 3")
    check(
        "first command, with boot and format",
        got["exit"] == 3 and got["output"] == "hello\n0\n/work\nerr\n",
        got,
    )
    print(f"     {time.monotonic() - begun:.1f} s")
    tools = "for t in uv python3 ffmpeg jq git curl gcc pip; do command -v $t >/dev/null || echo missing $t; done"
    got = rig.run(
        A,
        tools
        + "; python3 -c 'import PIL, pypdf, numpy; print(\"ok\")'; python3 --version; date +%Y; free -m | sed -n 2p",
    )
    check(
        "tools of the image",
        got["exit"] == 0 and "missing" not in got["output"] and "ok" in got["output"],
        got["output"],
    )
    with open(HERE + "/../guest/agent.py", "rb") as f:
        ours = hashlib.sha256(f.read()).hexdigest()
    got = rig.run(A, "sha256sum < /usr/sbin/agent")
    check("the image was built from this guest/agent.py", got["output"].split()[0] == ours)
    data = os.urandom(3_000_000)
    check(
        "put", rig.call("put", A, path="in/a b.bin", data=base64.b64encode(data).decode())[0] == 200
    )
    code, answer = rig.call("get", A, path="in/a b.bin")
    check("get gives the same bytes", code == 200 and base64.b64decode(answer["data"]) == data)
    rig.run(A, "mkdir -p out; echo x > 'out/結果 1.txt'")
    check(
        "files",
        [f["name"] for f in rig.call("files", A)[1]["files"]] == ["結果 1.txt"],
        rig.call("files", A),
    )
    got = rig.run(A, "head -c 1000000 /dev/zero | tr '\\0' a; echo END")
    check(
        "long output keeps both ends",
        got["truncated"] and got["output"].endswith("aEND\n") and len(got["output"]) < 70000,
        len(got["output"]),
    )
    got = rig.run(A, "python3 -m http.server 8000 & sleep 1; curl -s -o /dev/null localhost:8000")
    got = rig.run(
        A, "for i in 1 2 3; do curl -s -o /dev/null -w '%{http_code} ' localhost:8000; done"
    )
    check(
        "a server in the background outlives its command",
        got["output"] == "200 200 200 ",
        got["output"],
    )
    rig.call("stop", A)
    check("stop ends the VM and its network", rig.vms() + rig.nets() == 0)
    check(
        "files are still there after a stop", rig.run(A, "cat 'out/結果 1.txt'")["output"] == "x\n"
    )


def network(rig):
    got = rig.run(A, "ip -o addr show eth0 | grep -c inet6")
    check(
        "no IPv6 address, which would end the first pages of a browser", got["output"] == "0\n", got
    )
    got = rig.run(
        A,
        "curl -sS -o /dev/null -w '%{http_code}' https://www.python.org; ping -c1 -W3 1.1.1.1 | grep -c '1 received'; "
        "dig +short +time=3 example.com | head -1",
    )
    check("internet: https, ping, dns", re.match(r"2001\n\d+\.", got["output"]), got["output"])
    listener = socket.create_server(("0.0.0.0", 0), backlog=16)
    port = listener.getsockname()[1]
    reached = []

    def accept():
        while True:
            try:
                reached.append(listener.accept()[1])
            except OSError:
                return

    threading.Thread(target=accept, daemon=True).start()
    text = subprocess.run(["ifconfig"], capture_output=True, text=True).stdout
    own = [ip for ip in re.findall(r"inet (\d+\.\d+\.\d+\.\d+)", text) if not ip.startswith("127.")]
    for ip in own:  # the control: these addresses do answer, from the Mac itself
        socket.create_connection((ip, port), 3).close()
    time.sleep(0.3)
    check(
        "control: the listener answers on each address of the Mac",
        len(reached) == len(own) > 0,
        len(own),
    )
    reached.clear()
    route = subprocess.run(["route", "-n", "get", "default"], capture_output=True, text=True).stdout
    router = re.search(r"gateway: (\S+)", route).group(1)
    targets = [
        f"{ip}:{port}"
        for ip in [*own, "192.168.127.1", "127.0.0.1", "0.0.0.0", "10.0.2.2", "192.168.64.1"]
    ]
    targets += [
        f"{router}:80",
        f"{router}:443",
        f"{router}:53",
        "100.100.100.100:80",
        "198.19.249.3:80",
        "169.254.169.254:80",
    ]
    script = (
        'for t in %s; do timeout 4 bash -c "echo > /dev/tcp/${t%%:*}/${t##*:}" 2>/dev/null && echo OPEN $t; done; echo done'
        % " ".join(targets)
    )
    got = rig.run(A, script)
    check(
        f"{len(targets)} addresses of the Mac and its networks are out of reach",
        got["output"] == "done\n",
        got["output"],
    )
    got = rig.run(
        A,
        "for i in %s %s; do ping -c1 -W2 $i >/dev/null && echo PING $i; done; echo done"
        % (router, own[0]),
    )
    check("ping to the router and the Mac fails", got["output"] == "done\n", got["output"])
    check("nothing arrived at the Mac", not reached, reached)
    listener.close()
    with open(f"{rig.state}/s/record/{A}.jsonl") as f:
        record = [json.loads(line) for line in f]
    check(
        "the record has time, member and destination",
        all(r["time"] and r["member"] == A and r["dst"] for r in record),
        len(record),
    )
    check(
        "the record has the refused ones",
        any(r["event"] == "deny" and r["dst"].startswith(router) for r in record),
    )
    check(
        "the record has the names",
        any(r["event"] == "dns" and "www.python.org" in r["detail"] for r in record),
    )


def packages(rig):
    got = rig.run(
        A,
        "apt-get update -qq && apt-get install -y -qq cowsay >/dev/null 2>&1; /usr/games/cowsay moo | tail -1; "
        "uv venv -q v && uv pip install -q -p v cowsay && v/bin/python -c 'import cowsay; print(\"venv\")'; "
        "pip install -q humanize 2>/dev/null; python3 -c 'import humanize; print(\"pip\")'",
    )
    check(
        "apt, uv and pip install",
        got["exit"] == 0 and "venv\npip\n" in got["output"],
        got["output"][-300:],
    )
    rig.call("stop", A)
    got = rig.run(
        A,
        "/usr/games/cowsay moo >/dev/null && v/bin/python -c 'import cowsay' && python3 -c 'import humanize' && echo kept",
    )
    check("they are still there in a new VM", got["output"] == "kept\n", got["output"])
    rig.run(A, "rm -rf /usr/bin /usr/lib/aarch64-linux-gnu/libc.so.6 2>/dev/null; true")
    check(
        "a broken system does not break the channel",
        rig.call("start", A, job="x", cmd="true")[0] == 200,
    )
    check(
        "the workspace of someone else is not touched",
        rig.run(B, "ls /work | wc -l; command -v cowsay; ls /usr/games")["output"].startswith(
            "0\n"
        ),
    )
    check(
        "reset gives a new one",
        rig.call("reset", A)[1] == {"state": "absent"} and rig.run(A, "ls /work")["exit"] == 0,
    )


def browser(rig):
    page = """from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    page = p.chromium.launch(args=["--no-sandbox"]).new_page()
    page.goto("https://zh.wikipedia.org/wiki/Special:Search")
    box = page.locator("#searchText input")  # the site replaces the one in its header while it loads
    box.fill("台北101")
    box.press("Enter")
    page.wait_for_url(lambda url: "Special:" not in url)
    page.screenshot(path="page.png")
    print(page.title())
"""
    rig.call("put", A, path="page.py", data=base64.b64encode(page.encode()).decode())
    got = rig.run(A, "python3 page.py")
    check(
        "the browser fills in a form and follows it", "101" in got["output"], got["output"][-300:]
    )
    code, shot = rig.call("get", A, path="page.png")
    check("and takes a picture", code == 200 and len(shot["data"]) > 20_000, code)


def two(rig):
    fill = "python3 -c \"import time; b=bytearray(2400<<20); b[::4096]=b'x'*len(b[::4096]); print('full',flush=True); time.sleep(20)\""
    done = {}
    threads = [
        threading.Thread(target=lambda ws=ws: done.update({ws: rig.run(ws, fill)})) for ws in (A, B)
    ]
    for thread in threads:
        thread.start()
    time.sleep(12)
    check("two VMs at once", rig.vms() == 2, rig.vms())
    code, answer = rig.call("start", C, job="c", cmd="true")
    check(
        "a third one is refused while both work",
        (code, answer["error"]) == (409, "all_busy"),
        answer,
    )
    level = subprocess.run(
        ["sysctl", "-n", "kern.memorystatus_vm_pressure_level"], capture_output=True, text=True
    ).stdout.strip()
    check("the Mac has no lack of memory with 2.4 GB in use in each", level == "1", level)
    for thread in threads:
        thread.join()
    check("both filled their memory", all(done[ws]["output"] == "full\n" for ws in (A, B)), done)
    got = rig.run(A, "python3 -c 'b=[]\nwhile True: b.append(b\"x\"*(16<<20))'; echo $?")
    check(
        "too much memory ends the command, not the VM", got["output"].strip().endswith("137"), got
    )
    check(
        "the third one takes the place of the one idle for longest",
        rig.run(C, "echo c")["output"] == "c\n" and rig.vms() == 2,
    )
    states = [rig.call("state", ws)[1]["state"] for ws in (A, B, C)]
    check("that was B", states == ["running", "stopped", "running"], states)


def ends(rig):
    took = None
    rig.run(A, "echo 1 > f; (sleep 1; echo late > late) & true")
    time.sleep(2)
    took = rig.wait_state(A, "stopped", 60)
    check("an idle VM ends", took is not None, took)
    check(
        "what a background process wrote before that is there",
        rig.run(A, "cat late")["output"] == "late\n",
    )
    rig.call("start", A, job="u", cmd="sleep 1000")
    took = rig.wait_state(A, "stopped", 60)
    check("a job that nobody polls ends", took is not None, took)
    check(
        "its caller learns why",
        rig.call("poll", A, job="u")[1] == {"state": "lost", "why": "unwatched"},
        rig.call("poll", A, job="u"),
    )
    done = {}
    thread = threading.Thread(target=lambda: done.update(rig.run(A, "sleep 1000")))
    thread.start()
    time.sleep(5)
    begun = time.monotonic()
    code, _ = rig.call("stop", A)
    took = time.monotonic() - begun
    thread.join()
    check(
        "stop ends a running command",
        code == 200 and took < 5 and done["why"] == "stopped",
        (round(took, 2), done),
    )
    rig.call("start", A, job="r", cmd="echo b > /proc/sysrq-trigger")
    begun = time.monotonic()
    while (seen := rig.call("poll", A, job="r")[1])["state"] == "running":
        if time.monotonic() > begun + 45:
            break
        time.sleep(0.5)
    check(
        "a reset inside the VM is noticed",
        seen == {"state": "lost", "why": "vm_gone"},
        (round(time.monotonic() - begun, 1), seen),
    )
    check("and the next command works", rig.run(A, "cat f")["output"] == "1\n")
    rig.call("start", A, job="k", cmd="sleep 1000")
    rig.manager.send_signal(signal.SIGKILL)
    rig.manager.wait()
    begun = time.monotonic()
    while rig.vms() and time.monotonic() < begun + 90:
        time.sleep(1)
    check("without a manager the VM ends by itself", not rig.vms(), round(time.monotonic() - begun))
    rig.start()
    check("a new manager ends the network that is left", rig.nets() == 0, rig.nets())
    rig.call("start", A, job="k2", cmd="sleep 1000")
    rig.manager.send_signal(signal.SIGKILL)
    rig.manager.wait()
    rig.start()
    check("a new manager ends the VM that is left", rig.vms() == 0, rig.vms())
    check("and the workspace works", rig.run(A, "cat f")["output"] == "1\n")


def long(rig):
    begun = time.monotonic()
    got = rig.run(A, "for i in $(seq 20); do echo $i; sleep 10; done; echo end", limit=260)
    check(
        "a command of 200 s runs to its end",
        got["output"].endswith("20\nend\n") and time.monotonic() - begun > 199,
        got["output"][-20:],
    )


def main():
    tests = {f.__name__: f for f in (basics, network, packages, browser, two, ends, long)}
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", required=True)
    parser.add_argument("--net", required=True)
    parser.add_argument("--only", default=",".join(tests))
    args = parser.parse_args()
    rig = Rig(args)
    try:
        for name in args.only.split(","):
            print("---- " + name, flush=True)
            tests[name](rig)
    finally:
        rig.close()
    print(f"{len(failures)} failed")
    sys.exit(bool(failures))


if __name__ == "__main__":
    main()
