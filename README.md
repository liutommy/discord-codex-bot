# Discord Codex Bot

Private Discord slash commands backed by Codex CLI authenticated with a ChatGPT subscription. The
runtime is one always-restarting Docker container (`BOT_CONTAINER_NAME`, default `tommy_test`).

## Architecture

```text
Discord guild allowlist
        |
        v
/codex slash command ─┐
                      ├─> discord.py -> validate -> serial queue -> codex exec (Sol, effort allowlist)
@mention + images ────┤                                       |
YouTube/Twitch poll ──┘ -> SQLite -> quota gate -> isolated classifier -> Discord notification
                                                              v
                                            Docker volume: CODEX_HOME
                                            (ChatGPT login + local memories)
```

There is no inbound HTTP port. The bot opens outbound connections to the Discord Gateway and
OpenAI. `ALLOWED_GUILD_IDS` is enforced when commands are registered and again for every
interaction. `ALLOWED_CHANNEL_IDS` is optional and intended for the initial test channel; it is one
global list across all allowed guilds, so leave it empty once every channel in both servers may use
the Bot.

The two allowed guilds share one Codex identity and one local memory store because this deployment
represents one agent. Use separate containers and separate `CODEX_HOME` volumes if guild memories
must be isolated from each other.

## Local development

This repo owns its Python environment. Do not use another repo's uv environment.

```bash
cd discord-codex-bot
UV_CACHE_DIR=.uv-cache uv sync
UV_CACHE_DIR=.uv-cache uv run pytest
UV_CACHE_DIR=.uv-cache uv run ruff check .
```

### Visual check (on demand)

`integration/visual` draws the messages the Bot's own send paths produce (answers, the split into
messages, the 🔁/👍 buttons, the thinking placeholder) with `@skyra/discord-components-core` in
headless Chromium and diffs them pixel for pixel against `integration/visual/baselines/`. It shows
that the Bot's output did not change, not how Discord's own client draws it. It runs only when
asked: add the `visual-check` label to a pull request, or run the Visual check workflow by hand.
Locally, `.claude/skills/verify-discord-bot/scripts/verify setup`, then `verify visual`. The
baselines are the spec: regenerate them only for an intended change in the Bot's output, with
the `visual-update` label, which commits new baselines rendered on the CI runner to the pull
request for review (see `.claude/skills/verify-discord-bot/SKILL.md`).

### Live check against a Discord test server

`integration/test_discord_live.py` starts the Bot with a separate test bot's token (repository
secrets `DISCORD_TEST_BOT_TOKEN`, `DISCORD_TEST_GUILD_ID`, `DISCORD_TEST_CHANNEL_ID`) and runs
its Discord-facing features in the test channel: a preflight that names any permission of step
1.6 the test bot lacks, the slash command registration, the @mention pipeline (with the model
answer stubbed), link cleaning, reminder and wish notice delivery, and the history and emoji
reads. Discord delivers no bot's message as member input and lets no bot run another bot's
commands or press its buttons, so slash commands, buttons, modals and reactions are covered only
by the offline tests. The Discord integration workflow runs it on pull requests that change the
Bot's code once they are ready for review; without the secrets it skips. Give the test bot the
same permissions as the production Bot, and every message it posts is deleted when the run ends.

## 1. Create the Discord application

1. Open the Discord Developer Portal and select **New Application**.
2. Open **Bot**, select **Reset Token**, and copy the token once.
3. Under **Privileged Gateway Intents** enable only **Message Content Intent**. Leave Presence and
   Server Members off. The Bot reads more than the messages that `@mention` it, before any
   mention check: link cleaning (unless a server turns it off) looks at every message in the
   allowed channels, emoji sampling (when on) at every message in every channel of an allowed
   guild the Bot can see, and server memory is distilled from the conversations there.
   Tell the members.
4. Open **OAuth2 > URL Generator**.
5. Select scopes `bot` and `applications.commands`.
6. Under **Bot Permissions** tick what the Bot uses in its channels and the threads under them:
   - **View Channels**
   - **Send Messages**: answers, reminders, tracking and wish notices.
   - **Send Messages in Threads**: answers inside threads.
   - **Read Message History**: replying to the question, recent and older channel messages,
     earlier turns, the summary command, reactions and emoji backfill.
   - **Attach Files**: images in answers and from the image command.
   - **Embed Links**: previews of the fixed X and Facebook links.

   Two more are optional; without them the feature runs in a lesser form:
   - **Manage Messages**: link cleaning replaces the member's message instead of appending the
     clean links below it. It is the only permission that lets the Bot delete a member's message.
   - **Manage Threads**: emoji backfill reads archived private threads it did not join.

   As an invite's `permissions=` value the six are `274878024704`, all eight `292057902080`.
   Open the generated URL and invite the bot to the test server.
7. In Discord, enable Developer Mode under **User Settings > Advanced**. Copy the application ID,
   test server ID, and test channel ID.

Never paste the Discord token into chat, source files, or GitHub.

## 2. Configure the test server

```bash
cd discord-codex-bot
cp .env.example .env
chmod 600 .env
```

Edit `.env` locally:

```dotenv
DISCORD_TOKEN=<bot token>
DISCORD_APPLICATION_ID=<application id>
ALLOWED_GUILD_IDS=<test guild id>
ALLOWED_CHANNEL_IDS=975467992370520074
```

The `.env` file is ignored by Git and excluded from the Docker build context.

## 3. Build the always-restarting container

```bash
docker compose up -d --build
docker inspect -f '{{.Name}} restart={{.HostConfig.RestartPolicy.Name}}' tommy_test
docker compose ps
```

Without Discord configuration, the container stays alive and logs which variables are missing.
After `.env` changes, recreate it so Compose loads the new environment:

```bash
docker compose up -d --force-recreate
```

## 4. Log Codex in with the ChatGPT subscription

Run device authentication inside the container:

```bash
docker compose exec bot codex login --device-auth
```

Open the displayed URL, enter the one-time code, and sign in with the ChatGPT account whose
subscription quota should be used. The login is stored only in the named volume
`<BOT_CONTAINER_NAME>_codex_home`.

Verify the authentication mode:

```bash
docker compose exec bot codex login status
```

The required result is:

```text
Logged in using ChatGPT
```

Do not use `codex login --with-api-key`; that selects API-key authentication instead of the
subscription login requested for this project.

Recreate the Bot after login if it was still in pending-configuration mode:

```bash
docker compose up -d --force-recreate
docker compose logs --tail=100 bot
```

## 5. Test in Discord

Guild-scoped slash commands normally appear quickly. Run:

```text
/codex-status
/codex prompt:請用一句話說明你目前能做什麼
@<your bot> 這張圖裡有什麼？   (with images attached to the message)
```

Every slash command is named from `COMMAND_PREFIX` (default `codex`): `/<prefix>`,
`/<prefix>-status`, `-reset`, `-remember`, `-forget`, `-memory`, `-style`, `-track`, `-wish`, `-wishes`, `-image` (only with `IMAGE_GEN_URL` set).
This README uses the default; set `COMMAND_PREFIX=my-bot` in `.env` and recreate to rename them all at once.

### Wishlist

Members start a wish conversation with `/codex-wish`, in any allowed channel; replying to the
answer, or mentioning the Bot in that channel afterwards, continues the same conversation. Wish
tags take effect only in such a conversation. The Bot interviews the member about the underlying
need, assesses engineering feasibility (platform limits, APIs, data, cost and maintenance), and
discusses alternatives when needed. After the member confirms a summary in a later message, the
Bot records both the original request and the agreed request. In a wish conversation, members
can ask it to withdraw their own open wishes; `/codex-wishes` lists the guild's open wishes,
with an option to list only their own.

Developers use `python -m discord_codex_bot.admin wish list` and
`python -m discord_codex_bot.admin wish show --id 7` to inspect requests, then
`python -m discord_codex_bot.admin wish status --id 7 --status in_progress --note "Implementation started"`
to update progress. Status changes queue a notification mentioning the member in the original
channel, replying to their message when available. Delivery retries up to five times. Wishes
and notices live in `CODEX_HOME/wishes.sqlite3` and are included in nightly backups. See
[the admin CLI guide](docs/admin-cli.md) for status choices.

### Social tracking: YouTube, Twitch, X, Ruten stores and web pages

Sources are read from official or structured interfaces where one exists: YouTube's Data API v3,
Twitch Helix with an app access token, X accounts through the xsearch sidecar (see "X lookup"),
Ruten (露天) stores through the JSON API their own web app uses, and any other public page as a
web source. Instagram and TikTok are not tracked. A source is fetched once even when several
members watch it; the model runs only when a new item has no saved decision for that watch, at
most 30 items per call (the newest), and items not judged within 48 hours (two intervals, for a
watch judged less often than daily) leave the queue.

For YouTube, create a Google Cloud project, enable **YouTube Data API v3**, create an API key, and
restrict that key to the YouTube Data API. For Twitch, register an application in the Twitch
Developer Console as a **confidential** client. This implementation uses the server-side
`client_credentials` grant, so it never redirects a Discord user; if the console requires an
HTTPS OAuth redirect URL, enter one to satisfy registration, but it is not called by this Bot.

Put the credentials only in the ignored `.env` file and enable the worker:

```dotenv
TRACKING_ENABLED=true
TRACKING_INTERVAL_MINUTES=15
TRACKING_MIN_REMAINING_PERCENT=0
TRACKING_REASONING_EFFORT=high
YOUTUBE_API_KEY=<restricted YouTube API key>
TWITCH_CLIENT_ID=<Twitch client id>
TWITCH_CLIENT_SECRET=<Twitch client secret>
```

Recreate the Bot, then add the two test watches in Discord:

```text
/codex-track source:https://www.youtube.com/@HoushouMarine
/codex-track source:https://www.twitch.tv/chibidoki
/codex-track
```

Besides YouTube and Twitch channels, any public page can be a source. A page has no item
boundaries and no ids of its own, which is what made web tracking look expensive: noticing a
change would have meant asking a model every poll. Since the Bot started keeping anchors when it
reads a page, the links on it *are* the stable ids a feed would have provided — a URL that was
not there last time is new content, and an unchanged page produces no items at all, so the model
is not called. Only same-host links count — that is what the source *is*, not a guess about which
links matter. Nothing tries to work out which of them is an article: three attempts at that (by
URL shape, then by label length) each worked on the site they were written against and failed on
the next, so the division of labour is now the same one the rest of the Bot uses — code remembers
exactly which URLs have been seen, the model reads them and decides which is worth telling someone
about. A site's navigation is stable, so it arrives in the first fetch, which is the baseline and
is never classified. This also works on sites that refuse plain HTTP (Konami's Yu-Gi-Oh site answers
403 and is read through Chromium) because it goes through the same reader as `<fetch>`.

A Ruten store is not a web source. Its store page is a script shell, and read as a page it gave
links labelled only 「預購」 — the classifier had no product name to judge, and a busy store adds
about twenty listings an hour. `https://www.ruten.com.tw/store/<account>/` is resolved once to the
seller's numeric id (`rapi.ruten.com.tw/api/users/v1/index.php/<account>/storeinfo`); each pass then
reads the newest 30 listing ids — up to 4 pages of them when the store added more than a page
since the last pass — (`rtapi.ruten.com.tw/api/search/v3/index.php/core/seller/<id>/prod`)
and their names, prices and pre-order months (`rapi.ruten.com.tw/api/items/v2/list`). Track the
whole store and let the interest carry every spelling a name might use (rurudo / るるど / 露露多):
the model matches those, while the store's own search (`…/store/<account>/find?q=rurudo`, a
separate source) matches only the word typed — るるど finds 3 of the 7 rurudo listings. The search
form stays available for a store too busy to judge whole. Only names are judged, not images. The API is undocumented: an answer of an unknown shape, or a
store without a keyword that suddenly lists nothing, raises instead of looking like "nothing new",
and `ALERT_AFTER_FAILURES` such passes in a row DM the operator (`露天追蹤`).

A watch is live the moment it is made. It only ever considers content published after that — the
first sight of a source is its baseline and is never classified — and it posts only the items that
match, mentioning the watch's owner. The model decides both halves: whether the item is worth an
interruption *and* how to say it. It is given the source's identity and the member's own policy,
and returns the sentence to send; the Bot only does what the model cannot — escaping mentions out
of untrusted text, bounding the length, adding the link and the @. A decision carrying no wording
(one made before this existed) falls back to a plain generated line. Items judged not worth a notification are recorded and stay
silent. `/codex-track log:<id>` shows that judgement history to the member who owns the watch and
to nobody else: it is the log behind the notifications, not something to push into a channel.
`/codex-track cancel:<id>` removes a watch. The default policy alerts on major announcements, new models/outfits/3D, music
releases, concerts/events, anniversaries/milestones, hiatus/return/graduation, major collaborations,
and rare charity/subathon/marathon streams. Routine streams, clips, repeated merchandise, and
uncertain titles are ignored.

Fetching and judging run on two different clocks. Every source is fetched on
`TRACKING_INTERVAL_MINUTES` (15) because HTTP costs nothing, but a single watch only spends a
classification every `TRACKING_CLASSIFY_INTERVAL_MINUTES` (60) — the part that costs subscription
quota. Each watch stores its own interval, an attempt stamps its clock (failures included, so a
broken source cannot burn quota every pass), and a member can change theirs by asking.

A watch can be judged at fixed times of day instead (Taiwan time, up to six, e.g. 12:01 and
20:01): `/codex-track times:12:01,20:01` when adding it, or by asking. It is then judged once per time,
on the first pass at or after it — the tracking loop wakes for the next fixed time instead of
waiting out `TRACKING_INTERVAL_MINUTES`, and a Bot that slept through one judges at wake-up. A
time with nothing new to judge is used up all the same, so an item arriving afterwards waits for
the next time. A wake for a fixed time reads only the sources of the watches due then; every
`TRACKING_INTERVAL_MINUTES` a full pass reads all of them (X sources on
`X_TRACKING_INTERVAL_MINUTES`), so a time judges whatever has arrived since the last one — batch
after batch of `MAX_CLASSIFY_BATCH` (30) until nothing is left, up to `MAX_SLOT_BATCHES` (10)
with a warning past it, so a busy shop is not cut to 30 a time and the rest left to expire. A
failed judgement does not use the time up: the watch retries after its `interval_minutes`
until it succeeds or the next time comes (at most an hour apart, whatever the interval). A new or
rescheduled watch starts from the next time;
`<track_every>` switches a watch back to an interval.

Watches can also be managed by asking in words, the way reminders can: the model appends
`<track source="…" interest="…" who="…" every="60" at="12:01,20:01"/>`,
`<track_every id="N" minutes="120"/>`, `<track_at id="N" times="12:01,20:01"/>` or
`<cancel_track id="N"/>`
after its answer and the Bot performs it, reporting what it did. Attributes are read by name, not
by position. There is no mode to switch and no way to ask for the judgement log in words — that
is a slash command the member runs for themselves. A watch pings its owner; other
people are added only when the member names them in the request, exactly like `<remind who=…>`.
The member's own watches are listed in the prompt, so an id is never guessed — the store also
refuses to change a watch that belongs to someone else — cancelling included.

A tag the Bot does not implement is stripped before the answer is sent and the member is told the
operation did not happen. The model generalises from the tags it has: when cancelling was
slash-only it invented `<cancel_track/>`, told a member the watch was cancelled, and the watch
kept notifying. The vocabulary now matches the operations one-for-one, and anything left over is
reported rather than posted as if it had worked.

Classification always uses the operator-controlled Codex model at `TRACKING_REASONING_EFFORT`
(default `high`). It runs with
Codex memories, history persistence, web search, apps, browser/computer use, image generation, and
multi-agent features disabled. Before each classifier call the Bot reads
`account/rateLimits/read`; if either the five-hour or weekly window has less than
`TRACKING_MIN_REMAINING_PERCENT` remaining, it keeps the item pending for a later poll. That
gate defaults to `0`, meaning the probe is skipped entirely: a spent subscription now runs the
classification on `CODEX_FALLBACK_MODEL` instead of failing, so there is nothing to hold quota
back for. agy is acceptable here because its own settings deny commands, writes, URL reads and
MCP, and each classification is a fresh conversation — the properties `isolated` buys on the
Codex side. Memory consolidation follows the same rule through
`CONSOLIDATE_MIN_REMAINING_PERCENT`. Provider credentials are excluded from the Codex child
environment.
Tracking state and its durable notification outbox live in `CODEX_HOME/tracking.sqlite3` and are
included in the daily backup through SQLite's online backup API.
The daily backup also holds memories, router and Grok transcripts, the conversation records, the thread map, reminders, an
uploaded persona or style (`instructions/`), the harvest ledger, and the emoji and link-cleaning
databases (`backup.py`).

Social titles and descriptions remain untrusted even though they are JSON-encoded in the prompt:
the output schema prevents structural escape, but it cannot guarantee that a model will never make
a schema-valid false positive. Check `/codex-track log:<id>` after the first few notifications to
see what it judged and why.
Notification delivery is intentionally at-least-once; a process crash after Discord accepts a
message but before SQLite records delivery can produce one duplicate after restart.

Five backends share that pipeline. Codex CLI is the default; Google's Antigravity CLI (`agy`) is
the second; OpenRouter and OrcaRouter (free models only, one shared OpenAI-compatible router core
— they differ in host, key, free-model rule and thread prefix) the third and fourth, a local OpenAI-compatible server (described below) the fifth. OrcaRouter's
free tier is its `-free` ids (plus `orcarouter/free`); the account must have a GitHub login linked
or the API answers `429 free_rate_limited`. Each member picks `provider` → `model`
(autocomplete, typing filters; the OpenRouter list is the live free-model catalog, image-capable
first) → default `effort` with `/<prefix>-model` (Codex Sol; Gemini 4 Neon; Gemini
Helium; Gemini 4 Hydrogen; Claude Sonnet 5.5; Claude Opus 5.5; whatever OpenRouter lists as free that
hour — the agy list follows `agy models`; settings saved as `agy:gemini-3.8-flash` are read as
Helium and `agy:gemini-4-argon` as Neon, since agy no longer offers those two). Routing
(`config/routing.json`) uses nothing weaker than Codex Sol at low, Helium at medium or Grok at low.
Gemini 4 Neon answers the hardest band of every routed type but quick (Codex) and live-x
(Grok); it spends the same Gemini pool as Helium, so when it fails `neon_failed` sends the
question to a model on another pool.
With `JEV_PICK` (`shadow` by default) the same Jev call also picks the answering model from
`routing.json`'s `candidates` (each a routing entry, a strength rank and the option text Jev
reads; every table cell must be one). `shadow` only logs the pick next to the table's cell;
`on` routes by it, never to a candidate weaker than the conversation's current one and only on
the backend a type needs.
A wish conversation (the `/codex-wish` turn and every later turn of that conversation) is not
judged: it goes to `routing.json`'s `wish` target (default `codex|high`, also when the key is
absent), checked like a table cell. It takes the same stand-ins as a cell, under the type name
`wish` (`neon_failed` / `claude_failed` need a `wish` entry for a Neon or Claude target), the
Codex effort drop near quota and then `MODEL_CHAIN`. A conversation already on a stronger
target keeps it, and so does one whose target or the wish target has no candidate strength
to compare (`"why": "wish-unranked"`). A member's own `/codex-model` choice answers their
wish conversations too. The wish target applies with `JEV_ENABLED=false`, when the Bot reads
`routing.json` only for this; a file that does not load is logged and the target is then
`codex|high`. The `Route` log line carries `"status": "wish"` for these turns.
OpenRouter is stateless, so the Bot keeps those conversations itself (`OPENROUTER_DIR`,
replayed within `OPENROUTER_HISTORY_CHARS`), sends the persona as the system message, inlines
images for models the catalog marks image-capable and `reasoning.effort` for models that take it;
picking one reminds the member that free models are unstable and may vanish. A local
OpenAI-compatible server (llama.cpp `llama-server`, `mlx_lm.server`) on the Docker host runs on
the same router core as the provider 地端模型 when `LOCAL_LLM_URL` is set to an address the
container can reach (e.g. `http://<gateway>:<port>/v1`; `LOCAL_LLM_API_KEY` optional): every model its `/models`
lists is offered, transcripts use the same `OPENROUTER_DIR` and budget, and a leading
`<think>…</think>` block is dropped from the answer and from the streamed display. A router whose
setting is empty (`OPENROUTER_API_KEY`, `ORCAROUTER_API_KEY`, `LOCAL_LLM_URL`) is off: `/<prefix>-model`
neither lists nor accepts it, the help leaves it out, and a member who had picked one of its models
gets the default (or automatic choice) until it is on again; their stored choice is kept. The shared `effort`
option is mapped onto what each family can run
— agy bakes the effort into the model slug (Claude: low/medium/high; Gemini: low/medium/high/xhigh). `agy` runs headless
(`--input-format stream-json`, `--conversation` to resume, `--json-schema` for structured output,
`--add-dir` + `view_file` for images), inside a registered project so `AGENTS.md` (the persona)
applies, with `config/agy-settings.json` denying commands, writes, URL access and MCP. Its Google
sign-in lives in the `<name>_agy_home` volume: run `agy` inside the container once (SSH-style URL
+ code loop). Threads never cross backends; switching models starts a new thread and harvests the
old one. Google's content policy may reject prompts on the Gemini models that the Claude models
accept. Announcements are posted only on purpose, after the owner approves the text: `python -m
discord_codex_bot.announce send` posts one now, `queue` holds one for a time or the Bot's next start (deploy or restart)
(`CODEX_HOME/announce-queue`, each item posted at most once). Starting the Bot never creates an
announcement: a start only lets due items already in the queue (an `--after-deploy` one) go out.

The operator can do anything a member or an admin can, without restarting the Bot, with
`docker exec <container> python -m discord_codex_bot.admin <command> [<action>] [options]`
(reminders, memory, model, style, reset, stop, export, status, tracking, link cleaning, embed
fix, persona, summary, ask, help, bot status, alerts; `--help` on each one lists its options,
limits and examples). The CLI only drops a request into `CODEX_HOME/admin/inbox` (owner-only,
0700); the running Bot runs it at most once (never again after a restart), through the same
checks and code as the slash commands. Nothing the CLI asks for is posted in a channel at the
time, but a reminder or watch it sets still fires later in the channel like any other. The
operator guide, in Traditional Chinese, is
[docs/admin-cli.md](docs/admin-cli.md): finding ids, every command with examples, the checks,
result statuses and exit codes, timeouts and withdrawal, the inbox's security boundary and
troubleshooting.

When the ChatGPT subscription quota runs out or the selected model is temporarily at capacity,
Codex reports it *inside* its JSONL stream (`codex_error_info: usage_limit_exceeded` or
`server_overloaded`, often with an empty stderr), so the exit code alone cannot tell these remote
conditions apart from a crash. The Bot recognises both and answers the rest of the request on
`CODEX_FALLBACK_MODEL` (default `agy:gemini-helium|medium`, written like a member's stored
model; empty disables it and the member gets the usual failure message). The reply does not say
that a spare answered — the member gains nothing from it; `/codex-status` shows the last fallback. The
spare is given the conversation so far, and Codex gets the spare's turns when it answers again. The
member's own model choice is untouched; the next request tries Codex again. A Codex run that takes
longer than `CODEX_TIMEOUT_SECONDS` also goes to the spare. Background classification and memory
jobs use the same fallback for spent quota and capacity, while preserving their isolated/fresh-run
settings. With `MODEL_CHAIN` set, member turns follow `MODEL_CHAIN` instead
(below), and `CODEX_FALLBACK_MODEL` only backs those background jobs (an agy entry only).

Every answered message carries an `<ENTRY>` block, written by the Bot outside `<USER_MESSAGE>`,
that says how the message reached the Bot: for a slash command its full name and description
and the option the text came from with that option's description, read from the registered
command (the `@app_commands.describe` text is the only copy); for `/codex-summary`, that the
Bot wrote the request from the command's options; otherwise an @mention, a reply to one of the
Bot's messages, a reply to another message (then `<QUOTED_MESSAGE>`), or the 🔁 button. The
model reads `<USER_MESSAGE>` as what that command and option are for. Member text, like every
other block, is defanged so it cannot open or close an `ENTRY` tag.

Links are read by the Bot itself, so both backends see the same thing: every http(s) URL in a
member's message (up to `LINK_MAX_URLS`) is fetched, converted to text (`LINK_MAX_CHARS` per page)
and injected as untrusted `<LINK>` blocks; the model can also ask for a page with
`<fetch url="…"/>` during its read loop (a reply that is *only* tags; a tag quoted inside prose is
just text). Only public addresses are fetched — LAN, loopback and reserved ranges are refused at
connect time, on every redirect hop and on every request a rendered page makes — with size, time
and redirect bounds. A private address written into a URL, or into a redirect's `Location`, is
refused as well (the HTTP client connects to a literal IP without resolving it, so that case has
its own check). On a host whose DNS hands out fake IPs from a proxy range (some sandboxes answer
`198.18.0.1` for selected sites — one address for all of them, the egress proxy tells them apart
by SNI/Host), those sites are refused as reserved; `LINK_ALLOW_NETS=198.18.0.0/15` lets through
what DNS answers from that range and nothing else: an address typed into the URL never
qualifies, and loopback, LAN and link-local ranges are rejected at start-up, so the setting
cannot be used to reach the host or the compose networks. Chromium and yt-dlp open their own
sockets and follow their own redirects, so neither is trusted with a URL: both run behind an
in-process loopback proxy (`fetchproxy.py`) that resolves each connection through the same
check and dials the address it checked — a page that redirects a navigation, an image, a
`fetch()` or a WebSocket to an internal address gets a 403 from the proxy instead. An address
admitted only by `LINK_ALLOW_NETS` takes `CONNECT :443` and nothing else. When the
plain fetch is blocked (bot challenge, 403/429/503, no readable text) or the model asks with
`<fetch url="…" render="1"/>` because the member wants to know what a page *looks* like, the Bot
falls back to headless Chromium (Playwright, installed in the image): it waits out the challenge,
takes the rendered text and attaches a full-page screenshot (`LINK_RENDER_TIMEOUT_SECONDS`,
`LINK_SCREENSHOT_MAX_HEIGHT`) so the model can see the pictures. X posts (x.com and the
fxtwitter/vxtwitter/fixupx/fixvx mirrors) are read through the fxtwitter API instead — text plus
the photos or video poster frames, attached as images — with the page as fallback. A Yu-Gi-Oh!
Neuron deck share link (`neuron.konami.net/link/<code>`, or the `member_deck.action` page on
`www.db.yugioh-card.com` it redirects to) is read as the exact deck list (`neuron.py`): the Bot
reads the share link's redirect without following it, accepts only a redirect to that deck page,
fetches the one page in Japanese (`request_locale=ja`, no redirects, `LINK_MAX_BYTES`), and gives
the model the deck name and one line per card (`N× name (cid N)`) per section. The block says the
list is authoritative only when the rows add up to the totals the page prints for the main, extra
and side deck; otherwise it says the list may be incomplete. Any failure falls back to the generic
fetch. When neither
the plain fetch nor Chromium can read a page (an interactive Turnstile, e.g. Dcard, is given up
on at once), the Bot falls back to the link preview Discord attached to the message — Discord's
crawler is a Cloudflare-verified bot and gets the title, description and picture — labelled as
a preview, not the full page (`LINK_PREVIEW_WAIT_SECONDS` waits once for the embed to appear).
Pages behind logins still come back as "打不開"; on the Codex backend OpenAI's own web tool
remains available as a second path.
A page served as bare `text/html` is decoded with the charset its own `<meta>` declares (Big5
pages are read as code page 950), and the hidden `<input class="link_value">` targets Konami's
card database uses instead of anchors are kept as links like any `href`.

Registered data APIs live in `config/apis.json` (base URL, fixed headers, and a usage note the
model reads in its HELP block); the model calls one with `<api name="…" path="…"/>`. For
Yu-Gi-Oh! questions there are two: `ygocdb` (ygocdb.com, card names in every language, the
passcode and the Konami database id) and `ygoprodeck` (YGOPRODeck, English card data; at most
20 requests a second, and its card images are not linked). The `ygocdb` note also tells the
model where the other answers come from, through `<fetch>`: Traditional Chinese card names and
effect text from the 巧巧屋 card shop's lookup pages (plain HTTP, Big5; a name query needs the
name as Big5 percent-escapes, which the model computes with `<run>`), and rulings only from the
official per-card Q&A pages of the Konami database, quoted with their link, never inferred.

Videos in a link are understood through Gemini's free tier used as a tool (not a chat backend;
`GEMINI_API_KEY`, no billing attached). A YouTube link is understood from its URL alone — Gemini
watches the frames and listens — with the captions (`youtube-transcript-api`) as a fallback when
Gemini cannot; an X clip is downloaded (up to `GEMINI_VIDEO_INLINE_MAX_BYTES`) and sent inline, and a link on one
of the curated short-video hosts (TikTok, Instagram, Bilibili, Reddit, Streamable, …) is pulled by
yt-dlp — a single progressive stream under the same cap, no ffmpeg — and sent inline too.
The description is injected as an untrusted `<VIDEO>` block so whichever backend the member picked
can answer about the clip. Understanding races a timer: a video that takes longer than
`VIDEO_INTERIM_AFTER_SECONDS` shows a "still watching" reply that is edited into the final answer
when it is done, so short clips answer in one shot and long ones do not look stalled.

Both entry points share one pipeline: guild allowlist → validation → serial queue → `codex exec`.
The `@mention` form keeps the question visible as the member's own message, supports up to
`MAX_ATTACHMENTS` images per message, and the Bot answers as a reply. Replying to another
member's message while mentioning the Bot points it at that message: its text is quoted into the
request and its images are attached, so "@Bot what is this?" as a reply to a picture works.
Messages that do not mention the Bot get no answer; link cleaning and emoji sampling may still
look at them (see the privacy note in step 3).

`/codex-status` must report `ChatGPT 訂閱登入有效` and the member's model. With `.env.example`
copied as is, that is `DEFAULT_MODEL` (Grok, which needs `XSEARCH_URL`), or 「自動挑選」 when
`JEV_ENABLED` routing is on; with `DEFAULT_MODEL` empty it is Codex `gpt-6.2-sol` at
`CODEX_REASONING_EFFORT` (`medium`). A command in another server or outside the configured test channel must not execute.

The Bot serializes Codex work to one request at a time and caps the queue, prompt, response, and
runtime. `/codex` has an optional `effort` choice — Low, Medium (default), High, Extra high, Max —
that overrides the member's stored default for one request; on Codex these map to the CLI values
`low/medium/high/xhigh/max` verified against `codex debug models` for `gpt-6.2-sol` (the CLI
forwards any string verbatim, so the Bot only offers this allowlist). `@mention` requests use the
member's stored effort, else `CODEX_REASONING_EFFORT`.

Follow-up questions keep their context. A member's question goes on with their latest conversation
in the same channel within `THREAD_TTL_MINUTES`; a reply to one of the Bot's answers goes on with
the conversation of that answer, at any age and whoever asks. `/codex new:True` or `/codex-reset`
starts fresh.

The Bot keeps its own record of every conversation (`talks.py`), one JSON file each in
`CODEX_HOME/talks/`, written at every step: the question, each request of the model with its result
(cut to 4,000 characters), the answer and the names of the files. The backends' own threads are a
cache of it. Each model has at most one thread per conversation; it is resumed with
`codex exec resume <thread_id>` (`agy --conversation`, or the Bot's transcript for Grok and the
routers), and the turns it has not seen go into the prompt as `EARLIER_CONVERSATION`. A model without
a thread gets all of them. The same rule covers a `/codex-model` switch, routing, a spare that takes
over and the way back, and a thread that can no longer be resumed. The text holds at most
`GROK_HISTORY_CHARS` characters: questions and answers first, from the latest back, then the steps.
Turns that did not fit go along with the next request. When a spare takes over in the middle of an
answer, it also gets the steps of that answer (`WORK_SO_FAR`). An answer that failed, was cancelled or was cut off by a restart stays in the record,
marked as broken off, so "go on" continues it. A picture is recorded by its name only.

`CODEX_HOME/discord_threads.json` maps members and answers to conversations. A conversation that no
entry names any more is deleted after a day. An entry written before this record existed is read once
from the backends' transcripts.

Codex bakes the instruction files (`AGENTS.md`, output style) into a thread when it starts and does
not re-read them on resume, so every stored thread carries a fingerprint of those files and the
workspace it was started in. After a change of the files, or when a member turns the persona off or
on, the conversation goes on in a new thread under the new instructions. This is conversation memory,
not Codex's background "memories" feature, which consolidates asynchronously and is not tied to
Discord members.

Every question also carries the channel's last 10 messages, whoever wrote them
(`RECENT_MESSAGES`, `channel_history.py`), so the Bot can follow a conversation it was not part of.
Each is cut at 800 characters. When the member replies to one of the Bot's own messages, that
message comes along however old it is. `/codex new:True` and `/codex-wish` send none (the 🔁 button on
their answers does), and after `/codex-reset` only messages newer than the reset are sent. For anything older the model reads the
channel itself with `<history before="…" after="…" around="…" author="…" query="詞|詞" limit="50"
images="1"/>`: positions are message ids or Taipei times, a read returns at most 100 messages within
`LINK_MAX_CHARS`, and at most 3 reads run per round. Discord gives bots no message search, so
`author` and `query` are matched over at most 1000 messages per read; the result says how far it got
and how to go on. Reads never leave the channel the member asked in, because the answer is posted
where everyone in that channel sees it. These messages go to whichever model answers, like the
question itself.

Long-term memory is Bot-owned and two-tier, shaped like Claude Code auto memory, with a personal
scope per member and a shared scope per server:

```text
CODEX_HOME/memory/<guild>/guild/              shared by everyone in that server
CODEX_HOME/memory/<guild>/users/<member>/     seen only in that member's requests
    MEMORY.md            index, one line per note; the first MEMORY_INDEX_MAX_LINES / MEMORY_INDEX_MAX_BYTES
                         (200 lines / 25 KB) are injected into every prompt
    MEMORY-archive.md    index lines that fell off the injected window (still recallable)
    topics/<slug>.md     the note itself, read on demand
```

Notes get in two ways: `/codex-remember scope name text` (explicit) and automatically, when the model
ends an answer with `<memory scope="user|guild" name="…">…</memory>` because the member stated a
durable fact (the tag is stored and stripped). Reading is snippet-first, like pi-context: the
model sees only the index; it can reply with `<search scope="…" query="詞|詞"/>` (words
separated by `|`, each matched literally and case-insensitively, never as a regex) to get matching
lines with `MEMORY_SEARCH_CONTEXT_LINES` of context (up to `MEMORY_SEARCH_MAX_MATCHES` hits), or
`<recall scope="…" name="…" offset="1" lines="200"/>` to read one page of a note. Every result is
fed back into the same thread and bounded like pi's tool output (`MEMORY_READ_MAX_LINES` 2000 /
`MEMORY_READ_MAX_BYTES` 50 KB per page, with the total line count in the header so the model can
page on), for as many rounds as bring something new. `<recall name="list"/>` lists
archived notes. `/codex-memory` lists all stored notes, including archived notes. `/codex-forget` offers
a searchable name picker after selecting a scope, and deletes only the selected note. Duplicate
titles require selecting a specific entry. Tracking and reminder IDs are separate: use `/codex-track
cancel:<id>` or `/codex-remind cancel:<id>`; entering these IDs in `/codex-forget` gives guidance without
cancelling anything. Deleting a note does not erase existing conversation context; `/codex-reset`
starts a fresh conversation. Capacity is capped per
scope (`MEMORY_USER_MAX_BYTES` 50 MB, `MEMORY_GUILD_MAX_BYTES` 200 MB); a full scope evicts its
oldest notes.
Codex's own background "memories" are not used for this: they consolidate only after 6 h idle in
a long-lived process and have no notion of Discord members.

A third, operator-only tier lives outside the Bot's control: `permanent/` in the repo directory
(gitignored except its README) is baked into the image at `PERMANENT_MEMORY_DIR`. Its `MEMORY.md`
is injected into every prompt verbatim as `[永久記憶索引]` — no line/byte window, never evicted,
never consolidated — and `permanent/topics/*.md` are searchable/recallable with
`scope="permanent"`. The Bot never writes there and has no command for it; edit the files and
rebuild. The three generated name tables (`*譯名對照.md`) are the exception: `data-refresh` keeps
them current in the generated-data volume, and a copy there takes the place of the baked topic of
the same name, so links in `MEMORY.md` reach the refreshed table without a rebuild (see
[Generated data](#generated-data)).

Finished conversations feed memory too. When a member leaves a thread — its TTL passed, another
thread or model went on with the conversation, or the member used `new:True` / `-reset` — a
background pass (every
`HARVEST_INTERVAL_MINUTES`) reads its transcript from the Codex session rollout and asks Codex
(`--output-schema`) for the few things worth remembering about that member next month; each
becomes a personal note. One-off questions, looked-up facts and the persona itself are skipped.
The rule is a state, not an event: a thread that is not the member's latest one, or whose TTL
passed, is a harvest candidate, and a switch wakes the pass immediately instead of waiting for the
interval. Each
thread is harvested once per retirement — a thread continued afterwards by replying to an old
answer is harvested again when it retires next. The pass shares
`CONSOLIDATE_MIN_REMAINING_PERCENT` with the nightly consolidation, and at its default of `0`
never defers: a spent subscription runs on `CODEX_FALLBACK_MODEL` instead.
Operators can run it on demand inside the container with
`python -m discord_codex_bot.harvest` (`--force` ignores the quota gate); the nightly
consolidation has the same entry point, `python -m discord_codex_bot.consolidate [--force]`.

Once a week a digest reads many conversations together, because most threads are a question or
two and harvest finds nothing in any one of them. On `DIGEST_WEEKDAY` (0 = Monday … 6 = Sunday,
default 6; `-1` turns it off) at `DIGEST_HOUR` (default 01:00, `CONSOLIDATE_TIMEZONE`, so the
consolidation that night merges what it adds) it takes every thread used in the last
`DIGEST_DAYS` (default 7): those harvest retired, from `harvest_ledger.jsonl` next to the thread
store (kept 35 days, stamped with when the member last used the thread, not when it was
harvested), plus each conversation's current thread. Only members' own messages are
read, never the assistant's.

- **Per member** with at least two conversations: interests or habits that recur in two or more
  of them. These are inferences, so the note's name starts with `（推測）`; the model is told to
  treat such a note as a hint and never tell the member it as fact. A member who disagrees
  deletes it with `/<prefix>-forget`.
- **Per server** with at least two members talking: facts about the server itself (recurring
  events, shared games, the server's own terms, running jokes, house rules) that at least two
  different members mention. The name starts with `（多人提及）`. Nothing about an individual
  member goes there. Conversations in every channel the Bot can see feed them, private channels
  and private threads the Bot is in included (checked against the gateway cache; a channel the
  Bot cannot see, or any doubt, is left out). Server notes reach every
  channel's prompt of the server. The operator CLI below has no Discord connection, so it
  writes personal notes only.

Each note must quote the members' own words: one exact quote from each of at least two different
conversations (personal) or members (server), every quote found character for character in the
message it cites, or the whole note is dropped. Sensitive traits (health, religion, politics,
sexuality, finances, location, contact details), one-off questions, tracking/reminder operations
and anything already noted are excluded; at most three notes per scope per week. The run uses
`codex exec --output-schema` with no web search or other tools, shares the quota gate with
consolidation, and logs only counts. Consolidation never puts a marked note in the same batch as
a stated one: each marker is consolidated as its own group and every result is given its group's
marker back, so an inference cannot be merged into a fact and lose its label. Operators can run it now with
`python -m discord_codex_bot.digest [--force]`.

Notes are consolidated once a day. At `CONSOLIDATE_HOUR` (`CONSOLIDATE_TIMEZONE`, default 02:00
Asia/Taipei) the Bot rewrites every scope of every guild. `CONSOLIDATE_MIN_REMAINING_PERCENT`
defaults to `0`, so it simply runs: a spent subscription falls back to `CODEX_FALLBACK_MODEL`
rather than failing. Set a percentage and the Bot first reads the five-hour window's
`usedPercent` from the Codex app-server (no turn spent) and skips the night when less than that
remains. The rewrite goes through every scope of every guild
(server-wide and each member) through `codex exec --output-schema`: duplicates and fragments are
merged, contradictions resolved newest-wins, nothing invented. Input is fed in batches of
`CONSOLIDATE_MAX_INPUT_BYTES`; each scope's previous state is kept in `.backup/` until the next
run, and a failed scope is left untouched. Codex's own background memory consolidation is not used
(it needs 6 h of idle time in a long-lived process and has no member dimension).

The persona is a fourth operator-only layer: `persona/*.md` (gitignored except its README and
the sample) is appended to the runtime rules to make the `AGENTS.md` Codex loads as project
instructions on every request — the place with the most weight this deployment can give it. A
member who wants the plain assistant turns it off with `/codex-style persona:關閉人設`, which serves
them from the persona-free working directory; a thread keeps the one it started in. Setting a
personal style does not do this by itself: style and persona are separate settings, so asking for
shorter answers does not also discard the character.

That composition happens when the Bot starts, not when the image is built, so the persona and the
default output style can be replaced while it runs: `/<prefix>-persona action:上傳` opens a modal
taking one `.md` for each (either alone is fine, UTF-8, 20000 characters). An uploaded file lives
in the Codex volume and takes precedence over the image copy until `action:還原…` deletes it, so a rebuild no
longer discards it — and editing the repo then rebuilding has no visible effect while an upload is
in force, which is what the status action is for. Whatever the upload replaced is written to
`BACKUP_DIR/instructions/<kind>-<timestamp>.md` first. The command is gated like the other
operator switches (server owner, Administrator/Manage Guild, or `LINKCLEAN_ADMIN_IDS`); note that
the persona is shared by every allowed guild, so an admin of one changes it for all of them.

Codex reads `AGENTS.md` once when a thread starts and never re-reads it on resume, so every change
here retires all live threads: the instruction fingerprint moves and no existing thread resumes.
A member's next message goes on with the conversation in a new thread, and the retired threads are
harvested into personal memory as usual.

Both files are the operator's own, so neither is in git: copy `persona/AGENTS.example.md` to
`persona/AGENTS.md` and `config/output-style.example.md` to `config/output-style.md`, or upload
them at runtime. A clone with neither runs with no persona, and with the example as its default
style: the image copies `config/output-style.example.md` (a short zh-TW style) when
`config/output-style.md` is missing. Empty `config/output-style.md` for no default style.

Output style has two layers. `config/output-style.md` is the operator's default; when it has
content it is injected as `<OUTPUT_STYLE>` into every prompt (rebuild the image after editing).
Each member can set their own with `/codex-style text:…` for a one-liner, or `/codex-style upload:True` to
send one Markdown file — a slash-command option is a single line, so anything longer belongs in a
file. The upload is UTF-8 `.md` bounded by 4000 characters, the same ceiling Discord puts on a
modal paragraph. Either way it is stored as `memory/<guild>/users/<member>/style.md` and injected
as `<PERSONAL_STYLE>`, which takes precedence over the default where they conflict. Inspect it with `/codex-style`
and return to the default with `/codex-style clear:True`.

Codex can also generate images (`image_generation = true`). The built-in tool writes them to
`CODEX_HOME/generated_images/<thread_id>/`; the Bot attaches them to the reply (up to 10) and
deletes that directory afterwards. Leftovers from crashed requests are swept with the attachments.

`/codex` accepts an optional `image` attachment (PNG/JPEG/WebP/GIF, `MAX_ATTACHMENT_BYTES`). The
file is saved into a per-request directory under `/tmp/discord-codex` (container tmpfs), passed to
`codex exec -i`, and deleted when the request finishes; a sweeper removes any leftover request
directory older than one request timeout every `ATTACHMENT_SWEEP_MINUTES`. Restarting the container
also clears the tmpfs.


### Grok as a model provider

With `XSEARCH_URL` set, Grok is also a backend members can pick (`/codex-model provider:Grok`):
the models and effort levels are the plan's own catalog, read from the sidecar's `/models` and
refreshed every six hours (as of 2026-10: grok-4.7, grok-4.7-build-fast, grok-4.6 at low/medium/high/
xhigh, and grok-4.5 without xhigh); an effort a model does not offer maps to the closest one
below it. `DEFAULT_MODEL=grok:grok-4.7|medium` makes it what members get until they choose.

A member's message becomes the prompt of a Grok session, so prompt injection is a given: turns
run in the same sidecar and under the same rules as X lookups — no client tools, the enforced
tool-gate hook, a fresh home per session, and an answer is used only if the session's stream is
the locked-down one. The Bot's own `<web>`/`<fetch>`/`<run>` loop, memory and persona work as
for every backend; Grok's server-side X search is available to the model. Grok keeps no
conversation, so the Bot keeps a transcript (`gk-…`) and replays up to `GROK_HISTORY_CHARS`.
The sidecar takes at most 200,000 characters of prompt, so a longer one is cut before it is sent,
in this order: the replayed turns (oldest first), the earlier conversation carried over from
another backend (oldest text first), linked pages, attached files, memory (each from its end), then
the steps already done for this message (oldest first). The member's message is never cut; a prompt still too long goes down the chain. Each cut
is logged.

When Grok cannot answer, the turn moves down `MODEL_CHAIN` (grok → codex → agy), the same way
Codex already fell back to agy, and `/codex-status` shows the last fallback. A turn skips Grok
outright when the plan's weekly usage is past `GROK_CHAT_MAX_WEEKLY_PERCENT` (chat and X lookups
share one weekly quota; the rest is left for X, a reserve that shrinks from whole a week before
the reset to none within a day of it; `AGY_RESERVE_PERCENT` keeps the same kind of reserve on the
agy pool for Claude, read from agy's `/usage` every `AGY_USAGE_MINUTES`), or for an hour after three refused sessions in ten minutes (one alert,
not one per message). A request the sidecar rejects as malformed is reported, not hidden by a
fallback. Background jobs (memory consolidation, tracking classification) stay on Codex → agy:
they need structured output, and their quota is not the members'.

**Images on Grok.** Grok Build takes an image only inline on its command line, where Linux caps
one argument at 128 KiB, or as a tool result. So a chat turn with images gets exactly one tool:
`images__get_image` from `xsearch/image_mcp.py`, a stdio MCP server that returns attached image
N from the session's scratch and can reach nothing else. The enforced policy allows that one MCP
server by its exact command; `tool-gate` denies every other tool (it only stays out of the image
tool's way); the session's `--allow` rule and the dispatcher (`use_tool`) are given on image
turns only; and the stream check accepts calls to that tool alone. PNG and JPEG are sent (up to
8 images, 10 MiB each, 16 MiB together — an image turn costs about 7× its images in the
sidecar's memory); a GIF or WebP, or anything past those limits, makes the
turn fall back down the chain as before. After changing `GROK_VERSION`, also run
`docker compose exec xsearch python3 /srv/smoke-images.py` (three sessions: both images must
be seen; a shell attempt in an image session must be denied and refused; and with the shell put
back on the command line, the hook alone must deny it when dispatched through `use_tool`).

### Custom emoji (optional, `EMOJI_ENABLED`)

The model reads the server's own emoji by how its members use them. Samples go into
`EMOJI_DB_FILE` (default `CODEX_HOME/emoji.sqlite3`, in the daily backup):

- a member's message with one of the server's static emoji, together with the channel's message
  before it;
- a message someone reacted to with one (further reactions on it only count as uses).

Every channel the Bot can see is sampled, private ones included. The
newest 100 samples are kept per emoji, and a deleted message takes its samples with it. Animated emoji and stickers are not described.

**History.** The history is read once, in the background:

- It goes back `EMOJI_BACKFILL_DAYS` (default 90; 0 = none) from the first start. A page of 100
  messages at a time, with a pause between pages.
- It is resumable: a restart goes on where it stopped. A larger value later reads further back
  from where it ended.
- Each guild logs the channels it may not read (no View Channel or Read Message History) and
  the ones whose archived threads Discord would not list, by name, along with its totals.

**Descriptions.** Daily at `EMOJI_DESCRIBE_HOUR` (default 04:00 in the consolidation timezone;
-1 = off), behind the same quota gate as harvest:

- Up to `EMOJI_DESCRIBE_MAX` emoji with new samples are described from their image and samples,
  in one or two sentences: what each looks like, and what members use it to say.
- With fewer than 3 samples an emoji is described by its looks only and marked 用法樣本不足. It
  is described again once new samples come in.
- Descriptions written elsewhere go in with `python -m discord_codex_bot.emoji import <file>` (JSON
  lines: guild_id, emoji_id, description, insufficient, source, generated_at). Each must name a
  static emoji that is still on that guild, and the sample-count rule is applied to it.
- `python -m discord_codex_bot.emoji export <dir>` writes each emoji waiting for a description
  (its samples, its image and the shared instructions) for that.
- `python -m discord_codex_bot.emoji status` shows counts and backfill progress.

**In answers.** `<:name:id>` in a message, the replied-to message included, becomes
`:name:（description）`, or just `:name:` while there is none and for animated emoji. MEMORY
lists the server's 50 most used emoji in a `[伺服器表情]` section. No emoji picture is ever sent
along: that would make the message an image turn, which skips the router.

### Yu-Gi-Oh card recognition (optional, `CARDSCAN_URL`)

A separate service on the Docker host recognises the cards in an image from their artwork,
reached through its own relay; its HTTP contract is in [`docs/card-scan.md`](docs/card-scan.md).
While `CARDSCAN_URL` is set, HELP tells the model to reply with `<cardscan/>` (or
`<cardscan image="N"/>`) when an attached image shows cards and the member asks what they are.
The Bot sends each image to the service (`cardscan.py`), at most 8 per answer and one at a time,
and returns the cards grouped by main, extra and side deck with copy counts, Japanese and English
names, passcode and Konami cid, listing the candidates of every uncertain card. A Neuron deck
screenshot is split by its section headers; a photo is split by card outlines, and when
`GEMINI_API_KEY` is set and Gemini marks more cards than the outlines found, the Bot scans again
with Gemini's boxes.

### A computer for the model (optional, `AGENT_VM_URL`)

Every model that answers has a computer: a Linux virtual machine of the member who asks. The model
decides by itself when to use it, to calculate, convert files, build a web site or a chart, or work
in a real browser. The machines run on the Docker host, under the manager in
[`agentvm/`](agentvm/README.md), and are reached through a relay of their own
(`deploy/orbstack/README.md`).

- **Steps** (`computer.py`): a reply with `<run>commands</run>` or `<look>image</look>` is a step.
  The Bot carries it out in the VM and sends the result back, until a reply holds no such tag. All
  backends get the same description of it in the prompt. The commands never run in the Bot's
  container, and the VM gets no key and no login.
- **Limits**: none on the time of a command, nor on the number of steps and of lookups (web, pages,
  APIs, notes, history) in an answer, with or without a VM: long work must not be cut off. The
  member can stop it with ❌ or the stop command. Five replies in a row that
  fail, cannot be read or bring back what an earlier step did end the work; a step of 30 seconds or
  more never counts, so a model may wait for a long job. The output of one reply is cut to its
  beginning and end, 60,000 characters in all. A model without threads of its own (Grok, the
  routers) gets the question with every step, and the oldest steps are left out first.
- **Another model takes over** when the first one cannot go on: it gets the question, the last
  steps with their results and the last images. The files are in the VM.
- **Progress**: the placeholder shows the step, when it began, when the command last wrote
  something, its last lines and the ❌ button. After more than a minute of work the Bot mentions the
  member when the answer is there. A restart of the Bot marks the answers under way as interrupted.
- **Turns**: two answers at a time use a VM and one per member; the others wait in order. A model's
  turn waits in the same queue as every question; a running command holds no place in it.
- **Files**: attachments of any format up to 50 MB go to `/work/in`. Files that an answer creates or
  changes in `/work/out` come back with it, each up to 50 MB or the server's upload limit, in further messages when one
  does not hold them. `/work`, its `NOTES.md` and installed packages stay for the next question.

### Image generation (optional, `IMAGE_GEN_URL`)

Pictures come from a separate image service on the Docker host, reached through the same relay
path as the local model. Its HTTP contract is in [`docs/image-service.md`](docs/image-service.md).
The service owns the model catalog, the prompt pipeline and the GPU queue. The Bot owns who may
generate, how many, and delivery. With `IMAGE_GEN_URL` empty the feature is off: `/<prefix>-image`
is not registered, the help leaves it out, and the model is not offered the tool.

- `/<prefix>-image` takes a prompt and, optionally, a model (autocompleted from the catalog), an
  aspect, a count, a seed, a negative prompt, `enhance` (`local`, `cloud` or `off`: how the
  service rewrites the prompt; unset is the model's default), upscale and detailer. For
  image-to-image it also takes `image` (PNG, JPEG or WebP, at most the catalog's
  `max_input_bytes`), `strength` (0 to 1) and `mask` (white = repaint), sent to the service as
  base64; `mask` or `strength` without `image` is refused. An option left unset is the model's
  default; one the model does not list, an `enhance` value outside the model's `enhancers`, and
  an input of the wrong type or size are refused before anything is downloaded or queued. The
  placeholder shows the queue position and then the steps, ❌ cancels the job on the service too,
  and a job that outlives the 15-minute interaction is posted in the channel.
- In conversation the model can append `<image_gen prompt="…"/>` (with `model`, `aspect`,
  `count`, `seed`, `negative`, `enhance`; no input image). Each tag is checked against the same
  catalog when the answer arrives and starts its own job when admitted. The answer gets a
  short note, and the picture is posted in the channel when it is ready, after the channel is
  checked against the allowlist again, without pinging anyone.
- The tag runs only when the member's own message asks for the local service: it contains 地端,
  本機, 本地 or `local`, or a model id or name from the catalog (whole words), or the member did
  so earlier in the same conversation (remembered in memory for up to 1000 conversations and
  lost on restart), so a follow-up such as "now 16:9" needs no repeat. The
  local service is slow and shares the local model's GPU, and Codex has its own image tool, so a
  plain "draw a cat" is not sent there: the model is told to use its own tool or explain how to
  ask for the local one, and a tag emitted anyway is not run (the answer says how to ask for it).
- The local model and image jobs share one GPU queue on the host: one item runs, at most 3 wait,
  and a further request is refused at once (429 `queue_full`). The member is told the local
  queue is full and to try later; a refused chat turn does not count as the local model failing.
  While a streamed local answer waits, the placeholder shows how many items are ahead.
- Each server has an on/off switch and a spoiler setting, stored in
  `CODEX_HOME/linkclean.sqlite3`, so the nightly backup covers them. The operator changes them
  with `image get` / `image set` ([`docs/admin-cli.md`](docs/admin-cli.md)).
- Images are posted behind a Discord spoiler by each server's `spoiler` setting: `auto` (the
  default) hides the images of jobs the service marked `sensitive`, `always` hides every image,
  `off` hides none. The service judges a job from its prompt only, so under `auto` an image the
  model made explicit from a plain prompt is posted unhidden; `always` covers that case.
- Neither image jobs nor local-model turns wait in the Bot's serial queue, which serializes every
  other model turn: a local turn waiting for the GPU behind a picture would otherwise stop every
  member's answers. The host's GPU queue serializes them instead, and two turns of one local
  conversation still run one after the other, so neither drops the other's exchange from the
  transcript.
- `IMAGE_GEN_API_KEY` is optional, sent only to the service as a Bearer token.
  `IMAGE_GEN_TIMEOUT_SECONDS` (default 1800) bounds one job from the first poll that is no longer
  `queued` to the last download; `LOCAL_LLM_TIMEOUT_SECONDS` bounds a streamed local answer from
  its first event that is not the queue's SSE comment. Waiting in the GPU queue has its own caps,
  `IMAGE_GEN_QUEUE_WAIT_SECONDS` and `LOCAL_LLM_QUEUE_WAIT_SECONDS` (default three times the
  matching timeout), so a stuck service cannot hold a request forever. A local request that is
  not streamed cannot tell waiting from running and gets both.

### X lookup and X accounts (optional, Grok subscription)

X has no free API, so X posts are read through the fxtwitter API, and X accounts could not be
tracked at all. The optional `xsearch` service closes both gaps with the operator's **SuperGrok
or X Premium+ plan**: it runs Grok Build headless and asks xAI's server-side X search three
fixed questions — this post, this account's recent posts, does this account exist. It uses the
plan's quota, not xAI API credits. With `XSEARCH_URL` set, an X link that fxtwitter cannot serve
falls back to it, and `/codex-track source:https://x.com/<account>` tracks an X account (every
`X_TRACKING_INTERVAL_MINUTES`, default 60, because each check is a Grok session; a check takes
10–100 s).

A fourth question, a topic search, serves every backend: a model that cannot search X replies
with `<xsearch query="…"/>` and the Bot returns the posts the sidecar found, each with its link.
Among the `/x/*` lookups the query is the only free text that reaches a prompt (`/chat` forwards
members' conversation as before and is not bounded this way), so the sidecar bounds it (200
characters, one line, no control characters) and passes it as a JSON string. One answer runs at
most 20 different searches (a repeated query reuses its result): the tags may come from a page or
post the model read, and each search is a Grok session on the plan shared with X tracking.

Grok Build is a coding agent with a shell, files, web fetching and background jobs. In the
sidecar it has none of them (`xsearch/server.py`). Two layers prevent: the command line removes
every client tool and denies the rest, and a root-owned enforced policy
(`/etc/grok/requirements.toml`) denies every tool call. One layer detects: an answer is used
only if the session started with an empty toolset, used nothing but the server-side X search
(checked on the tool name the CLI fills in, not on model-written input) and emitted only event
shapes we know — anything else is refused and logged as `REFUSED unsafe grok session`. That
check cannot undo a tool that already ran; it is how a failure of the first two shows up.
Every lookup runs in a fresh, empty Grok home and working directory on tmpfs holding only a copy
of the login, and everything it wrote is deleted afterwards, so no session can shape the next.
Members never write the prompt of a post, account or recent-posts lookup: the Bot sends a
numeric post id or an account name, both validated. A topic search carries a query instead,
bounded and quoted as described above. What comes back was read out by a model from X content, so it is re-checked: a post
whose snowflake id disagrees with its time is dropped (otherwise one injected post with a huge
id would become the tracking cursor and hide every real post), and posts read for a link are
labelled unverified, with a note when the author differs from the link's account. Grok's own `--sandbox`
needs user namespaces that the hardened container does not grant, so there the container is the
sandbox (read-only rootfs, non-root, no capabilities). Its network is not restricted by this
repo: it needs xAI, and limiting what else it can reach is up to the host. Note the pitfall that motivated layer 3: `--disallowed-tools run_terminal_command`,
spelled as the tool list spells it, leaves the shell in place.

Sign-in, once: sign in to Grok Build on any machine (`grok login`), then copy its
`~/.grok/auth.json` into the sidecar's volume (owner 1000, mode 600):

```bash
docker compose build xsearch
docker volume create tommy_test_xsearch_home
docker run --rm --user 0 -v tommy_test_xsearch_home:/v -v ~/.grok/auth.json:/in/auth.json:ro \
  --entrypoint sh discord-codex-bot-xsearch:local \
  -c 'install -o 1000 -g 1000 -m 600 /in/auth.json /v/auth.json && chown 1000:1000 /v'
docker compose up -d xsearch
```

Then set `XSEARCH_URL=http://xsearch:8090` and restart the Bot. The image builds on amd64 and
arm64 hosts alike (an Apple Silicon Mac included): `xsearch/Dockerfile` picks Grok's x86_64 or
aarch64 build and pins each by its own checksum. After changing `GROK_VERSION`, update both
`GROK_SHA256_AMD64` and `GROK_SHA256_ARM64`, then
re-run the negative control for the enforced hook (one Grok session):
`docker compose exec xsearch sh /srv/smoke-layer2.sh` must print `OK`. Then the file-mention check
(8 sessions): `docker compose exec xsearch python /srv/smoke-mentions.py` must print `OK`. The CLI
expands `@ /path` (any whitespace after the `@`) into the file even with `--verbatim`, and runs a
leading slash command; that it ignores a fullwidth `＠` and a word-joined `/` was measured, not
documented, so a new version must be checked before it serves members. A new version may also store its
login differently: a refreshed login is only kept when its fields match the old file, so if the
xsearch log shows `login file changed shape; not kept`, sign in again and copy the new
`auth.json` into the volume as above before the old token expires.

Cost and pace: one lookup at a time (others wait up to 30 s, then get a 429); a post is cached
for an hour; the link fallback is capped at 30 lookups an hour; a failed account check waits the
full interval before the next. Tracking passes run sources one after another, so each X account
adds its 10–100 s to every pass that checks it, delaying the YouTube/Twitch/web sources behind
it. The service has no authentication of its own: anything on its compose network can spend the
plan's quota through it, so it sits alone on `xsearch_net`, shared only with the Bot. The token refreshes itself in
the volume; if the machine you copied it from refreshes the same login, one of the two may have
to sign in again.

## 6. Add the production server

Invite the same application to the production server. If that server is administered by someone
else, the owner temporarily enables **Public Bot** in the Developer Portal, hands them the invite
URL below, and turns Public Bot off again once they have added it. A server that is not listed in
`ALLOWED_GUILD_IDS` gets no commands and every request is rejected, so the allowlist — not the
Public Bot switch — is the real gate.

```text
https://discord.com/oauth2/authorize?client_id=<APP_ID>&scope=bot%20applications.commands&permissions=277025508352&integration_type=0
```

`277025508352` is the six permissions of step 1.6 plus Use Application Commands; use
`294205385728` to add Manage Messages and Manage Threads.

Then update `.env`:

```dotenv
ALLOWED_GUILD_IDS=<test guild id>,<production guild id>
```

For server-only restriction across every channel, clear the channel allowlist:

```dotenv
ALLOWED_CHANNEL_IDS=
```

Recreate and verify:

```bash
docker compose up -d --force-recreate
docker compose logs --tail=100 bot
```

The startup log must show command registration for exactly the two allowed guild IDs. No per-user
filter exists; every member who can see and invoke the command in those guilds may use it.

## Memory and security boundaries

- Codex runtime policy lives in `config/codex-config.toml`; the entrypoint copies it into
  `CODEX_HOME` on every start, so the named volume never keeps a stale policy.
- Codex local memory is enabled and stored under `/var/lib/codex/memories/` in the named volume.
- CLI prompt history is disabled with `history.persistence = "none"`.
- Session files remain enabled because automatic memory generation needs durable session input.
- The container mounts no host home or source workspace.
- Codex command tools, apps, browser, computer use, plugins, `view_image` (reads local files),
  goals and multi-agent are disabled; image generation is enabled. Web search is enabled (`web_search =
  "live"`); it runs on OpenAI's side, so the container itself never makes outbound requests for
  it. The model-visible tool list is then `web__run` plus `apply_patch`, which the read-only
  sandbox plus `approval_policy = "never"` rejects (verified: asking `/codex` to create a file is
  refused and nothing is written).
- The Codex child process receives a minimal environment without `DISCORD_TOKEN` and runs in its
  own process group so a timed-out request cannot leave the native binary running.
- The root filesystem is read-only, Linux capabilities are dropped, and no host port is published.
  Unprivileged user namespaces are unavailable inside the container, so Codex's own `bwrap`
  sandbox cannot start; container isolation is the effective boundary, which is why the execution
  tools stay disabled.

This is a private personal deployment. Anyone in either allowed guild can spend the same ChatGPT
subscription quota. The serial queue limits concurrency but does not create additional quota.

### Shared-link cleaning

`/<prefix>-linkclean` sets the per-server mode from a menu: `all` (default) reposts
the message, its text included, with clean links and then deletes the original; `links`
only replaces links-only messages and never appends, so a message with text is left exactly as
posted (and with no Manage Messages nothing happens); `off` disables the member-visible part.
`status` reports the current mode. The server owner, Administrator, Manage Guild, or
operators listed in `LINKCLEAN_ADMIN_IDS` may use this command.

The repost names the author on its first line, keeps the reply it was, and has a delete button
for the author, who cannot edit it. The original stays, and in `all` mode the changed links are
appended below it, when reposting would lose or change something:

- the Bot has no Manage Messages, or the repost would pass 2,000 characters
- it has attachments or stickers, is a forward, or started a thread
- it @mentions a member, a role or everyone, because their notification would point at a deleted
  message, or it asks the Bot something, because the answer replies to it
- it has code formatting, emoji of a server the Bot is not in, or words typed right after a link
  with no space that cleaning would remove with the link's parameters

An original that is edited or deleted while the Bot is posting wins, and the repost is removed.
Channel summaries and quoted replies attribute a repost to the member who wrote it.

Two layers remove tracking parameters. The [ClearURLs](https://gitlab.com/ClearURLs/rules)
rule set (LGPL-3.0, 200+ site-scoped providers, refreshed by `data-refresh` and reloaded by the
Bot without a restart; see [Generated data](#generated-data)) is applied first, including its
known redirector unwrapping
(for example `google.com/url?q=`); its affiliate-id (`referralMarketing`) and request-blocking
(`completeProvider`) rules are not used. The Bot's own blocklist (`utm_*`, click ids such as
`fbclid`, `gclid`, `ttclid`, `igsh`) is then applied as the floor, so cleaning still works
with no rules file. Generic application parameters such as `ref` and `source` remain.
YouTube `si`/`feature` and Threads `xmt` are removed only on those hosts. Recognized signed
URLs are left intact. This cannot identify every site's custom signing or routing scheme.

`/<prefix>-embedfix` (default on) additionally swaps post links on X, Threads, TikTok, Pixiv,
Tumblr and Facebook to embed-fixer proxies (`vxtwitter.com` / `fixupx.com`, `vxthreads.com`,
`tnktok.com` / `tiktxk.com`, `phixiv.net`, `tpmblr.com`, `facebed.com`) so Discord previews the video or image; a human who clicks is
sent back to the original site. Before swapping, the Bot fetches the proxy page as Discord's
crawler would and keeps the original link unless that page carries a card, so
a proxy that is down or blocked never replaces a working link. A card means a video or image
tag; for Threads and Facebook it may instead be the post's own text, because a text post has no picture and
is exactly the post whose native preview is worth replacing. That relaxation is guarded: a
share code the proxy cannot resolve still answers 200 with a card, so the generic placeholder
description it serves there is refused; facebed answers a post it cannot read with Facebook's
login wall, whose fixed description is refused the same way. Pixiv works are rated through
Pixiv's public illust endpoint first: R-18 / R-18G links are delivered as `||spoilers||` so
Discord blurs the preview, and a work whose rating cannot be read is not swapped at all. X posts
are rated the same way through the vxtwitter API's `possibly_sensitive` flag. A link
the member already spoilered stays spoilered in every copy the Bot posts, and a message that
is only a spoilered link still counts as links-only. Replying to one of these reposts does not
wake the Bot by itself (Discord's reply ping lands in `mentions`); a typed `@Bot` in the reply
does, and the repost's links are then folded into the question. Delivery follows the linkclean mode above. Instagram, Reddit and Bluesky are not proxied: no live proxy that redirects humans
and beats the native preview was found (verified 2026-09-16).

An X post can carry more media than one card shows: when it mixes in a video or gif, vxtwitter
shows Discord at most 10 media per card and selects page N with `/p<N>` after the status path,
counting photos, videos and gifs alike. A post of photos alone gets one card with all of them,
the same on every `/p<N>` (verified 2026-12-31), so it is never paged. fixupx ignores the suffix
(verified 2026-11-14). The `x多圖分頁` option of `/<prefix>-linkclean` sets what the Bot does with such a post:

- `on` (default): a link the Bot swaps to vxtwitter for such a post with more than 10 media becomes
  every page link, `/p1` to `/p<N>`, built from the plain `/<user>/status/<id>` path (a query
  such as `?s=20` is dropped). The media count comes from the same vxtwitter API answer as the
  sensitive flag, so paging adds no request. An unknown count, the fixupx fallback, and a
  link to one item (`/photo/3`) keep the single link.
- `all`: additionally, a `vxtwitter.com` or `fixvx.com` post link a member posts without a page
  suffix gets the missing page links (`/p2` onward) posted below it, in either linkclean mode
  (they are no copy of the member's text); the member's message is never replaced for this.
  This works with `/<prefix>-embedfix` off too. A failed API read adds nothing.
- `off`: one link per post.

Discord previews at most 5 links per message, so page links that do not fit go into further
messages; the Bot posts at most 3 messages per member message (the repost or first appended
message included) and drops and logs pages beyond that. An appended note under a message that stays
still posts each changed link on its own, as before. Every page link of a sensitive or
member-spoilered post is spoilered.

With Manage Messages in the channel, link-only messages are reposted with author attribution
before deleting the original. Emoji and punctuation are preserved. A link-only reply is
reposted as a reply to the same message, so it stays in its conversation. Attachments,
stickers, forwards, thread starters and oversized replacements keep the original; clean links
are appended instead. Without Manage Messages, clean links are always appended. If deletion fails,
both messages may remain. Every message the Bot posts this way carries a 🗑️ button that deletes
that one message; only the member who shared the link can use it, and it keeps working after a
restart (the button's custom_id carries the member's ID). The switch controls visible reposts;
internal link cleanup stays on.

## Operations

A deployment where nothing starts by itself (firewall and probe first, a guard, a daily data
refresh, automatic deploys of `main` with rollback, a diagnosing wake from the Mac) is in [`deploy/orbstack/`](deploy/orbstack/README.md).

```bash
# Status
docker compose ps
docker compose exec bot codex login status

# Logs
docker compose logs --tail=200 bot

# Restart
docker compose restart bot

# Stop without deleting login or memory
docker compose down

# Start again
docker compose up -d
```

Do not run `docker compose down -v` unless the ChatGPT login and all Bot memories should be deleted.

## Updating

The images pin all three agent CLIs, so a rebuild never changes one: Codex and Antigravity in
`Dockerfile`, Grok in `xsearch/Dockerfile`, the last two with a checksum per architecture. To see
which have a newer release, and to write the new versions and checksums into every place that
names them:

```bash
python3 scripts/cli_versions.py          # prints "<name> <pinned> <newest>" for each outdated CLI
python3 scripts/cli_versions.py --write
```

`deploy/orbstack/mac/dcb-cli-update.py` does this once a week, checks the new versions and opens a
pull request. After a change by hand, `scripts/cli_check.py` does the same check for Codex and
Antigravity inside a container of the new image.

xAI publishes no checksums; the ones written for Grok are of the files as downloaded at that
moment. After a Grok change also run the three `smoke-*` checks above. `CODEX_VERSION` in `.env`
overrides the pinned Codex version. Then rebuild and re-run the tests and authentication check:

```bash
UV_CACHE_DIR=.uv-cache uv sync
UV_CACHE_DIR=.uv-cache uv run pytest
docker compose build --pull
docker compose up -d
docker compose exec bot codex --version
docker compose exec bot codex login status
```

### Generated data

Three data sets change on their own schedule, not with the code: the ClearURLs rule set
(`scripts/fetch_clearurls.py`), and the Taiwan/mainland name tables the hexdata API relies on —
`lol-names.json` for the Bot and `*譯名對照.md` for the model — built from Data Dragon,
CommunityDragon and hexdata by `scripts/build_lol_names.py`. A new champion, augment or item
arrives with a patch; upstream rules move about monthly.

The one-shot `data-refresh` service runs both into the `generated-data` volume, which the Bot
mounts read-only at `/var/lib/discord-codex/data`; compose fixes that path for both services, so
it is not an `.env` setting:

```bash
docker compose --profile refresh run --rm data-refresh
```

Each file is written only when its content changed, after the Bot's own parser accepted it, and
replaced atomically. The Bot checks the files at most every few seconds and reloads a changed one
on its own: no rebuild and no restart. A file it cannot parse is logged and the last good copy
stays in use. A failed ClearURLs fetch keeps the old rules and the run still succeeds; a failed
name build exits non-zero. The last output line is the summary: `data-refresh: changed <files>;
…` or `data-refresh: unchanged; …`. Schedule the command on the host (cron or a timer) as often
as wanted; running it when nothing changed costs a few requests.

The volume is not in the daily backup: it is a cache the refresh rebuilds from the upstream
sources. After restoring a backup onto a new host, run the command above once.

The copies in the repository (`config/lol-names.json`, `config/clearurls.json`, and the tables in
the operator's `permanent/topics/`) are baked into the image as the floor, used while the volume
has no copy (a fresh volume) or only a broken one. Nothing is regenerated into the working tree
on the host, so pulling never conflicts with generated data. To refresh the repository copies,
run the scripts directly (`uv run python scripts/fetch_clearurls.py`,
`uv run python scripts/build_lol_names.py`) and send the result as a pull request.
