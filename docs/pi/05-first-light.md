# First Light

Milestones, not tickets. Each one ends with something you can sit on the couch
and feel. Order matters: the display pipeline is proven before any code is
written, because it is the only genuinely uncertain part.

## 1 · The Pi is a machine
Arch ARM on the SD (the `linux-rpi-16k` kernel swap), USB drive at
`/media/tv`, zram, volatile journald, SSH, ZeroTier.
**Felt:** headless boot, survives a power pull, ~140 MB used, cool and silent.

## 2 · The screen is proven — *no code yet*. This is the gate.
Every claim below must produce output that could have come out the other way.
A milestone that cannot fail proves nothing.

**2a — the HEVC block is reachable (the load-bearing test).** With
`ffmpeg-rpi` + repo mpv installed:
```
ffmpeg -v verbose -hwaccel drm -i 1080p-x265.mkv -f null -   # must NOT say "Unrecognized hwaccel"
mpv -v --hwdec=drm 1080p-x265.mkv 2>&1 | grep -i hwdec       # must report a hwdec in use, not "no support"
```
While it plays: `top` — mpv under ~15 % of one core is hardware; a core pinned
near 100 %+ is software and **the claim is false**. Record the verdict as the
`hwdec` flag in `state/config.json`; the scorer keys off it forever after.
- *Pass* → proceed on Arch.
- *Fail* → **flip the OS to Raspberry Pi OS Lite 64-bit (Bookworm — not
  Trixie, whose 6.18 kernel has a known HEVC decode regression)** and rerun 2a
  there; if it still fails, the box is declared software-only, the scorer's
  codec preference inverts to 1080p-x264-first, and the plan continues —
  smaller, but honestly.

**2b — the rest of the pipeline**, same session: 1080p x264 (software decode,
CPU %, zero dropped frames per mpv's stats), clean HDMI audio, IPC smoke test
over `socat` (pause, seek, `sub-add`), two-hour file with
`vcgencmd get_throttled` still `0x0`. Expected casualty: 4K x264 — the scorer
down-ranks 4K on this board anyway.

**2c — CEC census.** `cec-ctl --playback` to claim the address, then
`cec-ctl --monitor`, press four remote keys, paste what arrives into the event
log as the record. Zero keys arriving is a valid result — it selects the
declared phone-only fallback ([03-interfaces.md](03-interfaces.md)), it does
not block anything.

**Recorded results (2026-10-08):**
- *2a* — pass. 1080p 10-bit x265 hardware-decoded (`/dev/video19`, mpv
  `hwdec=drm`), ~7 % of one core, 0 dropped frames. Needed mpv built against
  `ffmpeg-rpi` ([02-stack.md](02-stack.md), register P4). Stays on Arch.
- *2c* — Samsung TV (CEC 1.3a, Anynet+), Pi on HDMI-A-2 → `/dev/cec1`, physical
  1.0.0.0. Arrives: up, down, left, right, select, back; holding a key sends
  repeated `USER_CONTROL_PRESSED` (≈ 25 per 2 s) → the scrub design fits.
  Media keys arrive too (second pass): play, pause, stop, rewind,
  fast-forward. Full-remote mapping is a milestone 5 comfort. The kernel exposes
  the keys as evdev `vc4-hdmi-1` (no root needed past `video`/`input`).
  Remote is in; phone-only fallback not needed.

**Felt:** a movie on the TV, started from a phone's SSH app — and every
hardware assumption in 02-stack now has a measured verdict attached.

## 3 · tvd v0 — play and remember
The one file, first half: serve the page, `loadfile` over the socket,
`observe_property` → `marks.json`, `/status`, `/ctl`, queue of next episodes,
resume. Library = whatever is copied onto the drive.
**Felt:** browse the library from the phone, tap, watch, stop, tap again
tomorrow — it resumes. The old play-agent is already fully replaced.

**Built (2026-10-08)** — code in [`pi/`](../../pi/) (`tvd.py`, `index.html`,
`tv`, `mpv/mpv.conf`, `systemd/`), shipped with `pi/deploy.sh` (3 s).
Verified on the board: resume (mark − 5 s), marks written on pause/seek/stop
and every 30 s, idempotent play, auto-next through an episode folder with
`finished` marks, mpv `SIGKILL` → systemd restart → tvd resumes at the mark,
tvd restart → playback untouched, volume survives mpv restarts, `/stream`
Range/206/416, `realpath` confinement, delete frees the file and its mark.
Pulled forward from milestone 5: the CEC remote (keys per the 2c census;
held ◀▶ scrub 10 → 30 → 60 s at ≤ 4 seeks/s; OK with nothing on resumes
Continue Watching #1; every press logged as `remote.key` for the full-remote
mapping later). Idle screen is black (`force-window`), not the console.
Memory: mpv ≈ 100 MB, tvd ≈ 25 MB, ~690 MB available.
Open: the evdev key codes are mapped from the kernel keymap but not yet
pressed for real; outbound CEC wake not yet watched on the TV.

## 4 · tvd v1 — find and fetch
Second half: Cinemeta shelves/search, stream-addon sources with the
capability-keyed scorer, in-process libtorrent (sequential, first/last pieces,
chosen file only, **fastresume persisted** — prove it: restart tvd mid-fetch
and watch it resume in seconds without re-hashing), playable-at-5 %,
completion hardlink into the library, `fetches.json`, the event log, the `tv`
CLI.
**Felt:** the whole evening on the Pi — search a film, pick a source, watching
it ninety seconds later while it still downloads. *This is the finish line for
the domain.*

**Built (2026-10-09).** tvd grew the find + fetch verbs (still one file, now
~1250 lines; libtorrent 2.1.2 from `libtorrent-rasterbar`):
- *find* — `/find`, `/discover` (popular / top-rated rows), `/title/{id}`
  (episodes + what we hold + marks), `/sources/{id}?s=&e=` ranked by the
  capability-keyed scorer (`hwdec` → HEVC first; 4K, DV, remux, AV1, cams and
  foreign dubs down-ranked, never hidden), numbered and saved to
  `last-sources.json`. Severance S2E3 → #1 is a 0.8 GB 1080p 10-bit x265 with
  558 seeders.
- *fetch* — two buttons per source: **Play** (`keep:false`: temporary, plays
  at ~5 %, deleted `stream_keep_hours` after it's watched to the end) and
  **Download** (`keep:true`: hardlinked into the library under the identity's
  name — `Movies/Name (Year).ext`, `Shows/Name/Season N/Name SxxEyy.ext`).
  `POST /fetch/{hash}/keep` turns a Play into a Download. Direct-URL sources
  (debrid, later yt-dlp) are play-only for now.
- The TV never reads a half-written file: mpv opens
  `/stream/{key}?wait=1`, which holds each read until its pieces land and sets
  deadlines on exactly those pieces; phones get `416 {"buffered"}` past the
  frontier. A rolling deadline on the next 8 pieces past the frontier stops one
  slow peer from freezing the buffer edge (without it: 5 % downloaded, buffer
  stuck at 0.2 %).
- Measured with Sintel (open movie, 129 MB): playable at 5 %, a headless mpv
  played 40 s of it mid-fetch with 80 s cached; a seek to 10:00 at 7 % landed
  after 52 s on a slow web-seed swarm; **tvd restarted mid-fetch resumed from
  fastresume in under a second, no re-hash**; completion hardlinked into
  `library/Downloads/` (same inode, link count 2); delete removes seed, data
  and library name.
- Network finding: the Pi had drifted onto *<home-wifi> 5G*, which from the TV spot
  gave 27 kB/s and 300 ms–4 s pings (the board's 5 GHz link, not tvd). Pinned
  to *<home-wifi> 2.4* (`AutoConnect=false` on the 5G profile): 2.9 MB/s, 4 ms.
  libtorrent capped at 50 connections, 300 kB/s upload, no UPnP.
- Open: a real Torrentio grab watched on the TV end-to-end (house rule: needs a
  person's pick); OpenSubtitles needs a key (milestone 5).

## 5 · Comforts
OpenSubtitles search + live attach; CEC remote mapping + TV wake/standby;
YouTube and Twitch through yt-dlp; direct-URL (debrid) downloads; Bluetooth
speaker output (JBL) as an audio-device switch; Spotify Connect (librespot) so
the box is the house's music player too; thumbnails; `tv.slice` cgroup caps;
migrate `watch.json` history and the media tree from the laptop (same key
scheme — Continue Watching survives the move).
**Felt:** the TV remote works, YouTube plays without a browser, and nothing
about the box needs thinking about.

**Built so far (2026-10-09).**
- *Links*: `POST /play {url}` / `tv play <url>` / a paste box on the page. yt-dlp
  2026.08 from upstream plus deno (YouTube extraction now needs a JS runtime).
  `ytdl-format` prefers H.264 ≤ 1080p with M4A audio: WebM/Opus audio from the
  client yt-dlp picks gave intermittent 403s inside mpv, while M4A passed 3/3.
  The A76 cores decode YouTube 1080p60 H.264 at ~258 fps (4× real time, ~80 %
  of one core). The real title arrives via `media-title` and names the mark.
- *Subtitles*: keyless addon, `per`/`eng` first, live `sub-add` checked over
  IPC; Enola Holmes 3 matched tt32278481 from its file name.
- *Sound*: PipeWire (+ WirePlumber, ~33 MB) between mpv/Spotify and the
  speakers; the HDMI sink was set to 100 % (PipeWire starts at 40 %).
  Bluetooth is on (BCM43455, public address set, alias "Pi TV"); pairing the
  JBL waits for someone to press its Bluetooth button.
- *Spotify Connect*: librespot 0.8 as `librespot.service` (alsa → pipewire),
  advertised over mDNS as "Pi TV" (checked from the laptop with avahi-browse).
  Needs Premium; sign-in happens from the phone app.
- Memory with everything idle: 459 MB available.
- *Thumbnails*: `GET /thumb/{key}` redirects to the catalog poster (identity
  from the grab, or the name match, remembered in `state/idents.json`), else a
  frame ~10 % in via ffmpeg, cached in `/media/tv/thumbs/`.
- *Find, like the laptop app*: every catalog of every manifest in
  `addons.catalogs` is a row (16: Cinemeta Popular/New/Featured × movies/series,
  plus Netflix, HBO Max, Disney+, Prime Video, Apple TV+), 40 posters each,
  lazy-loaded; ~3 s cold, 0.15 s warm; the phone paints the last rows instantly
  from localStorage. Genre chips (22) filter the Cinemeta rows.
- *Title page*: trailer on the TV (Cinemeta `trailerStreams` → yt-dlp).
  Untyped `/title/<id>` asks both movie and series (Cinemeta stubs a series id
  as a "movie").
- *Page*: library and Continue Watching as poster grids, poster in the
  now-playing card; installable to the phone's home screen (`/manifest.json`).
- *Remote*: the "Not Available" regression and its fix (see 03-interfaces.md, CEC).
- Provisioning captured in `scripts/provision.sh`.
- Open: hearing the PipeWire path on the TV (wired and confirmed only up to the
  HDMI sink), pairing the JBL, a first Spotify session, full remote mapping,
  migrating from the laptop.

## 6 · The agent moves in
`claude` on the Pi, `/media/tv/CLAUDE.md` written, night-shift cron, first
"put something on" served end-to-end by the agent.
**Felt:** the laptop goes back to being a laptop.

**Started (2026-10-09).** Claude Code 2.1.295 (linux-arm64) installed for
`alarm` at `~/.local/bin/claude`; `/media/tv/CLAUDE.md` is in place. The
official installer downloads the binary twice and the second fetch crawled at
~170 kB/s from GCS, so the first, complete download was placed by hand. Waiting
on: a person signing in once (`claude` over ssh), then the night-shift timer.

---

*Out of scope, on purpose:* Netflix/DRM on the Pi (the TV's own apps + CEC
input-switching do it better than a 600 MB Widevine browser ever would on this
board), multi-user anything, transcoding, dashboards. If a browser-on-TV mode
is ever truly missed, it's a `cage`+Chromium exclusive mode and a ≥2 GB board —
a separate decision for a separate day.
