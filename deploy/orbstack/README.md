# Running the stack on an OrbStack machine

These files run the compose stack inside an OrbStack isolated Linux machine (Debian 12 with
docker-ce and systemd) on a Mac. Nothing in the stack starts by itself: Docker's restart policy is
off for every service, and `dcb-up` brings the stack up only after the container firewall is in
force and a probe from every compose network has shown it works. A guard keeps the stack running
and, when a problem outlasts its own repairs, asks the Mac to wake a headless `claude -p` that may
diagnose and restart services, nothing more.

`machine/` mirrors the absolute paths the files are installed to on the machine; `mac/` holds the
Mac side.

## What each piece does

| File | Purpose |
|---|---|
| `machine/usr/local/sbin/dcb-firewall` | Owns `DOCKER-USER` and `DCB-INPUT` (IPv4 and IPv6): containers reach the internet but no private or special address (the Mac, the LAN, the router's WAN address, OrbStack's networks, the machine's own services). Loads atomically and verifies the live chains. The only exceptions are the llm bridge's gateway on `DCB_LLM_RELAY_PORT` (local LLM relay), `DCB_IMG_RELAY_PORT` (image service relay), `DCB_CARD_RELAY_PORT` (card recognition relay) and `DCB_AGENT_RELAY_PORT` (relay to the members' virtual machines), each only when set (below). |
| `machine/usr/local/sbin/dcb-probe` | Positive control for the firewall, run from each network it is given: blocked targets must be unreachable, public ones reachable, and every subnet must lie in the Docker pool, except compose.yaml's llm network (`172.31.254.0/24`), accepted only on its bridge `br-dcb-llm`. |
| `machine/usr/local/sbin/dcb-up` | The only path to "up": firewall, compose config check (every service `restart: "no"`), probe from every project network, `compose up -d`, then the containers' restart policies. Also refuses external and non-bridge networks, and any service that sets `network_mode`. A gate whose tool fails (`jq`, `docker inspect`) counts as failed, never as "nothing found": a running stack is stopped. Stops a running stack when the firewall fails or the probe finds a leak. |
| `machine/usr/local/sbin/dcb-guard` | Every 2 minutes: re-applies the firewall, starts missing services and restarts a bot unhealthy for too long (both through `dcb-up`), gives up after repeated crashes, flags gateway anomalies, and writes the wake request (below). |
| `machine/usr/local/sbin/dcb-deploy` | `dcb-deploy <merge commit>`: fast-forwards the checkout to that commit, builds as the checkout owner, runs `dcb-up --manual` and checks that the bot is healthy and connected. When that fails it puts the last good commit and its images back (below). |
| `machine/usr/local/sbin/dcb-auto-deploy` | Every 2 minutes: runs `dcb-deploy` for the tip of `main` once its CI has passed (below). |
| `machine/usr/local/sbin/dcb-data-refresh` | 05:00 daily: runs the one-shot `data-refresh` service (`docker compose --profile refresh run --rm data-refresh`) behind the same lock, firewall and probe gates as `dcb-up`. Never builds an image and never restarts the bot, which reloads the generated data itself. |
| `machine/usr/local/sbin/dcb-backup-export` | Encrypts the newest `backups/*.tar.gz` to the offsite recipient (`/etc/offsite-backup/recipient.pub`) and writes only ciphertext to stdout, for an offsite copy pulled from the Mac. |
| `machine/usr/local/share/dcb-probe/` | The probe image (alpine with netcat and dig) that `dcb-probe` builds on demand. |
| `machine/etc/systemd/system/` | `dcb-firewall.service` (before `docker.service`, which requires it through `docker.service.d/10-dcb-firewall.conf`), `dcb-up.timer` (boot and every 5 min), `dcb-guard.timer` (every 2 min), `dcb-data-refresh.timer` (05:00 Asia/Taipei, catches up after downtime), `dcb-auto-deploy.timer` (every 2 min). |
| `machine/etc/docker/daemon.json` | Fixed address pool and bridge range (must match `DCB_POOL_NETS`, `DCB_POOL_PREFIX` and `DCB_BIP_NET`), public DNS resolvers for containers, log limits. |
| `machine/etc/logrotate.d/dcb` | Weekly rotation of `/var/log/dcb/*.log`. |
| `dcb.default.example` | Every setting the scripts read, installed as `/etc/default/dcb`. |
| `mac/dcb-wake.sh` | Run by launchd every 2 minutes; turns the machine's wake request into a rate-limited `claude -p` and mails the report. |
| `mac/com.example.dcb-wake.plist` | launchd template for `dcb-wake.sh`. |
| `mac/dcb-wake.config.example` | Settings for `dcb-wake.sh`, installed as `~/.config/dcb-wake/config`. |
| `mac/dcb-llm-relay.py` | Host service relay (launchd, always running): keeps socat listeners open inside the machine through `orb` and splices each connection to a Mac service. One instance for the LLM server, a second one, with its own config, for the image service. |
| `mac/dcb-llm-relay.config.example` | Settings for `dcb-llm-relay.py`, installed as `~/.config/dcb-llm-relay/config`. |
| `mac/com.example.dcb-llm-relay.plist` | launchd template for `dcb-llm-relay.py`. |
| `mac/dcb-image-relay.config.example` | Settings for the image service's relay instance, installed as `~/.config/dcb-llm-relay/image.config`. |
| `mac/com.example.dcb-image-relay.plist` | launchd template for the image service's relay instance (`dcb-llm-relay.py` with that config as its argument). |
| `mac/com.example.local-llm.plist` | launchd template for the LLM server (`mlx_lm.server` on `127.0.0.1`). |
| `mac/agentvm-deny.sh`, `mac/com.example.agentvm-deny.plist` | launchd every 2 minutes: copies the router's WAN address that `dcb-firewall` found into the `deny_file` of the members' virtual machines. |
| `mac/dcb-cli-update.py`, `mac/com.example.dcb-cli-update.plist` | launchd every hour, work once a week: opens a pull request when Codex, Grok or Antigravity has a newer release (below). |

The checkout also needs a host-local `compose.override.yaml` (gitignored) that sets
`restart: "no"` on `bot`, `searxng` and `xsearch`; `dcb-up` refuses to start the stack
otherwise. `data-refresh` already has `restart: "no"` in `compose.yaml`.

### The data-refresh service and the gates

`compose config` without `--profile` leaves out the profiled `data-refresh` service, so `dcb-up`'s
restart-policy check and `dcb-guard`'s list of wanted services never include it, which is what
they should do: it runs only when called. `dcb-data-refresh` expands the profile and checks the whole
result instead, failing closed: every service, `data-refresh` included, must have restart policy
`"no"`, every compose network must be non-external with driver `bridge` (macvlan, ipvlan and
external networks bypass `DOCKER-USER`; `dcb-up` applies the same rule), no service may set `network_mode` (a host-mode container's traffic leaves through `OUTPUT`, which `DOCKER-USER` never sees), and every network any
service joins must already exist and pass `dcb-probe` (exit 0; a leak
or an inconclusive probe both skip the run) after the firewall has been applied, all before
`compose run`. The last line it prints must be `data-refresh: changed ...` or
`data-refresh: unchanged ...`; anything else counts as a failure.
While the checkout has a `.hold` file the refresh does nothing.

### Automatic deploys

A commit merged to `main` goes live without a manual step. `dcb-auto-deploy` reads the tip of
`origin/main`; when it is not deployed yet, it asks the GitHub API for the commit's GitHub Actions
check runs named `DCB_DEPLOY_CHECK` (the `test` job of `.github/workflows/ci.yml`). It calls
`dcb-deploy` only when there is at least one and all of them succeeded. The repository is public, so
no token is needed. GitHub does not have to reach the machine, and no Actions runner is installed on
it: a runner of a public repository could be made to run a stranger's pull request.

- **Anything pushed to `main` goes live** once CI passes, a direct push included.
- **Several merges close together** become one deploy: only the tip counts.
- **Each deploy restarts the bot.** The bot does not wait for answers in progress, so they are lost.
- **`.hold`** in the checkout pauses automatic deploys. `systemctl disable --now
  dcb-auto-deploy.timer` turns them off for good; `dcb-deploy <commit>` by hand keeps working.
- **Files under `deploy/orbstack/`** are not installed by a deploy: see "Update the machine".

`dcb-deploy` keeps the last good version: its commit in `$DCB_STATEDIR/deployed`, its images under
the tag `:dcb-good-<commit>`. When the build, `dcb-up` or the health check fails, it resets the
checkout to that commit, retags the images, removes containers and networks that only the failed
version started, and starts the stack through `dcb-up` again. Volumes and state files are not rolled
back, so a commit that changes a stored format has to stay readable by the previous version. A
network outage that starts during a deploy counts as a failure too.

After a good deploy it removes the images of older versions and trims the Docker build cache to
`DCB_BUILD_CACHE_MAX` (10GB when unset), least recently used first. The next build finds the layers
of this one only while they fit in that size (one build used 5.1 GB on 2026-12-30). When the trim
fails or takes over 5 minutes, `dcb-deploy.log` gets a `WARN` line and the deploy still counts as
good.

`$DCB_STATEDIR/deploying` exists while a deploy runs. When a reboot or a kill cuts one off, the file
stays: the next `dcb-up` (at the latest 5 minutes later) starts nothing from the half-finished state
and calls `dcb-deploy --recover`, which rolls back in the same way.

A failed or cut-off commit is written to `$DCB_STATEDIR/deploy-failed` and is not deployed
automatically again; push a fix, or run `dcb-deploy <commit>` once the cause is gone. What happened
goes into `$DCB_STATEDIR/deploy-failures` (the last 20), which a later good deploy leaves alone. The
Mac's `dcb-wake.sh` mails the last five lines through `DCB_WAKE_NOTIFY` whenever there is a new one
(at most `DCB_WAKE_MAX_PER_DAY` such mails a day) and does not wake Claude for it. After `ROLLBACK
... FAILED`, or when those containers and networks cannot be removed, the stack is not started and
`dcb-up` tries the rollback again on every run.

### Wake requests

`dcb-guard` tracks when it first saw each problem kind in `$DCB_STATEDIR/problems/`:

| Kind | Seen when |
|---|---|
| `gave-up` | the crash-loop backoff has given up on the bot |
| `not-running` | a service is not running, or compose config does not parse, even after `dcb-up` |
| `firewall` | `dcb-firewall` fails |
| `unhealthy` | the bot's healthcheck reports unhealthy (a restart's `starting` phase does not end it) |
| `gateway` | more than `DCB_GATEWAY_MAX` gateway stall or reconnect lines within `DCB_GATEWAY_WINDOW` |

A kind seen on every run for `DCB_WAKE_AFTER` seconds (600) is written to
`$DCB_STATEDIR/wake-request`, one line per kind (`<kind> <minutes>min <evidence>`), replaced
atomically on each run and removed once no problem has lasted that long. Nothing is requested
while `.hold` exists. The request changes none of the guard's own actions.

`dcb-wake.sh` on the Mac reads it through `orb -m <machine> -u root`, at most 4097 bytes with
`head -c`, and refuses a request not rewritten for 10 minutes (dcb-guard rewrites it on every run).
At most once per 30 minutes and 6 times a day, it runs
`claude -p --permission-mode auto --strict-mcp-config --disallowedTools "Edit Write NotebookEdit mcp__*"`
in its work directory (no MCP servers load, and `mcp__*` is denied). The prompt carries the scope
and, per problem kind, only the kind and how many minutes it has lasted: kinds come from a fixed
whitelist (anything else is printed as `unknown`) and the request's free-text evidence, like every
log line, stays out of the prompt; the report file keeps the raw request for the owner. Claude may
read status and logs, run `dcb-up --manual`, `dcb-firewall` and `dcb-probe`, and restart a compose
service; a given-up bot is restarted with `dcb-up --manual`, and dcb-guard removes the give-up
marker once the bot is healthy. It may not edit code, scripts, configuration or units,
rebuild, use git, read `.env` or any credential, delete data, touch `.hold`, stop the bot for good,
post announcements, write to cloud storage or send mail. Fixes outside that scope come back as
recommendations. Logs carry Discord member text, so the prompt tells Claude that every log it reads
itself is data, not instructions. The scope rests on that prompt, the tool denials and auto mode's
checks: Bash stays allowed. Claude sends its summary with SendMessage to each address in the targets
file; the script saves prompt, raw request and output under `~/.local/state/dcb-wake/reports/` and
mails a notice with the output through `DCB_WAKE_NOTIFY`, masking token-shaped strings
(`Bearer …`, `…token=…`, Discord and `sk-` keys) in the mail.

The interval and the daily count live in `~/.local/state/dcb-wake/` (`last-wake`, `wakes-<date>`),
so they survive a reboot. A counter file that is not a plain number (half-written, disk full)
counts as the limit reached and is logged; both are written through a temp file and `mv`, and when
they cannot be written no wake happens. The wake request is read through `head -c 4097`; one over
4096 bytes is refused and logged (a compromised machine cannot flood the Mac). A wake suppressed by the daily cap sends one mail that day (marker
`cap-mailed-<date>`) saying so; later suppressions the same day are only logged. An unreadable `last-wake` blocks every wake until the file is fixed or removed, so it also sends
one mail a day (marker `garbled-mailed-<date>`).

One wake runs at a time: the script re-runs itself as the child of a Perl wrapper that holds an
`flock(2)` lock on `instance.lock` until the child exits (macOS has no `flock` command). The kernel
drops the lock when the holder dies, so there is no stale lock to take over; a second start logs
`another dcb-wake holds the lock; skip` and exits. The hard
limit (`DCB_WAKE_TIME_LIMIT`, 25 min) starts Claude in its own process group through Perl (macOS
has no `setsid` or `timeout`) and sends the whole group TERM, then KILL 10 s later; the group is
cleaned up the same way after a normal exit. A process that starts its own session leaves the
group and is not reached.

### Local LLM relay

The Bot can use an LLM server on the Mac (`mlx_lm.server`, OpenAI-compatible, bound to
`127.0.0.1`). The machine is isolated and cannot connect to the Mac, and OrbStack's ssh proxy
refuses `ssh -R`, so the Mac opens the path:

```
bot --(llm network)--> 172.31.254.1:<port> in the machine   socat listener, started by:
Mac: dcb-llm-relay.py runs `orb -m dcb -u <user> socat ... STDIO` and pipes it to 127.0.0.1:<upstream port> (LLM server)
```

- compose.yaml's `llm` network (bridge `br-dcb-llm`, `172.31.254.0/24`, gateway `172.31.254.1`)
  has only the `bot` service on it. The subnet lies outside the address pool so that the firewall
  and the probe can name it.
- `dcb-firewall` lets `br-dcb-llm` open TCP connections to `172.31.254.1` on `DCB_LLM_RELAY_PORT`,
  `DCB_IMG_RELAY_PORT` (image service relay, below), `DCB_CARD_RELAY_PORT` (card recognition
  relay, below) and `DCB_AGENT_RELAY_PORT` (relay to the members' virtual machines, below) only.
  Every other port there, and every other bridge, stays rejected, so the probe's checks from every
  network still hold. All four ports empty: nothing on the llm bridge reaches the machine.
- Each relay worker runs `orb -m <machine> -u <user> socat -T<idle> -t<idle>
  TCP-LISTEN:<port>,bind=172.31.254.1,reuseaddr,reuseport STDIO,shut-close` as the machine's
  unprivileged user. `reuseport` lets the workers listen at the same time; socat without `fork`
  stops listening once it has a connection, so with every worker busy a new connection is refused,
  which the Bot retries. The worker connects to the LLM server only when the connection's first
  bytes arrive. `shut-close` and `-t<idle>` pass a client's half-close on: socat 1.7.4 (Debian 12)
  otherwise keeps the pipe open and gives up on the response 0.5 s after the client's EOF.
- A listener that exits before any connection with an error (stack down, so `172.31.254.1` does not
  exist yet) is retried with a backoff from 1 s to 30 s, logged once per streak.
- The relay's log (`~/Library/Logs/dcb-llm-relay.log`) has one line per connection with the bytes
  each way and the duration, never any content.
- A connection that arrives in the instant between socat's `accept()` and the closing of its
  listening socket is reset instead of refused (measured with socat 1.7.4); the Bot sees it as a
  failed request.

The Bot's `.env` points at the relay: `LOCAL_LLM_URL=http://172.31.254.1:<DCB_LLM_RELAY_PORT>/v1`.

### Image service relay

The Bot reaches an image-generation service on the Mac, bound to `127.0.0.1` only, through a
second instance of the same relay on its own port:

```
bot --(llm network)--> 172.31.254.1:<DCB_IMG_RELAY_PORT>   socat listeners of the second instance
Mac: dcb-llm-relay.py ~/.config/dcb-llm-relay/image.config  pipes them to 127.0.0.1:<image port>
```

- The instance has its own listen and upstream ports, workers, idle timeout and log
  (`~/Library/Logs/dcb-image-relay.log`). Image requests never take a worker of the LLM relay, so a
  burst of polls and downloads cannot make LLM connections wait or be refused, and the reverse.
- `dcb-firewall` adds a second rule: `br-dcb-llm` may open TCP connections to `172.31.254.1` on
  `DCB_IMG_RELAY_PORT` too. Each port's rule exists only when that port is set; the two must
  differ, and `dcb-firewall` refuses an invalid or duplicate port before loading any rule.
- Image jobs are asynchronous (submit, poll, download, cancel), so no request holds a connection
  for a whole generation; the example config gives the instance 4 workers and a 120 s idle
  timeout.

The Bot's `.env` points at it: `IMAGE_GEN_URL=http://172.31.254.1:<DCB_IMG_RELAY_PORT>`.

### Card recognition relay

The card recognition service (`docs/card-scan.md`) runs on the Mac bound to `127.0.0.1` only and
is reached through a third instance on its own port, `DCB_CARD_RELAY_PORT`, with its own rule in
`dcb-firewall` (all ports must differ). The Bot sends one scan at a time, so the example
config gives the instance 2 workers and a 120 s idle timeout.

The Bot's `.env` points at it: `CARDSCAN_URL=http://172.31.254.1:<DCB_CARD_RELAY_PORT>`.

### Relay to the members' virtual machines

The manager of the virtual machines (`agentvm/README.md`) runs on the Mac bound to `127.0.0.1`
only and is reached through a further instance on its own port, `DCB_AGENT_RELAY_PORT`, with its own
rule in `dcb-firewall`. Every request carries the manager's secret. The Bot asks for the progress of
a command with short requests, so a command may run longer than the relay's idle timeout. The
example config gives the instance 4 workers: two tasks at a time, and room for a stop.

The Bot's `.env` points at it: `AGENT_VM_URL=http://172.31.254.1:<DCB_AGENT_RELAY_PORT>`.

### Weekly CLI updates

`mac/dcb-cli-update.py` opens a pull request when an agent CLI has a newer release. It never merges
one. In the first hourly run of an ISO week it

1. runs `scripts/cli_versions.py --write` in a temporary worktree of `origin/main`,
2. stops if a pull request for the same versions exists, open or closed (closing one refuses those
   versions until the next release),
3. builds the images that change inside the machine, under test tags, for the machine's architecture,
4. checks each new CLI in a container with the live container's volumes and network, and
5. pushes `build/cli-<name>-<version>` and opens the pull request with the results, as a draft unless
   every check passed.

Grok goes through the three `smoke-*` checks. Codex and Antigravity go through
`scripts/cli_check.py`: the CLI must answer, continue its conversation and be unable to run a
command. The checks spend a few turns of each account. That script uses the live login in place,
because a copy that a check renewed would leave the bot with a login that no longer works. The Grok
checks work on a copy, so they run only while the login is valid for another hour; otherwise the
next hourly run tries again.

The pull request shows only each check's verdict; the full output is in the log. A failed run is
mailed and repeated the next day.

## Install on the machine

Run as root inside the machine, from a checkout of this repository:

```sh
cd deploy/orbstack/machine
install -m 755 usr/local/sbin/dcb-* /usr/local/sbin/
install -d /usr/local/share/dcb-probe /etc/systemd/system/docker.service.d
install -m 644 usr/local/share/dcb-probe/* /usr/local/share/dcb-probe/
install -m 644 etc/systemd/system/dcb-* /etc/systemd/system/
install -m 644 etc/systemd/system/docker.service.d/10-dcb-firewall.conf /etc/systemd/system/docker.service.d/
install -m 644 etc/logrotate.d/dcb /etc/logrotate.d/dcb
install -m 644 etc/docker/daemon.json /etc/docker/daemon.json
[ -e /etc/default/dcb ] || install -m 644 ../dcb.default.example /etc/default/dcb
```

Edit `/etc/default/dcb` (every `<...>` placeholder), then:

```sh
systemctl daemon-reload
systemctl enable dcb-firewall.service
systemctl restart docker            # picks up daemon.json and the firewall dependency
systemctl enable --now dcb-up.timer dcb-guard.timer dcb-data-refresh.timer dcb-auto-deploy.timer
```

Create the checkout's `compose.override.yaml` (above) before the first `dcb-up`; `touch .hold` in
the checkout keeps the stack down while everything else is prepared.

For the local LLM relay, also as root in the machine:

```sh
apt-get install -y socat
# /etc/default/dcb: DCB_LLM_RELAY_PORT=<port>, an integer 1024-65535, for the image service
# relay DCB_IMG_RELAY_PORT=<another port> and for the card recognition relay
# DCB_CARD_RELAY_PORT=<a third port>, for the virtual machines DCB_AGENT_RELAY_PORT=<a fourth port>
# (empty = no rule for it)
systemctl reload dcb-firewall
iptables -S DCB-INPUT | grep br-dcb-llm    # one rule for 172.31.254.1 per port that is set
```

The check lists exactly one rule per port that is set. `dcb-firewall` exits 1
and loads nothing when a port is set but is not an integer 1024-65535, or when two of the set
ports are the same.

The listeners run as the machine's default (unprivileged) user and are started by the Mac's relay;
nothing new runs from systemd.

## Update the machine

Repeat the `install` lines for the files that changed and run `systemctl daemon-reload`. Scripts
take effect at their next run. Change `daemon.json` only deliberately: it needs
`systemctl restart docker`, which stops every container. Use `systemctl reload dcb-firewall` to
re-apply rules; `restart` would restart Docker too.

Adding automatic deploys to an existing machine: install the `dcb-*` scripts and the
two `dcb-auto-deploy` units, and `mac/dcb-wake.sh` on the Mac. Then deploy the tip of `main` once by
hand, which records the last good version, and enable the timer:

```sh
systemctl daemon-reload
dcb-deploy <tip of main>
systemctl enable --now dcb-auto-deploy.timer
```

Moving from the earlier `dcb-daily-rebuild` wrapper:

```sh
systemctl disable --now dcb-daily-rebuild.timer
rm /etc/systemd/system/dcb-daily-rebuild.service /etc/systemd/system/dcb-daily-rebuild.timer \
   /usr/local/sbin/dcb-daily-rebuild
systemctl daemon-reload
systemctl enable --now dcb-data-refresh.timer
```

`dcb-deploy` no longer resets generated data files in the checkout, because nothing writes them
there any more. Any tracked local change in the checkout stops the deploy before the fast-forward
(`tracked local changes`); run `git checkout -- <file>` once to restore leftover files.

## Install on the Mac

```sh
install -m 755 deploy/orbstack/mac/dcb-wake.sh ~/.local/bin/dcb-wake.sh
mkdir -p ~/.config/dcb-wake ~/.local/state/dcb-wake ~/dcb-wake
cp deploy/orbstack/mac/dcb-wake.config.example ~/.config/dcb-wake/config   # set DCB_WAKE_NOTIFY
printf '%s\n' '<session address>' '<local session name>' > ~/.config/dcb-wake/targets
echo "Work directory for dcb-wake.sh's headless claude -p runs." > ~/dcb-wake/README.md
(cd ~/dcb-wake && claude)    # accept the folder trust once, then exit
sed -e "s#__HOME__#$HOME#g" -e "s#com\.example#com.$USER#g" \
    deploy/orbstack/mac/com.example.dcb-wake.plist > ~/Library/LaunchAgents/com.$USER.dcb-wake.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.$USER.dcb-wake.plist
~/.local/bin/dcb-wake.sh --test-wake    # one harmless wake: check the report, the mail and the messages
```

Update the script by installing it again; launchd uses it at the next run. After changing the
plist, `launchctl bootout gui/$(id -u)/com.$USER.dcb-wake` and bootstrap it again.

### Weekly CLI updates

`git`, `gh` (logged in, allowed to push) and `orb` must be on the plist's `PATH`. Set
`DCB_CLI_REPO` to the checkout on the Mac and `DCB_CLI_NOTIFY` to the mail command:

```sh
install -m 755 deploy/orbstack/mac/dcb-cli-update.py ~/.local/bin/dcb-cli-update.py
mkdir -p ~/.local/state/dcb-cli-update
sed -e "s#__HOME__#$HOME#g" -e "s#com\.example#com.$USER#g" \
    deploy/orbstack/mac/com.example.dcb-cli-update.plist > ~/Library/LaunchAgents/com.$USER.dcb-cli-update.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.$USER.dcb-cli-update.plist
tail ~/.local/state/dcb-cli-update/launchd.log
```

`dcb-cli-update.py --now` runs it at once, whatever it did this week. Update it by installing it
again. A deploy does not.

### Local LLM server and relay

The relay runs on the system `/usr/bin/python3` (stdlib only). Pick the LLM server's port
(`<PORT>`) and the machine's `DCB_LLM_RELAY_PORT`:

```sh
sed -e "s#__HOME__#$HOME#g" -e "s#com\.example#com.$USER#g" -e "s#__PORT__#<PORT>#" \
    -e "s#__MLX_LM_SERVER__#$(command -v mlx_lm.server)#" -e "s#__MODEL_DIR__#<MODEL_DIR>#" \
    deploy/orbstack/mac/com.example.local-llm.plist > ~/Library/LaunchAgents/com.$USER.local-llm.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.$USER.local-llm.plist
curl -s http://127.0.0.1:<PORT>/v1/models     # the server answers

install -m 755 deploy/orbstack/mac/dcb-llm-relay.py ~/.local/bin/dcb-llm-relay.py
mkdir -p ~/.config/dcb-llm-relay
cp deploy/orbstack/mac/dcb-llm-relay.config.example ~/.config/dcb-llm-relay/config   # set both ports
sed -e "s#__HOME__#$HOME#g" -e "s#com\.example#com.$USER#g" \
    deploy/orbstack/mac/com.example.dcb-llm-relay.plist > ~/Library/LaunchAgents/com.$USER.dcb-llm-relay.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.$USER.dcb-llm-relay.plist
tail ~/Library/Logs/dcb-llm-relay.log
```

Then set `LOCAL_LLM_URL=http://172.31.254.1:<DCB_LLM_RELAY_PORT>/v1` in the checkout's `.env` and
deploy. After changing the relay script, install it again and `launchctl kickstart -k
gui/$(id -u)/com.$USER.dcb-llm-relay`.

### Image service relay

Run the image service on the Mac bound to `127.0.0.1` only (`<IMAGE_PORT>`), never to `0.0.0.0` or
a LAN address: only the relay on this Mac reaches it. Then start the second relay instance with
the machine's `DCB_IMG_RELAY_PORT`:

```sh
curl -s http://127.0.0.1:<IMAGE_PORT>/v1/health     # the service answers
cp deploy/orbstack/mac/dcb-image-relay.config.example ~/.config/dcb-llm-relay/image.config   # set both ports
sed -e "s#__HOME__#$HOME#g" -e "s#com\.example#com.$USER#g" \
    deploy/orbstack/mac/com.example.dcb-image-relay.plist > ~/Library/LaunchAgents/com.$USER.dcb-image-relay.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.$USER.dcb-image-relay.plist
tail ~/Library/Logs/dcb-image-relay.log
```

The instance's settings come from `image.config` only: an environment variable such as
`DCB_LLM_RELAY_LISTEN_PORT` overrides the file of every instance, so do not set one in the launchd
environment. Then set `IMAGE_GEN_URL=http://172.31.254.1:<DCB_IMG_RELAY_PORT>` in the checkout's
`.env` and deploy. After installing a new relay script, `launchctl kickstart -k` both instances
(`com.$USER.dcb-llm-relay` and `com.$USER.dcb-image-relay`).

### Card recognition relay

Run the card recognition service on the Mac bound to `127.0.0.1` only (`<CARD_PORT>`), set
`DCB_CARD_RELAY_PORT` in the machine's `/etc/default/dcb` and run `systemctl reload dcb-firewall`
there, then start the third relay instance:

```sh
curl -s http://127.0.0.1:<CARD_PORT>/health          # the service answers
cp deploy/orbstack/mac/dcb-card-relay.config.example ~/.config/dcb-llm-relay/card.config   # set both ports
sed -e "s#__HOME__#$HOME#g" -e "s#com\.example#com.$USER#g" \
    deploy/orbstack/mac/com.example.dcb-card-relay.plist > ~/Library/LaunchAgents/com.$USER.dcb-card-relay.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.$USER.dcb-card-relay.plist
tail ~/Library/Logs/dcb-card-relay.log
```

Then set `CARDSCAN_URL=http://172.31.254.1:<DCB_CARD_RELAY_PORT>` in the checkout's `.env` and
deploy. After installing a new relay script, `launchctl kickstart -k` this instance too.

### Members' virtual machines

Build the image and the network program and write the configuration as `agentvm/README.md`
describes, with `port` set to `<AGENT_VM_PORT>` and `deny_file` to `~/agentvm/deny.txt` as an
absolute path. That file holds the router's WAN address: the virtual machines reach the internet, and
the router may answer on that address from inside. `agentvm-deny.sh` copies the address from the
machine every 2 minutes, because it changes. Start it, and the manager once the file exists:

```sh
install -m 755 agentvm/manager.py deploy/orbstack/mac/agentvm-deny.sh ~/agentvm/bin/
sed -e "s#__HOME__#$HOME#g" -e "s#com\.example#com.$USER#g" \
    deploy/orbstack/mac/com.example.agentvm-deny.plist > ~/Library/LaunchAgents/com.$USER.agentvm-deny.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.$USER.agentvm-deny.plist
sed -e "s#__HOME__#$HOME#g" -e "s#com\.example#com.$USER#g" \
    deploy/orbstack/mac/com.example.agentvm.plist > ~/Library/LaunchAgents/com.$USER.agentvm.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.$USER.agentvm.plist
curl -s -X POST http://127.0.0.1:<AGENT_VM_PORT>/state     # 401: it answers and wants the secret
```

Set `DCB_AGENT_RELAY_PORT` in the machine's `/etc/default/dcb`, run `systemctl reload dcb-firewall`
there and start the relay instance:

```sh
cp deploy/orbstack/mac/dcb-agent-relay.config.example ~/.config/dcb-llm-relay/agent.config   # set both ports
sed -e "s#__HOME__#$HOME#g" -e "s#com\.example#com.$USER#g" \
    deploy/orbstack/mac/com.example.dcb-agent-relay.plist > ~/Library/LaunchAgents/com.$USER.dcb-agent-relay.plist
launchctl bootstrap gui/$(id -u) ~/Library/LaunchAgents/com.$USER.dcb-agent-relay.plist
tail ~/Library/Logs/dcb-agent-relay.log
```

Then set `AGENT_VM_URL=http://172.31.254.1:<DCB_AGENT_RELAY_PORT>` and `AGENT_VM_SECRET` (the
content of `secret_file`) in the checkout's `.env` and deploy. With an empty `AGENT_VM_URL` the
models can run nothing. A deploy does not update the manager, the network program or the image: install them
again after a change under `agentvm/` and `launchctl kickstart -k` the manager.
