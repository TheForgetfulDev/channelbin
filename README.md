<img src="static/img/logo/channelbin-logo.png" alt="" width="72" height="72">

# ChannelBin

[![tests](https://github.com/TheForgetfulDev/channelbin/actions/workflows/tests.yml/badge.svg)](https://github.com/TheForgetfulDev/channelbin/actions/workflows/tests.yml)

ChannelBin is a self-hosted IPTV channel tester and recorder (DVR).

## What and Why ChannelBin Exists

I had two major problems I wanted to solve: I wanted to record shows I couldn't watch live, and I wanted to understand what IPTV channels I actually have.

### Record channels (DVR)
I tried a number of different tools for this and they all worked great when your provider and internet are solid, but apparently mine aren't. I would sit down expecting to watch a 4 hour recording of an event, only to find it had stopped after 49 minutes.

ChannelBin makes every possible effort to complete a recording. That means constantly monitoring the stream and restarting every time it stops, while also being able to automatically switch to alternate channels and alternate accounts when they're available. 

### Know what channels I have
I have several IPTV providers, each with 30,000+ channels. There are plenty of existing tools that can help me organize them and hide channels and groups I don't care about, but I couldn't find anything that answered the questions I had... which of the 20+ seemingly identical channels was the best one to watch an event on? Which ones actually work? Which ones are just duplicates of the same channel? Which ones are actually 4k or 1080p@60fps?

ChannelBin has health check and health/quality scoring. It connects to a channel, measures what data it receives, grabs a screenshot, captures all metadata, and keeps a score of the channel over time.

I also added a channel and EPG browser and search to help me find what's even out there. 

The same event often airs on dozens of different channels in different regions. There are different announcers, different commercials (or no commercials), and different streams that I didn't even know existed. Or sometimes I want to record a live event after it already happened but I don't know where to look to find another airing. 

It's actually been really fun using the search and surfacing channels that I didn't know I had.

---

## Contents

- [What it does not do](#what-it-does-not-do)
- [Features](#features)
- [Install](#install)
  - [Docker](#docker-recommended)
  - [Unraid](#unraid)
  - [GPU conversion (optional)](#gpu-conversion-optional)
  - [Running it directly](#running-it-directly)
- [First run](#first-run)
  - [Quick start guide](docs/QUICK-START.md)
  - [User guide](docs/USER-GUIDE.md)
- [Configuration](#configuration)
- [Network binding and exposure](#network-binding-and-exposure)
- [Output files](#output-files)
- [Backup and restore](#backup-and-restore)
- [Moving to another machine](#moving-to-another-machine)
- [Versioning and upgrades](#versioning-and-upgrades)
- [Home Assistant integration](#home-assistant-integration)
- [IPTV output](#iptv-output)
  - [Sharing ChannelBin over the internet](#sharing-channelbin-over-the-internet)
- [Troubleshooting a provider sync](#troubleshooting-a-provider-sync)
- [How I use AI on this project](#how-i-use-ai-on-this-project)
- [Feedback and contributions](#feedback-and-contributions)
- [Architecture, briefly](#architecture-briefly)
- [License](#license)

---



## What it does not do

ChannelBin has no EPG source of its own. 

It imports guide data from your provider's XMLTV or
Xtream feed and builds everything on top of that. If your provider's EPG is thin, wrong, or badly
matched to its own channels, ChannelBin will faithfully show you thin, wrong, badly matched data.
It expects you to already have EPG you trust from somewhere. Fixing bad guide data is not a
problem this app solves.

It also does not stream to you, transcode on the fly, or replace a media server. It records files
and hands them to whatever you already use to watch them.

## Features

**Recording**

- Schedule by channel, merged channel, or raw URL, one time or on a recurring schedule.
- Stall detection with automatic restart, then concatenation of every segment into one file.
  Configurable stall timeout, restart delay, and failure ceiling.
- Fast-fail handling for a stream that never really starts, so a dead feed does not burn an
  entire recording window pretending to work.
- Failover to the next-highest-scored channel of a merged channel when the active feed dies mid-recording,
  after trying the same stream through another of your accounts when the trouble is the account's.
- Post-processing to mp4 or mkv, with re-encode triggered only when the capture is measurably
  damaged (or always, or never).
- Filename templates with a live preview and tag cleanup, plus an optional move to a finished
  directory and an optional post-recording script.
- Recording profiles, so a set of capture and post-processing choices can be applied by name.
- Optional retention sweep for old recordings.

<img src="docs/screenshots/recording-what-happened.png" alt="A finished recording whose stream kept dropping. What happened says in plain words that the file holds 12m 30s of video, that the stream stopped delivering video 14 times and a retry got it back, that 6m 17s of the window had nothing capturing, and that ChannelBin could not reach the server but cannot tell whose fault that was. Below it, a frame from the recording, a timeline of when it was capturing, and the file's format, restarts, downtime and capture gaps.">

**Knowing what happened**

- A Home page showing what is recording and coming up, with each recording's elapsed and
  remaining time and bytes captured, updated live. A recording's own page adds its stall and
  failure counts and a periodically refreshed thumbnail of the frame being recorded right now.
- A per-recording event log: every stall, restart, failover, and conversion step with timestamps
  and reasons.
- A segment breakdown with the size and duration of every individual ffmpeg run.
- Capture diagnostics kept alongside the recording, so a failed capture can say why it failed
  rather than just that it did.
- Alerts, with optional push delivery to Discord, Pushover, Home Assistant, email, or WhatsApp
  via Apprise service URLs, rate limited so one bad night does not become forty notifications.

<img src="docs/screenshots/dashboard-live.png" alt="Home with two recordings in progress, each with its elapsed time, size and end time, totals across the top and the accounts beside them.">

**Channels and health**

- Health checks that connect to a channel, measure resolution and bitrate against configurable
  thresholds, capture screenshots, and record the result.
- An IPTV output: ChannelBin as an Xtream Codes source an IPTV player adds as an account, serving
  the TV Guide's channels and merged channels with the guide's listings, a merged channel playing as one
  channel with failover. Its own page gives the details to connect with, lets you take a
  channel off the output, and shows who is watching and why each play ended. Off by default.
- A live preview: watch or listen to a channel's actual stream from its page, to confirm it is
  the right channel and that it plays before a recording relies on it. The stream is copied
  into a short HLS window, and a preview gives its connection up to any recording that needs
  it. When the browser cannot decode a channel or a recording, it says what the browser said,
  and with a GPU set up ChannelBin offers to re-encode it so it plays.
- A rolling health score per channel, weighted toward recent observations, fed by health
  checks, what real recordings actually produced, and how long an IPTV player watched it through
  the IPTV output without trouble.
- Health check profiles and a nightly maintenance window, so checks run when nothing else needs
  the connection.
- Merged channels: turn the duplicate feeds of one channel into a single channel that appears
  once in the guide, ranked by score, with a suggest-duplicates helper to build them.
- Per-account connection limits, so ChannelBin never opens more simultaneous streams to a
  provider than the account actually allows.

<img src="docs/screenshots/channel-group.png" alt="A merged channel's page for Red Bull TV: three copies of the channel from two accounts, one row each, every one switched on for recording and for its health check, with its account, score, picture format and bitrate. The one a recording starts on is starred; it fails over to the others. Under the rows, its weekly health check and its last run: two passed and one failed.">

**Guide and search**

- A scrollable multi-day TV Guide grid built from your imported EPG, with recording indicators
  on programs that are already scheduled.
- Channel search and airing search over the whole catalog, with filters, facets, saved columns,
  and a search that stays responsive on a catalog of well over a hundred thousand channels.
- An EPG browser for finding a program across every channel that carries it.
- Tags for organizing channels your own way.

<img src="docs/screenshots/tv-guide.png" alt="The TV Guide: a grid of channels down the side and programs across the next few hours, each channel with its health score, and recordings marked on the programs they belong to.">

<img src="docs/screenshots/channel-search.png" alt="Channel Search with &quot;sports&quot; typed in: 11 matching channels out of 1,063, each with its logo, its health, what it is airing now, the merged channels it is in and its account. A Filters button above them opens the rest of the filters.">

**Accounts and operations**

- Xtream and M3U/XMLTV accounts, synced on a schedule, with sync logs and a sync that stands
  aside when a recording is running or about to start.
- Experimental: alternate hosts and logins per account, and providers that link accounts
  reaching the same backend, so a shared login counts its seats once and a channel carried by
  two of them is recognized as one. Complete, but new; expect rough edges. Which to use when:
  [Accounts, logins, hosts and providers](docs/USER-GUIDE.md#accounts-logins-hosts-and-providers).
- A jobs page listing every scheduled job with its next run time, and a maintenance page.
- Log viewer, in-app settings editor, automatic config and database backups, and a sanitized
  support bundle for sharing diagnostics without sharing credentials.
- Optional password gate for the whole app.
- A read-only Home Assistant integration.

<img src="docs/screenshots/phone-tv-guide.png" alt="The TV Guide on a phone, 375 pixels wide: the menu folds into a button, channels run down the left with their logos and a dot for their health, and programs scroll sideways from now." width="300">

---

**Sports schedules**

- Follow a league or specific teams and see who is playing, when and where for the next three weeks,
  in your own timezone. Schedule data comes from [TheSportsDB](https://www.thesportsdb.com/), with
  [ESPN](https://www.espn.com/) kept beside it for the leagues ESPN has; ChannelBin fetches both for
  you, slowly and only for what you follow, and ships none of it. ESPN can be turned off for every
  league in Settings, or for one league on its page.
- Each game is matched to the listings in your own guide that carry it, with the reason for every
  match and a Remove button that asks why and how far (this game, its league, its sport or every
  game), so a league's page says where a game is on and lets you record it
  from there. A recording of a matched game says what it is, and can take the event's poster and its
  league, teams, venue and date in its file name.
- An auto-record rule can name a league or a team: it then shows the games it expects, records each
  game once, can skip replays, and can record from an event channel when no guide lists the game.
- A followed team or league can be a channel of its own on the IPTV output, which plays the game from
  the same channel a recording of it would use and shows a waiting screen between games.

## Install

### Docker (recommended)

```bash
curl -fsSLo docker-compose.yml \
  https://raw.githubusercontent.com/TheForgetfulDev/channelbin/main/docker-compose.example.yml
# edit the two volume paths and PUID/PGID, then:
docker compose up -d
docker compose logs -f
```

Open [http://localhost:5000](http://localhost:5000). ffmpeg is in the image; nothing else to
install.

The image is `ghcr.io/theforgetfuldev/channelbin`, published for amd64. The example compose
file pins a release version rather than `latest`, so an update happens when you move the pin
and never in the middle of a recording. `:latest` exists for trying it out by hand. To build
the image yourself, clone the repo and replace the `image:` line with `build: .`.

Converting recordings on a GPU is optional and needs one extra line in the compose file - see
[GPU conversion](#gpu-conversion-optional).

#### Volumes

| Mount | Holds |
|---|---|
| `/config` | `config.yaml`, the database (`dvr.db`), `instance/` (the generated secret key, database and config backups) |
| `/dvr` | recordings, live thumbnails, health check screenshots |

On first start the container writes a short starter `config.yaml` into `/config` and drops the
full annotated template beside it as `config.example.yaml`. Edit either the file or Settings in
the web UI - both write to the same place. Everything that must survive an image upgrade lives
on these two volumes; nothing is kept in the container.

#### PUID / PGID

The container writes to the mounts as `PUID:PGID` (default `1000:1000`) rather than as root, so
your recordings are owned by a real account on the host. Set them to your own `id -u` / `id -g`.
The `/config` volume is chowned to match at every start; `/dvr` deliberately is not (it is
routinely a large share). ChannelBin checks every folder it is configured to write to - recordings,
thumbnails, screenshots, backups - and one it cannot write shows up in the Readiness check and
as an alert, with the uid it was checked as.

`TZ` sets the container's clock. It does **not** set the app's display timezone - that is
`display.timezone` in `config.yaml`, so scheduled times mean the same thing either way.

#### Restarting

Some settings need a restart, and Settings has a Restart button. Inside a container it works by
exiting the process, so **`restart: unless-stopped` (as in the example compose file) is what
brings the app back** - without a restart policy the container simply stops.

### Unraid

The Unraid template is [`docker/unraid-template.xml`](docker/unraid-template.xml). It maps the
same two volumes and the public port (38517, idle until it is set in Settings -
[Sharing ChannelBin over the internet](#sharing-channelbin-over-the-internet)),
defaults PUID/PGID to Unraid's `99`/`100`, and sets `--restart=unless-stopped`
under Extra Parameters - keep that, for the reason above. Unraid's autostart toggle is not a
restart policy.

- **Appdata (`/config`) holds the database, so keep it off the array.** Use an appdata share
  that lives on a pool only, or point it at the pool path directly
  (`/mnt/cache/appdata/channelbin`).
- **Map `/dvr` itself, not subfolders of it.** Thumbnails, health check screenshots,
  cached logos and profile poster images default to `/dvr/images`. With only subfolders mapped, they land in an
  unmapped volume inside `docker.img` and are lost when the container is updated.
- **Completed recordings** is an optional second path, mounted at `/dvr-complete`, for filing
  finished recordings somewhere outside the recordings share. Turn on **Move on complete** in
  Settings with that as the destination. A subfolder of `/dvr` works just as well and is
  faster, because the move is then a rename rather than a copy.
- **Images** is another optional path, mounted at `/images`, for keeping thumbnails, health
  check screenshots and cached logos off the recordings share. Set **Images directory** in
  Settings to `/images`; left unmapped, they go to `/dvr/images`.

Unlike the compose example, the template tracks `latest`: Unraid keeps the tag a container was
created with, so a pinned template would never show an update. Update between recordings.

The template has no GPU field, because Unraid cannot leave a device field empty: it passes
`--device=''` and the container refuses to start. To convert on the GPU, add
`--device=/dev/dri` to Extra Parameters yourself - see [GPU conversion](#gpu-conversion-optional).

### GPU conversion (optional)

When a recording is re-encoded to MP4, ChannelBin can hand the video to an Intel Quick Sync or
AMD GPU through VAAPI instead of libx264 on the CPU. On a 1080p60 recording that took about a
fifth of the CPU time for the same file size and picture quality. It needs two things: the
host's `/dev/dri` passed into the container, and the setting turned on.

**Pass `/dev/dri` as a device, not a volume.** Mapped as a volume the container can see the
device but is not allowed to open it, and every GPU encode fails with "Operation not
permitted". The three ways to write it:

| Where | What to add |
|---|---|
| Unraid | `--device=/dev/dri` in Extra Parameters (Advanced View), after `--restart=unless-stopped` |
| Docker Compose | `devices:` with `- /dev/dri:/dev/dri` (commented out in the example compose file) |
| `docker run` | `--device /dev/dri` |

Leave it out on a machine with no GPU: docker will not start a container whose device does not
exist. It works on Linux hosts only; Docker Desktop on Windows or macOS, and WSL, do not pass a
VAAPI device through.

You do not need to add the container to the host's `render` or `video` group. At every start
the container gives its own user access to whatever group owns the device it was handed, and
says so in its log.

**Then turn it on:** Settings > Recording, **Video encoder** = GPU (VAAPI). It is shown once
post-processing is on and re-encoding is allowed. **GPU device** defaults to
`/dev/dri/renderD128`, which is right on almost every machine with one GPU. Maintenance >
Readiness has a **The GPU encoder works** check that runs a one-second test encode on the
device.

If the GPU is missing or fails, the conversion still finishes in software with libx264. The
recording's event log says which encoder did the work and why it fell back, and a device that
fails its test encode also raises an alert naming the reason.

The same device lets Preview and Play re-encode a channel or a recording the browser cannot
decode as it is: after a decode failure the player offers **Try re-encoded**. It works whenever
the device passes its test encode, whether or not conversions use the GPU, waits for any
conversion to finish first, and never encodes on the CPU. It decodes on the GPU too; if the GPU
cannot decode that stream, it restarts once decoding on the CPU and the player says so.

Running without Docker, the same setting works if your ffmpeg has `h264_vaapi`, the VAAPI
driver for your GPU is installed (`intel-media-va-driver` on Debian and Ubuntu), and the user
running ChannelBin can open the render node (usually by being in the `render` group).

### Running it directly

Python 3.12 and ffmpeg. Both `ffmpeg` and `ffprobe` are required and are installed together
by the command below - ChannelBin bundles neither, and Maintenance > External tools reports
which ones it resolved.

**ChannelBin targets ffmpeg 7.1.** That is what the container ships, what Debian 13 provides,
and the one series the test suite runs against in CI - on the full suite and on real captures,
conversions, probes, health checks and screenshots up to 4K HEVC 10-bit. Other series are
untested rather than known-bad, and one of them is common: Ubuntu 24.04's `apt` gives you 6.1,
which measured identical when it was checked but is no longer exercised by anything. If your
ffmpeg is not 7.1 and something misbehaves, the version on Maintenance > External tools is the
first thing to report.

```bash
sudo apt install ffmpeg
pip install -r requirements.txt
# Ubuntu 23.04+ manages Python packages externally (PEP 668), so either add
# --break-system-packages to that command or use a virtualenv:
#   python3 -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt

# A writable output directory, owned by the user that runs the app:
sudo mkdir -p /dvr && sudo chown $USER:$USER /dvr

python3 run.py
```

Open [http://localhost:5000](http://localhost:5000).

The app starts with sensible built-in defaults and needs no config file at all. To customize,
`cp config.example.yaml config.yaml` and edit what you want; every key you leave out keeps its
default.

## First run

A new install opens on Home with a **Get started** banner that walks you through four
steps: add your IPTV account, set up the machine to record, add a channel to the TV Guide, and
record something. No IPTV provider yet? Get started can load free example
channels so you can try it first.

- **[Quick start](docs/QUICK-START.md)** - those four steps in detail, from a new install to a
  recording on disk.
- **[User guide](docs/USER-GUIDE.md)** - what comes next: reading a recording's page, health
  checks, merged channels and failover, auto-record rules, conversion and notifications.

Once you have the basics, merging the duplicate feeds of the channels you care about most is
the single most useful thing to set up: it is what lets a recording start on the best feed and
fail over to another one mid-recording.

## Configuration

Everything lives in `config.yaml`, editable from Settings in the web UI or directly on disk.
`config.example.yaml` is the annotated reference: every value in it is the built-in default, so
copying it changes nothing until you edit it, and it carries every setting a normal install would
ever set. The table below is only the handful people change first.

| Setting | Default | Description |
|---|---|---|
| `recording.dvr_output_dir` | `/dvr` | Where segments and the in-progress file are written |
| `recording.post_process.format` | `mp4` | Convert finished recordings to `mp4` or `mkv` |
| `recording.post_process.reencode_mode` | `damaged` | Re-encode only damaged captures, `always`, or `never` |
| `recording.move_on_complete.destination` | none | Where finished files move to, when enabled |
| `recording.filename_template` | `{date} - {title} - {sub_title} - {channel}` | Output filename pattern |
| `watchdog.stall_timeout_seconds` | 30 | Seconds of no file growth before declaring the stream dead |
| `watchdog.restart_delay_seconds` | 30 | Seconds to wait before restarting after a stall |
| `watchdog.max_consecutive_failures` | 10 | After this many failed restarts, fail over to another channel, or wait and try again until the window ends |
| `watchdog.stall_move_count` | 3 | Move a merged channel's recording to another of its channels after this many stalls in the window below, even when every restart succeeds. 0 disables |
| `watchdog.stall_move_window_minutes` | 30 | The rolling window those stalls must fall inside |
| `accounts.default_max_connections` | 1 | Simultaneous connections allowed per provider account |
| `sync.sync_interval_hours` | 12 | How often accounts re-sync |
| `sync.epg_days_ahead` | 3 | Days of future EPG to import, and the width of the guide grid |
| `display.timezone` | `America/New_York` | Any IANA timezone; all display times use it |
| `display.time_format` | `12h` | `12h` or `24h` |
| `flask.port` | 5000 | Web UI port. config.yaml only: a wrong one leaves Settings unreachable to undo it |
| `flask.host` | `0.0.0.0` | Bind address, see below. config.yaml only, for the same reason; not ChannelBin's address |
| `flask.public_url` | none | ChannelBin's address (Settings, System): the server address IPTV Output shows and the start of push-notification links. Never where it listens |
| `flask.behind_proxy` | False | "The web UI is behind a reverse proxy" (Settings, System), with a Test of your proxy under the switch. The web UI's port only; restart required |
| `flask.trusted_proxies` | `[]` | "Reverse proxy addresses" (Settings, System): the addresses or ranges your proxy connects from. With any listed, a proxy is believed only from them, on both ports; restart required |
| `public.port` | 0 | "Public port" (Settings, Integrations). Off at 0. A second port answering only the services switched on for it, for a reverse proxy to put on the internet ([Sharing ChannelBin over the internet](#sharing-channelbin-over-the-internet)); restart required |
| `public.behind_proxy` | False | "The public port is behind a reverse proxy" (Settings, Integrations). The public port only; restart required |
| `integrations.output_feed.public` | False | "The IPTV output answers on it" (Settings, Integrations, Public port). Takes effect at once |
| `integrations.mcp.public` | False | "The MCP server answers on it" (Settings, Integrations, Public port). Takes effect at once |
| `integrations.player_api.public` | False | "ChannelBin TV answers on it" (Settings, Integrations, Public port). Takes effect at once |
| `ffmpeg.extra_input_args` | `[]` | Extra ffmpeg arguments before `-i` |

## Network binding and exposure

By default the app binds `0.0.0.0`, so it is reachable from **every device on your LAN**. This is
intentional: `0.0.0.0` is the only bind that works across all deployment topologies (direct LAN
use, a reverse proxy on the same host, a proxy on a separate host, VM, or container).

There is an **optional password gate** (off by default) under Settings > Security: turn on
`auth.enabled` and set a password, and every page and API endpoint requires signing in. Read this
plainly - **it is a door on something that was standing open, not a hardened, internet-grade auth
system.** One shared password, no usernames, no accounts, no roles, no 2FA. It raises the bar from
"anyone who can reach this server" to "anyone who can reach this server and knows the password" -
worth having, and not by itself a reason to expose the app to the internet.

**Do not expose this app directly to the internet, gate on or off.** Settings controls that
execute code on this machine - the post-recording script (`recording.post_script.path`) and the
`ffmpeg.path` binary path - mean anyone who can authenticate (or, with the gate off, anyone
who can simply reach the web UI) has arbitrary command execution as the app's OS user, not just the
ability to reschedule a recording. CSRF does not help either way: it only stops a malicious website
forging a request through your browser, and does nothing once someone can reach the server
directly. If you need remote access, put it behind a VPN or a reverse proxy that itself requires
authentication (HTTP basic auth, an OAuth proxy, Tailscale, etc.) in addition to the password gate,
not instead of it.

If - and only if - your reverse proxy runs on the **same machine** as ChannelBin, you can set
`flask.host: 127.0.0.1` so the raw port is unreachable except from the proxy itself. **Do not** set
this if the proxy, or the devices you browse from, run on a different host: it will make the app
unreachable (connection refused) rather than tightening it.

### Password gate: forgotten password / locked out

The gate has no "forgot password" flow (there are no email addresses or accounts to reset with) -
recovery means editing `config.yaml` with shell access to the machine, which is also why the gate
protects against the **network**, not against someone who already has shell access to this box:

1. Open `config.yaml` and find the `auth:` block.
2. Set `enabled: false` (leave `password_hash` alone - you don't need to touch it, though
   clearing it to `''` in the same edit is harmless and does the same thing).
3. Restart the app.
4. The app is reachable with no password again. Go to Settings > Security and set a new password,
   then turn `auth.enabled` back on from the GUI. Setting a new password here does **not** ask for
   the old one, because with the gate off there is nothing to prove: anyone who can reach the app
   at that moment can already change anything. Once the gate is back on, changing the password
   requires the current one as usual.

Two related notes:

- **Changing the password signs out every other device.** Each session is stamped with which
  password it was issued against, so a change invalidates all of them - the browser you changed it
  in stays signed in, everything else has to sign in again. That is the way to evict a session you
  are not happy about.
- **Rotating `flask.secret_key`** (or deleting `instance/secret_key` so a new one is generated)
  invalidates every existing session cookie - it signs everyone, on every device, out at once.
  That is a legitimate way to force a re-login everywhere, not just an auth-gate detail.
- **Lockout counts by client IP**, which is only the real visitor when "The web UI is behind a
  reverse proxy" (Settings, System; `flask.behind_proxy`) is on, your proxy is in "Reverse proxy
  addresses" if that list holds anything, *and* your reverse proxy appends to
  `X-Forwarded-For` rather than passing the client's own copy through (nginx:
  `proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for`, not `$http_x_forwarded_for`).
  Forwarding it verbatim lets a caller present a fresh address per attempt and never trip the
  lockout. The Test button under the switch tells you which yours does. With the switch off, every
  request through a proxy looks like one IP instead, so a single attacker can lock the whole LAN
  out of signing in, for 5 minutes at first and for up to a day at a time if they keep at it.
  Neither weakens the password itself; both are worth getting right before relying on the
  lockout as more than a speed bump.
- **A port that believes a proxy believes whoever connects to it**, unless "Reverse proxy
  addresses" (`flask.trusted_proxies`) names the proxy. With the switch on and that list empty,
  anyone who reaches the port without going through the proxy can send a made-up
  `X-Forwarded-For` with every wrong password and is never locked out. So leave the web UI's
  switch off if you open ChannelBin straight at home, or list the address your proxy connects
  from (the Test names it). The Readiness page says when a port has been reached that way.
- **Each lockout is longer than the last.** 5 wrong passwords in 15 minutes lock an IP out for
  5 minutes. If the same IP is locked out again, that lockout is 15 minutes, then 30 minutes,
  1 hour, 6 hours, 12 hours, and 24 hours every time after that. Signing in with the right
  password once a lockout has ended, or 24 hours with no new lockout, starts the IP again at
  5 minutes. The count is kept in memory, so restarting ChannelBin ends every lockout and
  forgets every step: that is the way back in if you are the one locked out.
- **An IPv6 address is counted by its /64.** One home connection is handed that whole range, so
  the lockout treats it as one visitor; an IPv4 address is counted by itself.
- **`auth.cookie_secure`** is the switch for an always-HTTPS deployment (e.g. behind a
  TLS-terminating reverse proxy). Leave it `false` on a plain-HTTP LAN setup - a `Secure` cookie
  is never sent over plain HTTP, so turning this on without HTTPS in front of the app locks
  everyone out immediately, including you. It requires a restart to take effect.

## Output files

Recordings are written to `recording.dvr_output_dir` (default `/dvr`) and, if
`recording.move_on_complete` is enabled, moved to its destination when finished.

During recording, temporary segment files exist as `<name>_seg_000.ts`, `_seg_001.ts`, and so on.
They are deleted after successful concatenation. With post-processing enabled the concatenated
`.ts` is converted to mp4 or mkv, and the source `.ts` is deleted if
`recording.post_process.delete_source` is on. The converted file is checked for missing video
first: if it lacks video the `.ts` has, the `.ts` is kept, the recording is flagged and an alert
is raised, so the conversion can be retried from it.

## Backup and restore

ChannelBin's whole state is exactly three paths:

- `dvr.db` - the SQLite database (recordings, channels, accounts, EPG, everything else)
- `config.yaml` - your settings, including provider account credentials
- `instance/` - the auto-generated Flask signing key (`instance/secret_key`), plus the
  `config-backups/` and `db-backups/` subdirectories from the automatic backups below

Nothing outside those three paths carries state that survives a restart.

**To back up:** stop the app, then copy the three paths somewhere else. Stopping first guarantees
a consistent snapshot; there is no live-backup tooling built in.

**To restore:** put the three paths back in the same relative layout and start the app. That is
the whole procedure - there is no restore command or wizard.

**Why there is no export/import feature:** a sanitized export cannot be re-imported (the secrets
are what make it work) and an importable export cannot be sanitized, so one feature cannot serve
both purposes. This file-set copy *is* the backup and restore story. The Support Bundle
(Maintenance > Support bundle) is the separate, sanitized-for-sharing diagnostic story - it is for
getting troubleshooting data to someone else, not for restoring your own install.

### Automatic backups

Before any database migration runs, the app snapshots the database automatically:

- **When:** only on a startup that actually has pending schema migrations, which means the first
  start after upgrading to a release that changes the schema. Normal restarts take no backup.
- **Where:** `database.backup_dir` in `config.yaml` (default `instance/db-backups`, relative to
  the app directory), named `dvr-pre-schema-v<N>-<timestamp>.db`, where `<N>` is the schema
  version the upgrade is about to apply - so the file named `v5` is the state of your database
  from *before* migration 5 ran.
- **What:** a compacted, self-contained copy (made with `VACUUM INTO`), valid on its own, with no
  `-wal`/`-shm` sidecar files needed. It is built on the database's local disk first and then
  moved into `backup_dir`, so the drive holding `dvr.db` transiently needs about one database's
  worth of free space; the backup dir itself can be a network share.
- **Keep it off shared storage.** A snapshot is your whole database, which stores provider
  account credentials in plaintext, and a config backup is `config.yaml` verbatim (signing key,
  notification webhook tokens). Both default to `instance/`, on local disk, and a directory the
  app creates is `0700`. Pointing either `backup_dir` at a network share or a directory other
  users can read hands those secrets to everyone who can read it.
- **Retention:** the newest `database.migration_backups_keep` snapshots are kept (default 3; set
  0 to keep all).
- **If the backup itself fails** (backup dir unwritable, disk full), the app refuses to start
  rather than migrating without a safety net. Fix `database.backup_dir`, or - if you accept the
  risk - set `database.pre_migration_backup: false`.

`config.yaml` gets the same treatment: it is copied into `config_backup.backup_dir` (default
`instance/config-backups`) before any config migration rewrites it, and on a daily schedule.

## Moving to another machine

ChannelBin's whole state is two files plus the generated key: `config.yaml` and the database.
Restoring them into a new install is the entire migration - the app adopts them on the next start,
and migrates the database forward if the backup came from an older version.

Take the newest of each from the old install:

- **the database** - `instance/db-backups/dvr-pre-schema-v*.db`, or just `dvr.db` itself (stop the
  app first, and take `dvr.db-wal` with it if you copy a live one)
- **the config** - `instance/config-backups/*-channelbin-config-backup.yaml`

With Docker:

```bash
mkdir -p config recordings
cp <the backup>.db                             config/dvr.db
cp <the backup>-channelbin-config-backup.yaml  config/config.yaml
# edit config/config.yaml - see the table below - then:
docker compose up -d
docker compose logs -f
```

**A config backup from a non-Docker install points at paths that do not exist in a container,
and the first one stops the app from starting at all.** Fix these before the first start:

| Key | Change it to | If you don't |
|---|---|---|
| `logging.file` | delete the line (logs go to stdout) | container exits immediately with `PermissionError` on the old machine's log directory |
| `database.path` | `/config/dvr.db` | the app looks for the database somewhere that isn't mounted |
| `recording.dvr_output_dir` | a path under `/dvr` | recordings write outside the volume, or fail |
| `recording.move_on_complete.destination` | a path under `/dvr` | finished recordings fail to move |
| `recording.post_script.path` | a path inside the container, or `enabled: false` | the post-script fails after every recording |
| `flask.serve_mockups` | `false` | serves a route that has no content in the image |

`database.backup_dir` and `config_backup.backup_dir` need no change - they are relative and land
on the `/config` volume by themselves.

Two things to expect on that first start:

- **A database from an older version is migrated forward, and it snapshots itself first.** The
  snapshot is a full copy of the database written to `/config`, so the volume needs room for two
  of them. Restoring a 1.1 GB database took about 11 seconds to snapshot and under a second to
  migrate; the app will not start if the snapshot fails, deliberately, since it is the only way
  back.
- **The app resumes the schedule it was carrying.** Account syncs and health checks belong to the
  restored database, so they start firing as soon as it boots. **Stop the old install first** -
  two copies polling the same provider account will collide on its connection limit, and can leave
  both looking broken.

## Versioning and upgrades

ChannelBin uses [semver](https://semver.org). The version lives in `app/version.py` and is shown
in the page footer. Pre-1.0, MINOR releases may include breaking changes. After 1.0: MAJOR may
need manual intervention, MINOR adds features (the app migrates your data automatically), PATCH
is fixes.

Every release is tagged `v<version>` and gets a section in [CHANGELOG.md](CHANGELOG.md).

**Upgrading** is automatic: on startup the app migrates `config.yaml` and the SQLite database to
the current version. Install the new code and start the app; there are no migration commands to
run.

### Recovering from a failed upgrade

If a migration fails, the app logs the failing migration number, rolls back that step, and refuses
to start; your pre-upgrade snapshot is intact. The same procedure also works if the upgrade
succeeded but you want to go back to the older release:

1. **Stop the app** and make sure no process is left running.
2. **Restore the snapshot:** copy the newest `dvr-pre-schema-v*.db` from your backup dir over
   `dvr.db`, and delete `dvr.db-wal` and `dvr.db-shm` if present (they belong to the replaced
   file):
   ```bash
   cp instance/db-backups/dvr-pre-schema-v2-2026-07-17-04-00-00.db /path/to/channelbin/dvr.db
   rm -f /path/to/channelbin/dvr.db-wal /path/to/channelbin/dvr.db-shm
   ```
3. **Reinstall the code version you were upgrading from** (e.g. `git checkout v0.1.0`). This step
   matters: if you start the *new* code against the restored database, it will simply attempt the
   same migration again - fine if you are retrying after fixing something like a full disk, wrong
   if you are trying to stay on the old version.
4. **Restore the matching config backup** if the release also migrated `config.yaml` - pick the
   newest file in `config_backup.backup_dir` from the moment of the upgrade, or use Maintenance >
   Backup & Restore once the app is running. A restore there always asks for a
   restart, so every restored setting takes effect - take it when the banner appears.
5. **Start the app** and confirm the version in the page footer.

Anything recorded *after* the snapshot was taken is not in the snapshot. With automatic backups
that window is normally seconds long, but if you roll back days later, expect the database to be
from the moment of the upgrade.

To check where a database stands, its schema version is `PRAGMA user_version` and the applied
migration history (with app versions and timestamps) is in the `schema_migrations` table:

```bash
sqlite3 dvr.db 'PRAGMA user_version; SELECT * FROM schema_migrations;'
```

The app refuses to start against a database created by a newer version than the running code (the
error message says which versions are involved). That is the signal you are accidentally running
old code against an upgraded database, rather than anything being corrupted.

## Home Assistant integration

ChannelBin has a read-only Home Assistant integration. It allows you to see details like
what is recording right now, when your next upcoming recording is, unread alerts, account health
status, and more.

It lives in its own repository,
[channelbin-homeassistant](https://github.com/TheForgetfulDev/channelbin-homeassistant), which is
what HACS installs from. The full entity list, the requirements and every install method are
documented there.

### Turn the API on first

This half is done in ChannelBin, before you add anything in Home Assistant. Go to
**Settings > Integrations**:

1. Generate a Home Assistant API key. It is shown once - copy it before leaving the page, since
   only its hash is stored afterward.
2. Turn the **Home Assistant integration** switch on. It stays disabled until a key exists, which
   is why the key comes first.

Both are required. The status API rejects a request unless the switch is on and the key matches,
and it answers the same way in either case, so a switch left off looks exactly like a wrong key.

---

## IPTV output

ChannelBin can be an Xtream Codes source itself. Turn the IPTV output on and an IPTV player such as
TiviMate adds ChannelBin as an account the way it adds a provider - and then sees your TV
Guide: every channel and merged channel in it, filed by category, with the guide's own listings and any
names you give them for the player,
instead of the provider's twenty-thousand-channel list. A merged channel plays as one channel, from
the copy ChannelBin would record from right now, and moves to another copy mid-stream if that
one dies.

Go to the **IPTV Output** page, under Channels & guide:

1. **Add a login**: who it is for, and the username and password the IPTV player logs in with.
   Every IPTV player uses one, yours included, and each person can have their own.
2. **Turn on**.
3. In the IPTV player, add an Xtream Codes account with the server address, username and
   password from the page's **Connect an IPTV player** card (each has a Copy button; pick the
   login at the top when there is more than one). A player that takes a playlist instead gets
   the M3U and XMLTV addresses from the same card.

The page counts the channels the player gets. Its **Channels on the IPTV output** button opens
the list as a player gets it, category by category, where a channel is taken off the output while
it stays in your TV Guide, a whole category hidden, the categories and the channels inside each
put in your own order or sorted, a channel moved to another category or one of your own, and a
channel, a merged channel or a category given a name for the IPTV output only; the rest of
ChannelBin keeps the real names and the TV Guide's order.

Three ways the stream can reach the IPTV player, chosen by **How the IPTV player gets the stream**:

- **Proxy** (the default): ChannelBin plays the channel through itself. It holds a provider
  connection for the IPTV player, buffers a few seconds behind live so a dropout or a failover plays
  through, and can say why a play stopped. Everyone on the same channel shares one connection, and a
  channel that is being recorded is watched from the recording, with no connection of its own. A
  recording always wins: when one needs the connection an IPTV player holds, the player carries on from
  the recording if that is the channel it is watching, and otherwise moves to another channel of its merged channel or game that has a connection free, and
  when there is none it is cut and the Alerts page names the recording that took it.
- **Redirect**: the IPTV player is sent straight to the provider's stream for the channel chosen at that
  moment. No failover mid-stream, the provider's credentials reach the IPTV player, and ChannelBin never
  sees when the play ends - so a recording that then needs the connection is refused by the
  provider rather than warned about here. **Recordings leave alone**, per account on the IPTV
  Output page, tells the recorder how many connections to leave for the player in this mode.
- **Mixed**: merged channels and sports channels play through ChannelBin, as in Proxy, so a merged
  channel still moves to another copy when a stream drops; every other channel is sent straight to the
  provider, as in Redirect. Each channel's row on the page says which way it plays, and
  **Recordings leave alone** applies here too.

Redirect and Mixed only send a player straight to your provider when its login is set to
**Play straight from your IPTV provider at home** (Change, in the login's row). That is off for a
new login, since it hands that player your provider login; every other login plays through
ChannelBin in every mode, and so does every play on the public port. A login you moved from an
older version, where it was the one main login, has it on.

The page's **Watching now** and **Recent plays** cards list each IPTV player playing and how every
play ended or why it was refused, and the Readiness check says whether the IPTV output can serve. It is off by default
and nothing of it runs while it is off.

### Sharing ChannelBin over the internet

To let people outside your home watch, give each of them a login on the IPTV Output page's
**Logins** card, and put the IPTV output on the internet through a reverse proxy - the IPTV
output and, if you choose, the MCP server and the ChannelBin TV app, never the rest of ChannelBin. The web UI stays on your home network: **never forward ChannelBin's own
port (5000) to the internet** (see [Network binding and exposure](#network-binding-and-exposure)).

ChannelBin can open a second port for this, the **public port**, which answers only the
services you switch on for it in Settings, Integrations, Public port: **The IPTV output answers
on it**, **The MCP server answers on it**, **ChannelBin TV answers on it**, or any of them together. Every switch starts off, so setting the port
makes nothing public by itself. Every page, every setting, the rest of the API, every other file
ChannelBin serves and any service left off is a plain 404 there, so a mistake in the proxy
cannot expose the web UI. A service switched on or off takes effect at once; the port itself
opens when ChannelBin starts. For the IPTV output, on the public port:

- Every play goes through ChannelBin, even in Redirect or Mixed mode, so your IPTV provider's
  username and password never reach a player outside your home.
- A play that cannot start tells the player only what kind of problem it is, like "Nothing can
  play this channel right now", never the reason written for you. The same goes on the main port
  for every login you have not set to be told the whole reason. The whole reason is in Recent
  plays and the log.
- An address that gets the login wrong 10 times in 15 minutes is locked out for 5 minutes, even
  with the right password. Each lockout of the same address is longer than its last: 15
  minutes, 30 minutes, 1 hour, 6 hours, 12 hours, then 24 hours every time after that. After 24
  hours with no new lockout an address starts again at 5 minutes, and so does every address
  when ChannelBin restarts. This counts on the main port too. The Logins card lists each address
  locked out now, until when, and a button beside it that lets that one address try again and
  forgets its past lockouts. An IPv6 address is counted by its /64, the whole range one home
  is given.
- 30 or more wrong logins a minute, from every address together, shows on the Logins card and
  in the log as someone guessing. It is only an alarm: nobody is refused because of it.

Steps:

1. In Settings, Integrations, Public port, set **Public port** (`public.port`) to a port nothing
   else uses. `38517` is the suggested one: far from the ports internet scanners try first.
   Turn on **The IPTV output answers on it** (`integrations.output_feed.public`). Set
   **Address for people outside your network** (`public.url`) to the address your proxy answers
   on, like `https://tv.example.com`; the Logins card copies it into the details you send each
   person.
2. In the same place, turn on **The public port is behind a reverse proxy**
   (`public.behind_proxy`). Without it every player looks like the
   proxy, so a few wrong passwords from anyone lock everyone out. This switch is the public
   port's own: "The web UI is behind a reverse proxy" (`flask.behind_proxy`) covers the web UI's
   port only, and stays off if you open ChannelBin's pages straight at home. Then, under System,
   put the address your proxy connects from in **Reverse proxy addresses**
   (`flask.trusted_proxies`), like `192.168.1.10`. ChannelBin then believes only the proxy.
   Without it, anything that reaches the public port without going through the proxy can send
   a different made-up address with every wrong password and is never locked out.
3. In Docker, the port has to be mapped. `docker-compose.example.yml` and the Unraid template
   both map 38517 already (nothing listens on it until the public port is set). With
   `docker run`, add `-p 38517:38517`, or `-p 127.0.0.1:38517:38517` when the proxy runs on the
   same machine. If you picked another port, change the mapping to match.
4. Restart ChannelBin. The log says `Public port listening on 0.0.0.0:38517` and names the
   services that answer there, and the Readiness check names any problem: the port could not be
   opened, no service is switched on for it, the proxy setting is off, or the outside address is
   not set.
5. Point the reverse proxy at the public port only. nginx:

   ```nginx
   server {
       listen 443 ssl;
       server_name tv.example.com;
       # ssl_certificate ...; ssl_certificate_key ...;
       location / {
           proxy_pass http://192.168.1.10:38517;
           proxy_set_header Host $host;
           proxy_set_header X-Forwarded-Host $host;
           proxy_set_header X-Forwarded-Proto $scheme;
           proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
           proxy_buffering off;        # a live stream goes out as it arrives
           proxy_read_timeout 1h;
       }
   }
   ```

   Caddy:

   ```caddyfile
   tv.example.com {
       reverse_proxy 192.168.1.10:38517 {
           flush_interval -1
       }
   }
   ```

6. **Players connect to the proxy, and only the proxy connects to the public port.** The server
   address people type is the proxy's (`https://tv.example.com`, port 443), so on your router
   forward only the proxy's port, never the public port itself. ChannelBin believes the address
   the proxy says a player has. With **Reverse proxy addresses** filled in, a player reaching
   the public port directly is not believed and is counted by its own address. With it empty,
   that player could claim a new address with every wrong password and never be locked out.
7. Every login works on the public port, yours included. A new login gets a 12-character
   generated password; one you typed yourself may be shorter, and the Readiness check names
   every login whose password is under 12 characters while the public port is open and the IPTV
   output answers on it. If you will
   use it from outside, change it to a long one with Change in its row.
8. From outside your network (a phone off Wi-Fi), check it:
   `curl "https://tv.example.com/player_api.php?username=NAME&password=PASSWORD"` answers with the
   login's details, and `curl -i https://tv.example.com/` answers 404.

`public.host` (config.yaml only, default `0.0.0.0`) is where the public port listens; set it to
`127.0.0.1` only when the proxy runs on the same machine. ChannelBin does not do TLS itself: the
proxy does.

**The MCP server on the public port.** With **The MCP server answers on it** on, an AI app
outside your home network reaches the MCP server at your proxy's address followed by `/api/mcp`
(the AI MCP page shows it), with the same key as at home. An address that sends 10 wrong keys
there in 15 minutes is locked out on the same ladder as wrong IPTV output logins, and the AI MCP
page's History shows it. At home there is no lockout. claude.ai, ChatGPT and their phone apps
still cannot connect: they expect to sign in a way ChannelBin does not offer, so the public port
reaches only apps you run yourself, such as Claude Code.

**ChannelBin TV on the public port.** ChannelBin TV is a work in progress and has not been released
yet. It is in testing and will be available soon. With **ChannelBin TV answers on it** on, the ChannelBin TV
app on a TV in another house connects to your proxy's address, which the TVs card on the IPTV
Output page shows. Pairing works as at home, except that the TV shows no QR code: the person
there reads you the code on the screen and you type it into **Add a TV**. Four things hold on
the public port:

- The app is answered over https only. Your proxy has to answer on https and say so
  (`X-Forwarded-Proto`, which the nginx example above sets and Caddy sends by itself), and
  **The public port is behind a reverse proxy** has to be on, since that is how ChannelBin
  learns it. A TV that comes in any other way is told why and gets nothing else: no TV is
  paired over plain http out there, and a token sent that way is not answered.
- A TV outside is told only what kind of problem a play has, never the reason written for you,
  whatever its login is set to.
- Wrong tokens count toward the same lockout as wrong IPTV output logins. A TV at a locked-out
  address is told to try again later and stays paired.
- Fill in **Reverse proxy addresses** (step 2). With it empty, anything that reaches the public
  port without going through your proxy can claim any address, and the Readiness check says so.
- Turning the switch off cuts the TVs watching from outside at once. TVs at home carry on.

The proxy has to pass a stream on as it arrives and leave a quiet connection open for at least
15 seconds, which both examples above do. Before you pair a TV for someone else, make them a login
of their own with **Guest** on (a new login has it on, except your first; a login from an older
version has it off). Some answers to "Problem with this channel?" change things for everyone,
like hiding a channel, and on a guest's login you decide what its TVs can do there: nothing,
switch to another channel with the answer you set, or switch and choose. Someone asking for pairing
codes over and over from many addresses can keep a TV outside from pairing while they keep at
it; the log says when that happens, and no code is worth anything until you type it.

Older versions kept these settings under `integrations.output_feed` as `public_port`,
`public_host`, `public_behind_proxy` and `public_url`. ChannelBin moves them to `public` at its
first start, and turns **The IPTV output answers on it** on wherever a public port was set, so a
working setup keeps working.

---

## Troubleshooting a provider sync

If a sync against an Xtream provider misbehaves, the last thing I want is to re-run it against
the live provider over and over while I poke at it - that just means more load on an account I
don't control. So there's a debug mode that captures every raw API response to disk once, then
lets me replay a sync from those files as many times as I want with no network calls at all.

It's off by default and hidden from the UI unless turned on.

**Turn it on for one account:** open that account's **Edit** modal and flip the **Xtream debug
mode** switch, then save. This only affects that one account - the rest of the app is untouched.

**Turn it on for every account:** in **Settings**, enable `debug.xtream_debug_mode`. Only do this
if you're troubleshooting something that isn't tied to one account - it's a wider net.

Once debug mode is on for an account (either way), its page's overflow menu grows two extra
items:

- **Fetch & dump** - calls every Xtream API endpoint for that account (auth, categories, live
  streams, EPG) and writes each raw response to
  `instance/xtream-dumps/<account_id>/<yyyy-mm-dd>_<NN>/` (`<NN>` increments if you dump the same
  account more than once on the same day). Nothing is written to the database - this step only
  captures.
- **Sync from dump** - runs a normal sync, except it reads from the most recent dump directory
  instead of the network. Use this to reproduce and iterate on a sync bug without touching the
  provider again.

**A dump stores your provider credentials in plaintext.** Xtream stream URLs embed the
account's username and password directly in the path, and the raw playlist/API responses are
written to disk exactly as the provider sent them - so every dump directory contains them too.
The dump directory is created private (`chmod 700`) for that reason, but nothing encrypts the
files themselves: treat a dump like you would `config.yaml`, and don't share one without
scrubbing it first.

`debug.xtream_dump_dir` in `config.yaml` can point dumps somewhere other than
`instance/xtream-dumps/` if you need to.

---

## How I use AI on this project

ChannelBin was built with heavy AI assistance, and I would rather say that plainly up front than
have you work it out from the commit history.

I am an engineering manager with an IT and software background, and I treat AI the way I would
treat a capable junior developer. Every task, however small, goes through a planning step that I
review before any code is written. The output then gets a full code review from me, and changes
get tested - by the automated suite and by me actually using them. The AI does not decide what
this app is or how it behaves; it does a lot of the typing, and it does it under review.

That process is also why this repo has the shape it does. The project carries an unusually
detailed set of written standards, and the reasoning behind a decision tends to be recorded next
to the code that implements it, because that is what makes review possible at this pace. Those
standards themselves stay in the private repo I develop in, so you will see comments citing files
that are not here - [docs/CONVENTIONS.md](docs/CONVENTIONS.md) explains what they are and why you do
not need them to read the code.

The honest summary: I wrote this for myself, I have used and maintained it as my own DVR for
months, and everything in it has had a human deciding it was correct. If you would rather not run
AI-assisted code, that is a completely reasonable position, and I would rather you know now.

## Feedback and contributions

Bug reports and feature requests are welcome. I cannot promise to implement requests - this is
something I built for my own use and maintain in my own time - but I do read them, and a clear bug
report with logs is genuinely useful.

If you are sending a pull request, see [CONTRIBUTING.md](CONTRIBUTING.md) for the commit message
convention and the versioning and tagging policy.

For a diagnostic dump that is safe to share, use **Settings > Backup & Restore > Support Bundle** -
it redacts credentials and URLs on the way out, and takes the IPTV output's login names and every
internet address out of every line, so you can attach it to an issue without leaking your provider
details or anyone's home address.

## Architecture, briefly

```
Flask (threaded)
├── APScheduler   - fires start/stop, sync and health-check jobs (persisted to SQLite)
├── SQLite        - recordings, events, segments, channels, accounts, EPG
├── One watchdog thread per recording - polls output growth, detects stalls, restarts, fails over
├── Post-processor - concatenate, measure, convert, move
└── SSE           - the watchdog publishes events; Home and the guide subscribe
```

Python 3.12, Flask, Flask-SQLAlchemy, APScheduler 3.x, ffmpeg. No external database, no message
broker, no other services to run.

## License

MIT. See [LICENSE](LICENSE).

One third-party library ships in the repo: [hls.js](https://github.com/video-dev/hls.js), under
the Apache License 2.0, in `static/vendor/hls.js/` with its license text and a notice naming the
version. It plays the live channel preview in browsers without native HLS support.

Looking for commercials, off by default, uses the picture half of
[CLIP](https://github.com/openai/CLIP) ViT-B/32 by OpenAI, under the MIT License. It is not in the repo:
ChannelBin downloads it when the switch is turned on. Its license text is in
`app/commercials/NOTICE.md`.
