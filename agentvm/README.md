# Agent VMs

A small Linux VM for each member, on an Apple silicon Mac. A caller runs commands in it as root and
exchanges files with it. The VM reaches the internet, but neither the Mac nor the networks the Mac is
attached to. Each connection is recorded.

```
caller --HTTP, 127.0.0.1--> manager.py --vsock--> guest/agent.py, PID 1 of the VM
                               | starts per VM
                               +-- vfkit        the VM (Apple Virtualization framework)
                               +-- agentvm-net  its network card: policy, NAT, record
```

| Path | Content |
|---|---|
| `manager.py` | The service on the Mac. Python 3.9, standard library only, so the `python3` of macOS runs it. |
| `guest/agent.py` | Runs in the VM, as part of the read-only image. |
| `net/` | `agentvm-net` in Go, built on `gvisor-tap-vsock`. |
| `image/build.sh` | Builds kernel and system image from the signed Ubuntu archive. |
| `tests/live.py` | Acceptance test on real VMs. |
| `../tests/test_agentvm.py` | Unit tests with a stand-in for vfkit. CI runs them. |

## What a member gets

- Root on Ubuntu 24.04 with Python 3.12, uv, numpy, Pillow, pypdf, ffmpeg, jq, git, a C compiler,
  the usual command line tools, and Playwright with a headless Chromium. `apt`, `pip` and `uv` install more.
- `/work`, where commands start. Files and installed packages stay until `reset`. After an update of
  the image the files stay and the installed packages are gone.
- 3 GB of memory and 2 CPUs. The disk file grows up to 10 GB.
- No time limit for a command and no limit on traffic.

A VM ends after 5 minutes without a job and without requests, or 15 minutes after the last poll of a
running job. Two VMs run at once. A third workspace takes the place of the one that has been idle for
longest; when both run a job, the call is refused with `all_busy`.

## Boundaries

- **The VM is the wall.** The commands in it are root on purpose. The guest has no folder of the Mac,
  no credentials and no way to the manager other than the replies to its requests. The manager treats
  each reply as hostile: a reply that breaks the protocol ends the VM.
- **Network.** `net/policy.go` admits public IPv4 addresses only. It refuses private and reserved
  ranges, each network the Mac is attached to at that moment, and the entries of `deny_file`. Put the
  public address of the home router there: no range tells it apart from the rest of the internet. The
  file is read again when it changes, and a file that cannot be read refuses everything.
- **Record.** `<state>/record/<member>.jsonl` holds a line for each connection: time, member,
  destination, bytes in both directions. A DNS question over UDP also gets a line with the name. A name
  that the VM looks up over TCP or HTTPS is not recorded, only the connection to the server. A connection that cannot be recorded is not made. A
  file is replaced at 50 MB, and five are kept.
- **The caller** needs the secret and names only the member. Memory, disk size and paths come from the
  configuration file.
- **Disk.** Each member has one file, `<state>/disks/<member>.img`. A VM starts only when `lsof` shows
  that no process has that file open. The Mac never mounts it.

## Calls

`POST /<call>` with `Authorization: Bearer <secret>` and a JSON object. `ws` is the Discord ID of the
member, 1 to 20 digits, and is required in each call.

| Call | Further fields | Answer |
|---|---|---|
| `start` | `job`, `cmd` | `{"state": "running"}`. Boots the VM if needed. While the VM runs, sending the latest `start` again does not run the command again. |
| `poll` | `job` | `state` is `running`, `ended` or `lost`. The first two come with `output`, `truncated`, `exit`, `run_s` and `quiet_s`, the seconds since the last output. `lost` comes with `why`. |
| `put` | `path`, `data` (base64) | `{"size": n}` |
| `get` | `path` | `{"data": base64}` |
| `files` | | The files directly in `/work/out`, last changed first: `name`, `size`, `changed`. A list over 1 MB is cut off at the end. |
| `stop` | | Ends the VM and the job in it. Returns when the VM is gone. |
| `reset` | | As `stop`, and deletes the disk. |
| `state` | | `absent`, `stopped`, `starting`, `running` or `stopping` |

`output` holds the first and the last 32 KB of what a job wrote. Relative paths start at `/work`. A
file may have 50 MB.

| Error | Meaning |
|---|---|
| 409 `busy` | Another request of this workspace is under way. Try again. |
| 409 `other_job` | A job with another name runs in this workspace. |
| 409 `all_busy` | Each VM runs a job. |
| 409 `not_running` | `get` or `files` without a VM. |
| 500 `disk_broken` | The disk cannot be used. Only `reset` helps. |
| 502 | The VM ended during the request; the reason is in `error`. |
| 503 `host_low` | The Mac is short of memory or disk. |
| 503 `disk_in_use` | A VM that was killed is not gone yet. |
| 507 `too_many_workspaces` | `max_workspaces` disks exist. |

## Install

1. `brew install vfkit go`
2. `cd net && go build -o ~/agentvm/bin/agentvm-net .`
3. Run `image/build.sh OUT` as root on arm64 Ubuntu 24.04, best in a machine that is deleted
   afterwards, and copy `OUT` to the Mac. `SHA256SUMS` and `packages.txt` in it name what was built.
4. Write a secret of at least 32 characters to a file with mode 600.
5. Write the configuration, a JSON object. Required are `state`, `secret_file`, `vfkit`, `net`,
   `kernel` (`Image`), `initrd` and `base`. `DEFAULTS` in `manager.py` lists the rest. The path of
   `state` has to be short, because macOS limits the length of socket paths.
6. `python3 manager.py CONFIG.json`

Set `copies` to a folder outside `state` but on the same volume. When a VM ends and the last copy of
its disk is older than 20 hours, the manager copies the disk there. The copy shares its blocks with
the disk, so it is there at once and needs space only for what changes later. To restore a disk, stop
the manager and copy `<copies>/<member>.img` to `<state>/disks/`. A `reset` deletes the copy too.
The copies are on the same Mac and do not survive its loss.

The manager may be killed at any time. Its successor ends the VMs that it left before it accepts
calls.

## Tests

```
uv run pytest tests/test_agentvm.py
cd agentvm/net && go test -race ./...
python3 agentvm/tests/live.py --image DIR --net PROGRAM [--only basics,network,packages,browser,two,ends,long]
```

`live.py` needs the Mac and starts VMs with up to 6 GB of memory together.
Run it after a change to `manager.py`, `guest/`, `net/` or `image/`. A change to `guest/agent.py`
needs a new image first.
