"""The agent VM manager against tests/fake_vfkit.py. agentvm/tests/live.py tests real VMs."""

import importlib.util
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
A, B, C = "1001", "1002", "1003"
SECRET = "s" * 32


def load(path):
    spec = importlib.util.spec_from_file_location(f"agentvm_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # a dataclass looks itself up there
    spec.loader.exec_module(module)
    return module


manager = load(ROOT / "agentvm" / "manager.py")
agent = load(ROOT / "agentvm" / "guest" / "agent.py")

pytestmark = pytest.mark.skipif(
    not os.path.exists(manager.LSOF), reason="the manager proves with lsof that a disk is free"
)
gnu_only = pytest.mark.skipif(
    sys.platform != "linux", reason="the file commands of the guest are GNU"
)


@pytest.fixture
def home():
    # Not tmp_path: the sockets in it need a short path.
    path = os.path.realpath(tempfile.mkdtemp(prefix="agentvm", dir="/tmp"))
    yield pathlib.Path(path)
    shutil.rmtree(path)


@pytest.fixture
def fake(home):
    """Sets how the VMs that start from now on behave, see fake_vfkit.py."""

    def behave(**settings):
        settings["agent"] = str(ROOT / "agentvm" / "guest" / "agent.py")
        (home / "fake.json").write_text(json.dumps(settings))

    behave()
    return behave


@pytest.fixture
def config(home, fake):
    def make(**changes):
        for name in ("vfkit", "net"):
            program = home / name
            program.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$0.py" "$@"\n')
            program.chmod(0o755)
            shutil.copy(ROOT / "tests" / "fake_vfkit.py", home / f"{name}.py")
        for name in ("kernel", "initrd", "base"):
            (home / name).write_text(name)
        (home / "secret").write_text(SECRET)
        values = {
            "state": str(home / "s"),
            "secret_file": str(home / "secret"),
            **{name: str(home / name) for name in ("vfkit", "net", "kernel", "initrd", "base")},
            "port": 0,
            "disk_mb": 1,
            "min_free_gb": 0,
            "max_pressure": 4,
            "answer_s": 2,
            "boot_s": 10,
            "wait_s": 1,
            **changes,
        }
        (home / "config.json").write_text(json.dumps(values))
        return manager.load_config(home / "config.json")

    return make


@pytest.fixture
def vms(config):
    made = []

    def make(**changes):
        made.append(manager.Manager(config(**changes)))
        return made[-1]

    yield make
    for one in made:
        one.close()
        one.lock.close()


def ended(vms, ws, job, limit=10):
    until = time.monotonic() + limit
    while time.monotonic() < until:
        seen = vms.poll(ws, job)
        if seen["state"] != "running":
            return seen
        time.sleep(0.02)
    raise AssertionError(f"still running: {seen}")


def wait_state(vms, ws, wanted, limit=10):
    until = time.monotonic() + limit
    while vms.state(ws) != wanted:
        assert time.monotonic() < until, vms.state(ws)
        time.sleep(0.02)


def refusal(call, *args, **fields):
    with pytest.raises(manager.Refused) as caught:
        call(*args, **fields)
    return caught.value.http, caught.value.body["error"]


# ---- jobs
def test_a_job_reports_its_output_and_exit_code(vms):
    one = vms()
    assert one.state(A) == "absent"
    assert one.start(A, "j1", "echo out; echo err >&2; exit 3") == {"state": "running"}
    seen = ended(one, A, "j1")
    assert (seen["state"], seen["exit"], seen["output"]) == ("ended", 3, "out\nerr\n")
    assert one.state(A) == "running"


def test_a_running_job_shows_what_it_wrote_so_far(vms):
    one = vms()
    one.start(A, "j1", "echo first; sleep 30")
    until = time.monotonic() + 5
    while not (seen := one.poll(A, "j1"))["output"]:
        assert time.monotonic() < until
    assert (seen["state"], seen["output"]) == ("running", "first\n")


def test_a_start_sent_twice_runs_once(vms):
    one = vms()
    for _ in range(2):
        one.start(A, "j1", "echo ran >> count; cat count")
        assert ended(one, A, "j1")["output"] == "ran\n"
    one.start(A, "j2", "echo ran >> count; cat count")  # the control: another name does run
    assert ended(one, A, "j2")["output"] == "ran\nran\n"


def test_one_job_at_a_time_in_a_workspace(vms):
    one = vms()
    one.start(A, "j1", "sleep 30")
    assert refusal(one.start, A, "j2", "true") == (409, "other_job")
    assert one.poll(A, "j2") == {"state": "lost", "why": "no_such_job"}
    assert one.poll(A, "j1")["state"] == "running"


# ---- slots
def test_an_idle_vm_makes_room_and_a_busy_one_does_not(vms):
    one = vms(max_vms=2)
    one.start(A, "a", "sleep 30")
    one.start(B, "b", "true")
    ended(one, B, "b")
    synced = f"{one.disks}/{B}.img.synced"
    os.unlink(synced)  # from the end of the job; background processes may have written since
    one.start(C, "c", "sleep 30")
    assert [one.state(ws) for ws in (A, B, C)] == ["running", "stopped", "running"]
    assert os.path.exists(synced)
    assert refusal(one.start, B, "b2", "true") == (409, "all_busy")
    assert [one.state(ws) for ws in (A, B, C)] == ["running", "stopped", "running"]


def test_the_number_of_workspaces_is_bounded(vms):
    one = vms(max_workspaces=1)
    one.start(A, "a", "true")
    assert refusal(one.start, B, "b", "true") == (507, "too_many_workspaces")
    one.reset(A)
    one.start(B, "b", "true")


def test_a_host_without_room_starts_nothing(vms):
    one = vms(min_free_gb=10**6)
    assert refusal(one.start, A, "a", "true") == (503, "host_low")
    assert one.state(A) == "absent"


# ---- the end of a VM
def test_stop_ends_a_job_and_keeps_the_files(vms):
    one = vms()
    one.start(A, "a", "echo kept > file; echo written; sleep 30")
    while not one.poll(A, "a")["output"]:
        pass
    pid = one.vms[A].proc.pid
    one.stop(A)
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    assert one.state(A) == "stopped"
    assert one.poll(A, "a") == {"state": "lost", "why": "stopped"}
    one.start(A, "b", "cat file")
    assert ended(one, A, "b")["output"] == "kept\n"


def test_a_stop_during_the_boot_wins(vms, fake):
    fake(guest="never_ready")
    one = vms()
    seen = []
    request = threading.Thread(target=lambda: seen.append(refusal(one.start, A, "a", "true")))
    request.start()
    wait_state(one, A, "starting")
    one.stop(A)
    request.join(5)
    assert seen == [(502, "stopped")]
    assert one.state(A) == "absent"  # the disk never became ready, so nothing of it is left


def test_a_stop_also_ends_a_request_that_has_no_vm_yet(vms):
    one = vms()
    seen = []
    with one.placing:  # another workspace is being placed
        request = threading.Thread(target=lambda: seen.append(refusal(one.start, A, "a", "true")))
        request.start()
        while not one.turns[A].locked():
            time.sleep(0.01)
        one.stop(A)
    request.join(5)
    assert seen == [(502, "stopped")]
    assert one.state(A) == "absent"


def test_no_second_vm_while_the_disk_is_open(vms, fake):
    fake(linger="3")
    one = vms(release_s=0.3)
    one.start(A, "a", "true")
    assert refusal(one.stop, A) == (503, "disk_in_use")
    assert refusal(one.start, A, "b", "true") == (503, "disk_in_use")
    fake()
    time.sleep(3)
    one.start(A, "b", "echo again")
    assert ended(one, A, "b")["output"] == "again\n"


def test_a_stopped_vm_gives_up_its_place_once_its_disk_is_closed(vms, fake):
    fake(linger="3")
    one = vms(release_s=0.3)
    one.start(A, "a", "sleep 30")
    fake()
    one.start(B, "b", "sleep 30")
    assert refusal(one.stop, A) == (503, "disk_in_use")
    assert refusal(one.start, C, "c", "true") == (503, "disk_in_use")
    time.sleep(3)
    one.start(C, "c", "true")
    assert (one.state(A), one.state(B)) == ("stopped", "running")


def test_an_idle_vm_ends_and_a_watched_job_does_not(vms):
    one = vms(idle_s=0.5, unwatched_s=60)
    one.start(A, "a", "true")
    one.start(B, "b", "sleep 30")
    wait_state(one, A, "stopped")
    assert one.ended[A] == "idle"
    assert one.state(B) == "running"


def test_a_job_that_nobody_polls_ends(vms):
    one = vms(idle_s=60, unwatched_s=0.5)
    one.start(A, "a", "sleep 30")
    wait_state(one, A, "stopped")
    assert one.poll(A, "a") == {"state": "lost", "why": "unwatched"}


def test_a_dead_vm_is_noticed(vms):
    one = vms()
    one.start(A, "a", "sleep 30")
    one.vms[A].proc.kill()
    wait_state(one, A, "stopped")
    assert one.poll(A, "a") == {"state": "lost", "why": "vm_gone"}


def test_a_dead_network_ends_the_vm(vms):
    one = vms()
    one.start(A, "a", "sleep 30")
    one.vms[A].net.kill()
    wait_state(one, A, "stopped")


def test_the_programs_get_no_variable_of_the_manager(vms, home, monkeypatch):
    monkeypatch.setenv("OPERATOR_TOKEN", "x")
    vms().start(A, "a", "true")
    seen = [json.loads(line) for line in (home / "variables").read_text().splitlines()]
    assert len(seen) == 2 and not any("OPERATOR_TOKEN" in names for names in seen)


def test_no_vm_without_its_network(vms, fake):
    fake(guest="no_network")
    one = vms()
    assert refusal(one.start, A, "a", "true") == (500, "vm_did_not_start")
    assert one.vms == {}


def test_a_copy_of_the_disk_is_kept_once_a_day(vms, home):
    one, copy = vms(copies=str(home / "copies")), home / "copies" / f"{A}.img"
    disk = home / "s" / "disks" / f"{A}.img"
    one.start(A, "a", "true")
    ended(one, A, "a")
    assert not copy.exists()  # never of a disk that a VM may write to

    def write(content):  # not at an end, where the manager wants zeros
        disk.write_bytes(bytes(1000) + content.encode() + bytes((1 << 20) - 1003))

    write("one")
    one.stop(A)
    assert copy.read_bytes() == disk.read_bytes()

    def again(content):
        one.start(A, content, "true")
        write(content)
        one.stop(A)
        return copy.read_bytes()[1000:1003].decode()

    assert again("two") == "one"
    os.utime(copy, (0, 0))
    assert again("six") == "six"
    one.reset(A)
    assert not copy.exists() and not list((home / "copies").iterdir())


def test_a_broken_disk_does_not_replace_the_copy(vms, home, fake):
    one, copy = vms(copies=str(home / "copies")), home / "copies" / f"{A}.img"
    one.start(A, "a", "true")
    one.stop(A)
    os.utime(copy, (0, 0))
    fake(guest="disk_broken")
    assert refusal(one.start, A, "b", "true") == (500, "disk_broken")
    assert copy.stat().st_mtime == 0


def test_a_disk_that_breaks_before_an_idle_end_does_not_replace_the_copy(vms, home):
    one, copy = vms(copies=str(home / "copies"), idle_s=1), home / "copies" / f"{A}.img"
    one.start(A, "a", "true")
    one.stop(A)
    os.utime(copy, (0, 0))
    one.start(A, "b", "true")
    ended(one, A, "b")
    (home / "sync_fails").touch()
    wait_state(one, A, "stopped")
    assert one.ended[A] == "disk_broken"
    assert copy.stat().st_mtime == 0


def test_reset_deletes_the_disk(vms):
    one = vms()
    one.start(A, "a", "true")
    one.reset(A)
    assert one.state(A) == "absent"


def test_a_new_manager_kills_the_vms_of_the_last_one(vms, config):
    one = vms()
    one.start(A, "a", "sleep 30")
    left = one.vms[A]
    one.lock.close()  # as if it had been killed: its VMs run on, its lock is free
    bystander = subprocess.Popen(["/bin/sleep", "30"])
    try:
        two = vms()
        assert left.proc.wait(5) == left.net.wait(5) == -9
        assert bystander.poll() is None
        assert two.state(A) == "stopped"
    finally:
        bystander.kill()
        bystander.wait()


def test_two_managers_do_not_share_a_state_dir(vms):
    vms()
    with pytest.raises(SystemExit, match="another manager"):
        vms()


# ---- a guest that a member has taken over
@pytest.mark.parametrize(
    ("mode", "why"),
    [
        ("other_banner", "bad_banner"),
        ("other_nonce", "bad_reply"),
        ("unknown_status", "bad_reply"),
        ("not_a_bool", "bad_reply"),
        ("huge_output", "bad_reply"),
        ("hangs_up", "vm_gone"),
        ("silent", "no_answer"),
    ],
)
def test_a_guest_that_breaks_the_protocol_loses_its_vm(vms, fake, mode, why):
    fake(guest=mode)
    one = vms(boot_s=2)
    assert refusal(one.start, A, "a", "true") == (502, why)
    assert one.vms == {}
    fake()
    one.start(A, "a", "echo fine")
    assert ended(one, A, "a")["output"] == "fine\n"


def test_bytes_that_nobody_asked_for_end_the_vm(vms, fake):
    fake(guest="unasked_bytes")
    one = vms()
    assert refusal(one.start, A, "a", "true")[0] == 502
    assert one.vms == {}


def test_a_broken_disk_is_reported_as_such(vms, fake):
    fake(guest="disk_broken")
    assert refusal(vms().start, A, "a", "true") == (500, "disk_broken")


@pytest.mark.parametrize("offset", [0, 511, (1 << 20) - 512, (1 << 20) - 1, 1 << 20])
def test_a_disk_that_looks_like_an_image_format_does_not_boot(vms, offset):
    one = vms()
    one.start(A, "a", "true")
    one.stop(A)
    with open(f"{one.disks}/{A}.img", "r+b") as disk:
        disk.seek(4096)
        disk.write(b"data")  # the control: what lies between the ends is not looked at
    one.start(A, "b", "true")
    one.stop(A)
    with open(f"{one.disks}/{A}.img", "r+b") as disk:
        disk.seek(offset)
        disk.write(b"Q")
    assert refusal(one.start, A, "c", "true") == (500, "disk_broken")
    assert one.vms == {}


# ---- files
@gnu_only
def test_files_go_in_and_come_out(vms):
    one = vms()

    def call(name, **fields):
        return manager.handle(one, name, json.dumps({"ws": A, **fields}))

    assert call("put", path="in/a b.txt", data="aGVsbG8=") == {"size": 5}
    one.start(A, "a", "mkdir out; tr a-z A-Z < 'in/a b.txt' > 'out/c d.txt'")
    ended(one, A, "a")
    (listed,) = call("files")["files"]
    assert (listed["name"], listed["size"]) == ("c d.txt", 5)
    assert call("get", path="out/c d.txt") == {"data": "SEVMTE8="}
    assert refusal(call, "get", path="out/none") == (422, "get_failed")


@gnu_only
def test_a_file_over_the_limit_is_refused(vms):
    one = vms(max_file=5)
    one.start(A, "a", "printf 12345 > five; printf 123456 > six")
    ended(one, A, "a")
    assert manager.handle(one, "get", json.dumps({"ws": A, "path": "five"}))
    assert refusal(manager.handle, one, "get", json.dumps({"ws": A, "path": "six"})) == (
        413,
        "too_big",
    )


@gnu_only
def test_an_empty_file_is_on_the_disk_too(vms, home):
    one = vms()
    one.start(A, "a", "true")
    ended(one, A, "a")
    synced = home / "s" / "disks" / f"{A}.img.synced"
    synced.unlink()
    manager.handle(one, "put", json.dumps({"ws": A, "path": "empty", "data": ""}))
    assert synced.exists()


@gnu_only
def test_a_long_list_of_files_does_not_end_the_vm(vms):
    one = vms()
    make = "import os; os.mkdir('out'); [open(f'out/{i:0250}', 'w').close() for i in range(5000)]"
    one.start(A, "a", f'python3 -c "{make}"; touch -d 2100-01-01 out/new')
    ended(one, A, "a")
    files = manager.handle(one, "files", json.dumps({"ws": A}))["files"]
    assert files[0]["name"] == "new"
    assert 3000 < len(files) < 5000
    assert one.state(A) == "running"


def test_a_list_is_cut_between_two_files():
    listing = b"1 10.5 old\0002 30.5 new\0003 20.5 mid\0"
    assert agent.newest(listing, 100) == b"2 30.5 new\0003 20.5 mid\0001 10.5 old\0"
    assert agent.newest(listing, 23) == b"2 30.5 new\0003 20.5 mid\0"
    assert agent.newest(listing, 21) == b"2 30.5 new\0"
    assert agent.newest(b"", 100) == b""


def test_a_size_that_is_costly_to_convert_is_left_out(vms, monkeypatch):
    one = vms()
    rows = b"9" * 900_000 + b" 0 a\0" + b"7 0 b\0"
    monkeypatch.setattr(one, "file", lambda *args: rows)
    files = manager.handle(one, "files", json.dumps({"ws": A}))["files"]
    assert files == [{"name": "b", "size": 7, "changed": "0"}]


# ---- the caller
@pytest.mark.parametrize(
    ("call", "fields", "error"),
    [
        ("stop", {"ws": "../x"}, "bad_ws"),
        ("stop", {"ws": "1\n"}, "bad_ws"),
        ("stop", {"ws": 1}, "bad_ws"),
        ("stop", {}, "bad_ws"),
        ("stop", {"ws": A, "mem_mb": 9}, "bad_fields"),
        ("start", {"ws": A, "job": "j"}, "bad_fields"),
        ("start", {"ws": A, "job": "j", "cmd": ["x"]}, "bad_cmd"),
        ("start", {"ws": A, "job": "j", "cmd": "a\0b"}, "bad_cmd"),
        ("start", {"ws": A, "job": "j" * 101, "cmd": "x"}, "too_long"),
        ("start", {"ws": A, "job": "j", "cmd": "\ud800"}, "bad_text"),
        ("put", {"ws": A, "path": "p", "data": "%"}, "bad_data"),
    ],
)
def test_a_bad_request_is_refused_before_a_vm_starts(vms, call, fields, error):
    one = vms()
    assert refusal(manager.handle, one, call, json.dumps(fields)) == (400, error)
    assert one.vms == {}


def test_http_needs_the_secret(vms):
    server = manager.Server(vms(), SECRET)
    threading.Thread(target=server.serve_forever, daemon=True).start()

    def post(path, secret, body=b'{"ws": "1001"}'):
        request = urllib.request.Request(
            f"http://127.0.0.1:{server.server_port}{path}",
            body,
            {"Authorization": f"Bearer {secret}"},
        )
        try:
            with urllib.request.urlopen(request, timeout=5) as reply:
                return reply.status, json.load(reply)
        except urllib.error.HTTPError as error:
            return error.code, json.load(error)

    try:
        assert post("/state", SECRET) == (200, {"state": "absent"})
        assert post("/state", "x" * 32) == (401, {"error": "unauthorized"})
        assert post("/_disk", SECRET) == (404, {"error": "no_such_call"})
        assert post("/state", SECRET, b"[]") == (400, {"error": "bad_json"})
    finally:
        server.shutdown()
        server.server_close()


# ---- the operator
def test_a_path_that_vfkit_would_split_is_refused(config, home):
    odd = home / "a,b"
    odd.write_text("")
    with pytest.raises(SystemExit, match="kernel"):
        config(kernel=str(odd))
    with pytest.raises(SystemExit, match="base: no file"):
        config(base=str(home / "missing"))
    with pytest.raises(SystemExit, match="too long"):
        config(state="/tmp/" + "x" * 80)


def test_the_vm_gets_no_folder_of_the_mac_and_one_network_card(config):
    argv = manager.vfkit_argv(config(), A, "/disk", "image")
    kinds = [argv[i + 1].split(",")[0] for i, word in enumerate(argv) if word == "--device"]
    assert kinds == ["virtio-blk", "virtio-blk", "virtio-vsock", "virtio-net", "virtio-rng"]
    assert argv[argv.index("--device") + 1].endswith("base,readonly")
    assert "mem_mb" not in " ".join(argv) and argv[argv.index("--memory") + 1] == "3072"


def test_the_deny_file_reaches_the_network_program(config, home):
    assert "-deny-file" not in manager.net_argv(config(), A)
    argv = manager.net_argv(config(deny_file=str(home / "deny")), A)
    assert argv[-2:] == ["-deny-file", str(home / "deny")]
    assert argv[argv.index("-member") + 1] == A
