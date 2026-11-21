# The TV box

You are on a Raspberry Pi 5 (1 GB) behind a Samsung TV. It does one thing:
*put something on*. The design lives in the laptop repo `web/tv/docs/pi/`;
this file is what you need on the box.

## See everything

```
tv status              # the whole world: session, continue, disk, health
tv events --since 1d   # what happened (append-only log)
cat /media/tv/state/*.json
journalctl -u tvd -u mpv -n 50
```

## The parts

| Part | Where | Notes |
|---|---|---|
| mpv | `mpv.service`, `/usr/local/bin/mpv`, config `/opt/tv/mpv/mpv.conf` | Idle player, black screen, IPC `/run/tv/mpv.sock`. **Built locally against `ffmpeg-rpi`** (repo mpv can't reach the HEVC decoder) |
| tvd | `tvd.service`, `/opt/tv/tvd.py` (one file, stdlib) | API on :7676 (loopback + LAN only), CEC remote, marks |
| page | `/opt/tv/index.html` | Phone remote at `http://<pi>:7676/`: tabs Home / Find / Library, a mini player on every view (tap → full player: seek, subtitle + audio chips, timing), Stremio-style show pages (Continue/Next button, episode thumbnails, ✓ watched). Library = `GET /shows` (shows grouped by folder with what's next, films); a library folder/film is matched to its catalog id once in the background (`state/library-ids.json`) so title pages see files that weren't grabbed here. `POST /mark/<key> {watched}`; `GET /tracks` |
| sound | PipeWire + WirePlumber (alarm's user session, lingering) | mpv and Spotify → TV HDMI or a Bluetooth speaker; `tv audio`, `tv bt scan` → `tv pair <mac>`, `wpctl status`. Bluetooth audio needs `~/.config/wireplumber/wireplumber.conf.d/80-headless-bluetooth.conf` (seat monitoring off) |
| Spotify | `librespot.service` | Spotify Connect device "Pi TV" (Premium); logs in from the phone |
| links/subs | yt-dlp + deno in `/usr/local/bin` | `tv play <url>`; `tv subs [lang]` → `tv subs get N` (keyless OpenSubtitles addon). Downloads live in `/media/tv/subs/<sha1(key)[:16]>/`; the subtitle choice (track/off + timing) is kept in the item's mark (`sub`, `sub_delay`, `sub_at`) and restored on every play (`Player._attach_subs`); an unset episode inherits the show's last choice; no track in the preferred language → the best match is downloaded and switched on, and the next episode's is fetched ahead (`config.json` `auto_subs: false` turns that off). Ranking: OpenSubtitles file hash, release group, source, fps, words. mpv prefers English (`slang`) |
| page links | `find_link`/`relay_*` in tvd, `/opt/tv/sniff.js` (Deno + `/usr/bin/chromium`, headless) | A pasted link that isn't a video file: yt-dlp first; if it can't, the page is opened in headless Chromium (own `systemd-run --user --scope`, 400 MB cap, ~45 s), Play pressed, and the first HLS/DASH/video request taken (`link.found` / `link.failed` events). mpv plays it via `/relay/<id>/…` (sends the page's Referer/Origin, rewrites playlists, cuts fake PNG headers off segments: `undisguise`). Nothing decrypted: DRM pages find nothing. 2026-10-21 an uncapped run filled RAM + zram and took the Pi down: Chromium had moved itself (via the session bus) into its own scope. Now: no bus for Chromium (`DBUS_SESSION_BUS_ADDRESS=disabled:`), scratch in `/media/tv/state/sniff` (a long TMPDIR path crashes Chromium: socket path limit), `MemoryMax=480M` + no swap, tvd's watchdog kills the scope under 150 MB free, needs 380 MB free to start, stops what's playing first when short. Measured on the Pi: 17 s, ~260 MB. A whole file (not HLS/DASH) goes straight to mpv with the page's Referer + User-Agent (`how: "file"`, `referrer=`/`user-agent=` loadfile options): the relay buffers pieces, not films. File-sharing sites (2026-10-23, `FILE_HOSTS`: bunkr*, filester): a file page's video is read from the page first (`page_media`: `<video>`/`<source>`/og:video/a video link, checked with a 1-byte request), else the browser (it also takes a response by its video/* type). An album page (any other page on those hosts) → `album_files` (its `/f/` `/v/` resp. `/d/` links, pictures/archives left out by name) → a playlist (`playlist()` of a url key = its album; `state/albums.json`, the last 30): auto-next, ▲/▼, a video that can't be found is skipped on auto-next; menu (5) → "This album" / "This folder" (`TvMenu.playlist_page`) lists them; bunkr/filester videos stay off Continue watching (passing files; their place shows on the album page); phone: Library → **Albums** (`GET /albums`, newest first, each video's place; `DELETE /albums?url=` takes one off) → `#album/<url>` page of every video (tap = play), and the player sheet links to it (`/status` session `album`). bunkr album items: the name and picture come *before* each link (`NAME_BEFORE`; after it is the next file's); an album saved by an older reader (`ALBUM_V`) is read again on the next `/albums`. bunkr file pages need no browser any more: `bunkr_media` reads `var jsCDN` + `var signUrl` from the page and asks signUrl?path= for {token, ex} like its own player (~1.5 s). What's on keeps playing while the next one is looked up; only the browser (other sites) still stops it when memory is short (`find_link(url, before_browser)`). bunkr: the browser waits for the real video (its first request is a `glb-apisign…/sign?path=…mp4` token, JSON: sniff.js matches only the path now), ~14 s. filester: no browser — `filester_media` asks `POST /v2/api/public/view {file_slug}` like its own player (30-min token). filester folders (2026-11-21: links are now `/f/<id>` = folder, `/d/<slug>` = file, on filester.gg and .me) are read by `filester_folder`: each file is a `div.file-item` with `data-type="videos"`, `data-name` and `onclick="…'/d/<slug>'"` (no links), thumbnail `/t/<uuid>`; long folders page with `?page=N` (its "Load all" button's `data-total`, at most 40). Video servers vary per file (`fsc1.cdn.cr`, `fsc3…`): one file answering 500 to everyone is filester's own fault. Links keep their own `ttl`; a file-host video that gives out mid-film (token expired) is looked up again and resumed (`link.renew`, once a minute at most). bunkrr.su's certificate chain is incomplete: a bunkr page that fails on it is read from `BUNKR_MIRROR` (bunkr.cr, same paths). Built without sample links: if a site changes its page, fix the link pattern in `FILE_HOSTS` |
| apps | `Apps` in tvd, `cage` + `seatd`, VacuumTube in `~/apps/vacuumtube-2.0.0/` (config `apps`) | Other programs on the screen (2026-10-26): YouTube = VacuumTube (YouTube's TV app + ad blocker; pinned, tested 1080p60 with 0.3 % dropped, ~400 MB while playing). mpv owns console 1 (`TTYPath=/dev/tty1`, graphics mode, no getty there, `NAutoVTs=0`), the app runs in cage on console 2 (transient unit `tv-app`, `MemoryMax=700M`; seatd binds it to the console showing when it starts), and `chvt` switches (< 0.1 s; each side lets go of the display when switched away). **mpv is stopped while an app has the screen** (2026-10-29: idle, it held ~225 MB RAM + ~275 MB swap from earlier films and the apps were killed for want of swap): `Apps._mpv_stop` *before* the switch to console 2 (stopping it as the app took the screen preceded a YouTube SIGTRAP crash, 2026-10-29), `_mpv_start` in `_to_tv` after the switch back (console 1 must be showing as mpv starts; waits for its IPC, ~1 s) — asked of systemd, so a tvd restarted meanwhile still brings it back. Menu → **Apps** → YouTube; 5 — or Back on its home/account screen (`location.hash` `#/`, read over the app's DevTools port 9222, loopback) — goes back to Pi TV, and so does **9**, the switch (both ways). The app stays behind **frozen** (`systemctl freeze tv-app` after the console switch — cage must let go of the screen first; 2026-10-26 a video that started after the pause played on under a film): no sound, CPU or network; thawed on return (~0.3 s each way). Closed after 30 min unused. **Hung-app safety** (2026-10-26: YouTube loading the next video filled RAM and all swap, the Pi thrashed — no remote, no ssh, no OOM kill — and only the power button helped): the app runs with `MemoryHigh` 150 MB under its `MemoryMax` (it swaps itself, not others) and `MemorySwapMax=700M` of ~970 (zram = RAM since 2026-10-29, `zram-tv.conf`, zstd ~2:1; `vm.swappiness=180`, `page-cluster=0` in `sysctl-tv.conf`: idle memory into zram early, rather than dropping program code that's re-read from the stick); tvd + tv.slice have `MemoryMin=100M` so the remote keeps working; `_watch` SIGKILLs it (`Apps.kill`, no lock) when PSI memory `full avg10` ≥ 25 %, swap < 40 MB free *with* RAM under 200 MB (swap alone ran low with 297 MB free while a site started, 2026-10-27), or under 100 MB available; 5 leaves and kills instead of freezing if the page doesn't answer DevTools; 5/9 pressed while a switch has been stuck > 1.5 s kills it; `vm.min_free_kbytes=16384` (`sysctl-tv.conf`; at ~4 MB the Wi-Fi driver couldn't allocate); YouTube capped at **720p** (the TV's panel; the output is 1080p): VacuumTube caps videos at what h5vcc reports, so its `app.asar` is patched in place (same length, offsets unchanged; original kept as `app.asar.orig`, redo after any update): `return config.unlock_resolution ? '7680x4320' : maxResolution;` → `return '1280x720';` padded with spaces (`--force-device-scale-factor=1.5` drew the page in a quarter of the screen under cage, 2026-10-26), plus VacuumTube's `low_memory_mode` (YouTube's `enable_memory_saving_mode`) in `~/.config/VacuumTube/config.json` (not in the repo); apps run with `LimitCORE=0` (a crash dump took 33 s and 178 MB); Apps → "Close YouTube" ends it (thaw, then stop: a frozen process never sees the signal). A film playing when an app opens is unloaded at its place and reloaded paused on return; anything played meanwhile (phone) brings Pi TV back. While an app is on screen tvd grabs the remote's input device (`EVIOCGRAB`: cage would read it too — OK arrives as KEY_OK, which browsers ignore) and types into the app through a uinput keyboard (`VKeyboard`; `/dev/uinput` for group input, `91-tv-uinput.rules`; made once at tvd's start and never replugged — cage misses a keyboard plugged in while its console is away, so a tvd restart with the app behind Pi TV ends the app): arrows, OK→Enter, Back→Esc, ▶/⏸→play/pause (⏸ alone does nothing there), ⏪/⏩ (YouTube's own seek bar); colour keys stay volume/mute/speaker, and tvd's OSD shows as a box drawn in the app's page (`Apps.toast`). A tvd restart (deploy) adopts a running app (`/run/tv/app`); deploy never starts mpv while console 2 is showing. `GET /apps`, `POST /apps/<id>`, `DELETE /apps` (end it); `/status` `app`, `app_running`. Memory: memory limits only apply since `cgroup_enable=memory` on the boot line (2026-10-26; the Pi's firmware adds `cgroup_disable=memory`); page cache counts, hence tv.slice `MemoryHigh=850M`, tvd `MemoryMax=600M` |
| WebApp | `pi/webapp/` (Electron), `Apps._web` | Any site as an app (2026-10-27): `~/apps/webapp` is a hard-linked copy of VacuumTube whose `resources/app` → `/opt/tv/webapp` (deploy.sh makes it once), so VacuumTube's Electron (Chrome 152, no Widevine: no DRM sites) runs one site full screen. Added only in the Pi's `config.json` `apps` (not the repo): `{"name": "Wikipedia", "memory_mb": 700, "web": "https://www.wikipedia.org/", "cmd": ["/home/alarm/apps/webapp/vacuumtube", "--ozone-platform=wayland", "--start-url=https://www.wikipedia.org/", "--name=wiki", "--block=ads.example"]}` (`--name`: its own profile `~/.config/webapp-<name>`; `--allow`: domains it may navigate to, default the start URL's; `--block`: hosts whose requests are dropped). `--zoom` (default 1.5: lays out like the TV's 1280), `--ua=mobile` (a site's phone version: lighter, big tiles; Pornhub uses it). Pop-ups and notification/location asks denied, top-level navigation off its domains refused, Chromium spatial navigation (arrows move between links) with a pale-yellow focus ring. **OK = a real mouse click** at the focused element's centre (`before-input-event` → `sendInputEvent`; mobile players ignore Enter and scripted clicks), Enter kept in text fields. **Autoplay**: a page other than the start page whose main video (≥ half the width) sits paused gets its centre clicked, re-checked every 2 s up to 8 times. Reopens on its last page (`last-url`). **Ad blocking**: `@ghostery/adblocker-electron` 2.20.1 (pinned; `node_modules` is rsynced, not committed — `npm install --omit=peer` in `pi/webapp/` first, or deploy ships none) with its prebuilt ads+tracking engine (EasyList/EasyPrivacy/uBlock filters, cosmetic + scriptlets + redirect media), cached in `~/.config/webapp-adblock.bin`, refreshed weekly. 2026-10-27: a domain list alone left Pornhub's pre-roll ad (adtng.com) failed and the video loading for ever. **D (blue)** on a website = its video full screen (and back); elsewhere blue stays the speaker switch. Footprint ~380 MB + ~150 MB swap. The remote (`_web`, over DevTools with `userGesture`): ▶/⏸ plays/pauses the biggest video and makes it full screen; in full screen OK toggles and ◀ ▶ seek 10 s; ⏪/⏩ 30 s; Back leaves full screen, then `history.back()`, and on the `web` home page goes back to Pi TV. Headless test runs crash (no GPU) — test on the TV |
| Web (home, bookmarks) | `pi/webapp/home/`, `webapp://` in main.js | Apps → **Web** (2026-10-27, asked; replaced a per-site "Pornhub" app): WebApp opens on its own home page `webapp://home/` (a privileged scheme served by main.js): a search bar (on-screen keyboard; an address goes there, anything else is a Google search; the remote's digits type), **Bookmarks** (★ removes) and **Recent sites** (one per site, its last page; ☆ bookmarks it). Data in the profile `~/.config/webapp-web/` (`bookmarks.json`, `recent.json`; the Pi's own, not the repo). Every site gets its **mobile** version at 1.5× (`siteConf`: `sites/<domain>.json` `{ua, zoom}` overrides; user agent set per page in `onBeforeSendHeaders`, the one webRequest hook Ghostery leaves free). New windows denied; a same-site new-tab link opens in place. Back: the page's own `window.__tvBack()` first (the keyboard closes), then full screen, then `history.back()`, and on the home page back to Pi TV |
| WebApp keyboard, site scripts | `pi/webapp/keyboard.js`, `pi/webapp/sites/` | **Typing on any site** (2026-10-27): OK on a text field — or a click that leaves one focused — opens an on-screen keyboard (shadow DOM, injected into every page); keys go straight into the field (native value setter + `input` event, so suggestions follow), the remote's digits type, Done = a real Enter (`__tv:enter` → `sendInputEvent`), Back closes it (`window.__tvBack`). It owns the arrows while open (window capture listener). **Site scripts**: `sites/<domain>.css/.js/.json`, the .js after `sites/_tv.js` (`tv.hide`, `tv.each`, `tv.onPage`, `tv.focusFirst`, `tv.nav(main, chrome)`: the arrows move only between those stops, nearest in that direction; a fixed pop-up over the page's middle → only its buttons; a page with no main stops → every visible button/link; visible search boxes are always stops). Pornhub (`sites/pornhub.com.*`): ads/fluff hidden, every video list a 4-across grid (clearfix pseudo-elements hidden: they took a cell), one stop per tile (title links and hover previews removed), under the player its title, uploader, performers and tags; its header search button never binds, so the script opens `#searchSection` itself. Testing from ssh: a uinput keyboard like tvd's types into cage (`VKeyboard` from tvd.py), DevTools on :9222 reads the page |
| CLI | `tv` → `/opt/tv/tv` | Every command prints JSON; `tv help` |
| fetch | in tvd (libtorrent), data in `/media/tv/fetch/<hash>/` | `tv find` → `tv sources` → `tv grab N` / `tv stream N`; `tv fetches`; finished Downloads are hardlinked into the library. UPnP/NAT-PMP on (2026-10-21; the router maps TCP/6881 by NAT-PMP, `fetch.port_mapped`; `config.json` `port_forwarding: false` turns it off), 16 public trackers added to every torrent; no seeding (2026-10-25, asked: `seed_ratio: 0` → a download leaves the session as soon as its files are done, `Fetcher._retire`; uploads capped at `upload_kbps: 10` while downloading; a finished download that's asked for more episodes or its season comes back via `Fetcher._reopen`, which keeps its folder and lets libtorrent re-check it); a fetch under 30 kB/s for 10 min is `stalled` (phone: "Find another source" → the title's season packs; TV Downloads: "stuck"). No debrid service (paid; declined for now). A season download can leave episodes out: `POST /fetch/<hash>/skip {episode, skip}` (file `skip` flag → priority 0, out of the library; `Fetcher.wanted()`); phone Downloads → "Episodes…", TV menu → Downloads → the season. A season picked whose torrent is already here for single episodes turns that fetch into the season (`Fetcher._to_season`, 2026-10-25; before, it did nothing while the TV said "Downloading"); one that has finished seeding says so instead of re-adding. A seeding fetch whose files are all here stops seeding on a `file_error_alert` (`Fetcher._retire`, `fetch.seed_stopped`; 2026-10-25: Rick and Morty S03E05 failed 1300 times in 2 weeks reading the unwanted E04's share of a boundary piece from the `.parts` file) |
| media | `/media/tv/library/` | Keys are `file:<path relative to library>`; a still-fetching item has its future library key and streams through `/stream/<key>?wait=1` |
| plug-in disks | `/media/tv/disks/<label>/`, udev `90-tv-disks.rules` → `/opt/tv/disk-mount` | Any USB disk's filesystems (not the Pi's own stick, nothing under 1 GB) are mounted **read-write** (since 2026-10-22; was read-only) via `systemd-mount` (bound to the device: pulled out = gone) and become that disk's own library while plugged in. Phone: ⏏ Eject on the drive's heading (`POST /disk/<label>/eject` → `sudo disk-mount eject <label>`: stops playback from it, unmounts every partition of that drive, detaches it), Delete on its files, "Move to <drive>" / "Move season N to <drive>" for files on the Pi (`POST /move {keys, disk}`, `Mover`: copy to `<drive>/Pi TV/<library path>.part`, fsync, re-read + sha256 compare, then the original is deleted; marks and subs follow; progress in `/status` `moves`, cancel `DELETE /move/<id>`). Keys and lists: keys `file:@<label>/<path>` (marks and subs come back with the disk), scanned once in the background (`Disks` in tvd; `disk.added`/`disk.removed` events; skips dot/`$` dirs, OS folders, files under 20 MB). Shows on a disk are grouped by the name in the file (`disk_show_name`), not by folder. Phone Library: one 💽 section per disk; `GET /shows` → `disks` |
| state | `/media/tv/state/` | `marks.json`, `session.json`, `config.json` (addons, seeding caps), `fetches.json`, `last-sources.json`, `resume/*.fastresume`, `events.ndjson` |

## House rules

- Never turn the TV on or switch its input unless a person asked: test with
  `tv play --no-wake …` and keep the volume where you found it.
- Don't move the household's place in a movie; if a test does, put it back
  (`POST /play {key, start, wake:false}` → stop).
- Deletes only through `tv rm` (confined to the library). No torrent grabs
  without a person's explicit pick, recorded in the event's `why`.
- Packages: the sync DB was refreshed 2026-10-21 to install chromium (34 new packages,
  nothing upgraded), so the next install must be a full `pacman -Syu`, never `-S` alone.
  Last full `-Syu`: 2026-10-26 (78 packages, `cage` for apps), via `/tmp/pacman-dk.conf`.
  mirror.archlinuxarm.org redirects to a 13 kB/s US mirror from here; dk.mirror.archlinuxarm.org
  does ~1.5 MB/s (`pacman --config /tmp/pacman-dk.conf` was how).
- Pinned on purpose (`IgnorePkg`): `linux-rpi`, `ffmpeg-rpi`. Upgrading
  either means re-running the hwdec probe, and for `ffmpeg-rpi` rebuilding mpv
  (`web/tv/docs/pi/scripts/build-mpv.sh`).

## Facts of this box

- State files are crash-proof (2026-10-22: a power cut left marks.json/idents.json as zeros and
  tvd crash-looped, the remote dead): `write_durable` fsyncs the file and the folder and keeps
  `.bak`; `read_json` takes the newest readable copy and moves a bad one to `state/broken/`
  (`state.unreadable` event). Unplugging the T7 while it was being read took the Pi down
  (12:46 that day): a power dip, most likely — eject first once drives are writable.
  Never `grep` a raw block device: no newlines, grep held 740 MB and was OOM-killed.
- Boots from a USB stick (Lexar 128 GB, blue USB 3 port), no SD card: 512 MB FAT
  `/boot` (label TVBOOT) + **F2FS** root (label tvroot) holding system and media
  on one filesystem (Downloads are hardlinked into the library). Kernel is
  `linux-rpi` (4K pages): F2FS blocks must match the page size, so
  `linux-rpi-16k` cannot mount this root. Installed 2026-10-10 after the SD
  card broke. A system snapshot (no films) lives on the laptop: `.pi-image/backup-pi.sh`
  takes one, `.pi-image/restore-stick.sh` writes it to a new stick.
- HDMI: TV on HDMI-A-2 → display `/dev/dri/card1`, audio `hdmi:CARD=vc4hdmi1`,
  CEC `/dev/cec0` on `linux-rpi` (was cec1 on the 16k kernel; tvd finds it) (physical address 1.0.0.0). TV only offers stereo.
- Hardware HEVC decode works (`hwdec=drm`, ~7 % of one core for 1080p 10-bit).
  H.264 is software-decoded.
- Remote keys that reach the Pi: arrows, OK, back, play, pause, stop, rewind,
  fast-forward. Every press is logged as `remote.key` in the event log.
  Keys only come while the TV considers us the *active source*; tvd started while the TV was off finds no adapter and keeps looking (`cec.found_late`); if another device
  claims the screen (`cec.on_screen active:false`), keys stop until the TV's source is re-picked
  or the phone's "Reconnect remote" (`POST /cec/claim`) is tapped (2026-10-13: 3 days without
  keys). Every received CEC message is logged as `cec.rx` to learn what this TV sends at power-on; if the TV says
  "Not Available", check `tv events --event cec.` and the follower (Cec._follow).
  Don't run `cec-ctl --playback …` by hand: re-registering makes the TV drop us.
- The TV keeps volume/mute/channel for itself. What reaches us and what it does:
  arrows seek / prev-next episode, OK & play & pause toggle, back & stop stop;
  green/yellow = speaker volume −/+ (PipeWire sink: the JBL's own volume when
  connected), red = mute, blue = TV ↔ Bluetooth speaker. Numbers never move you
  somewhere you can't come back from: playing → 0 back to where I was (toggles),
  1 subtitles, 2 audio language (never off), 3 info, 4/6 subtitles earlier/later, 5 menu (its Subtitles page: ◀ ▶ timing); blank screen → 5 opens
  the menu (2026-10-23), any other number shows Continue Watching, a number while that list is up plays it.
- ⏪/⏩ (2026-10-23): 1 min a press, doubling while pressed again within 2.5 s (2, 4, 8, max
  10 min), held = 10 min steps ~2/s (`Cec._big_seek`); ◀ ▶ stay 10 s (30/60 s when held).
- ◀ ▶ always seek 10 s. (2026-10-23 → 10-26 a tap jumped to the next/previous subtitle line; removed on request.)
- Continue watching: ■ Stop on the menu's Continue watching page takes the selected one off
  the list (`Player.hide_continue`, `state/continue-hidden.json`: key → its updatedAt then);
  its place is kept, and it's back once watched again. Elsewhere ■ still stops.
- Shortcuts (2026-10-23): blank screen ▶ = Browse (Popular & new), ◀ = Search; while playing
  7 = Browse, 8 = Search — each opens inside the menu, so Back is the main menu. 9 switches
  between Pi TV and the app (YouTube), both ways, blank screen or playing (2026-10-26, asked; it was Library).
  The menu shows the key that applies on the right of each row; 3 (info) lists them; after
  playback stops or ends the black screen shows a 20 s hint line (`Player._idle_hint`).
- Episodes from the remote: ▲/▼ while playing = volume (2026-10-26, asked: they were previous/next
  episode, which confused), 3 shows what's next, 5 → **Episodes** (first item) lists the show's episodes
  under season headings (✓ watched, time left, ▶ playing; catalog titles when known).
  Its second item "⬇ Every season & episode…" (2026-10-23, `TvMenu.all_seasons`) opens the
  show's catalog page (matched via `lib_id`; no match yet → a search for its name): seasons
  say "N of M here", a season lists what's on the TV / a disk / downloading, the rest get
  sources, and "⬇ Whole season N…" gets packs.
  Episode order is the show's (`show_episodes`, by show_dir), not the folder's. What's
  "next" ignores an episode opened for under 30 s (2026-10-14: 4 s of S01E04 offered S01E05).
- Folders play as playlists (`playlist()`): a video that isn't an episode queues the rest of
  its folder in path order (auto-next at the end, 5 → This folder, 3 says what's next). Not the Pi's own
  `Movies` (`FILM_FOLDERS`: unrelated downloaded films).
- ■ Stop on a film or episode in the TV menu (Library, Episodes; 2026-10-25 — this TV sends no
  key-hold, so hold-OK never fired): its options — Play/Resume, Start over, Watched, Skip (a
  downloading season's episode), Delete… ("No, keep it" preselected). On Continue watching ■
  takes it off the list instead. Outside these lists ■ stops as ever.
  Deletes go through `delete_item()` (also `DELETE /item/<key>`); plug-in disks are read-only.
- Browse on the TV (menu → "Browse — popular films & series" / "Browse by genre"):
  Stremio-style rows of posters from the same catalogs as the phone (`CATALOG.discover`),
  ◀▶ along a row, ▲▼ rows, OK → the title's seasons/sources. Posters: fetched by
  `PosterFetcher`, ffmpeg → raw BGRA 240×360 (2 rows × 7) in `state/posters/`, shown with mpv
  `overlay-add` ids 1–14 (drawn above the menu's ASS layer); cleared on any other screen.
  Rows are kept in `state/browse*.json`: Browse opens at once from them and refreshes in
  the background after an hour; `warm_browse` fetches rows + first posters at start, every 6 h.
- TV menu (remote only, `TvMenu` in tvd): ↑/↓ on the blank screen; while playing 5, or hold OK ~2 s. Five items (2026-10-22), plus Episodes/Subtitles/Audio while something plays: Continue watching (+ "Pick another episode…"), Search (keyboard → sources →
  Play/Download; a season's first item "⬇ Whole season N…" lists season packs), Browse (Popular & new · By genre), Library (⬇ Downloads on top while any; the Pi's own, then each disk: shows → episode list, films by path under folder headings), Settings (Wi-Fi: scan, join with a password · Sound · Restart ·
  Shut down; the box's vitals as the page's note — the TV box page went 2026-10-23). Drawn with mpv `osd-overlay` id 61. The keyboard is one
  10-column grid (`kb_rows`: letters 1 column, the bottom keys 2), so ▲▼ keep the column; on every keyboard (TV menu, Web's home, the one over websites) the media keys type (2026-10-29, asked — Back used to delete, a press per letter to leave): ⏪ delete (held: on), ⏩ space, ■ clear, ▶/⏸ Done, and **Back always leaves** (`KB_MEDIA`; web pages get them first via `window.__tvKbKey`); the hint line says so with ◀◀ ▶▶ (the menu font has no ⏪⏩);
  Search shows live results to the right (▶ off the right edge goes into them). Hold Back 3 s
  anywhere = shut-down prompt; the phone page has ⏻ too.
- Wi-Fi only: iwd joins **<home-wifi> (2.4 GHz)** / <backup-wifi> and does DHCP itself.
  <home-wifi> 5G is known but `AutoConnect=false`: from behind the TV it ran at
  27 kB/s with 300 ms+ pings; <home-wifi> 2.4 does 2.9 MB/s at 4 ms (2026-10-09)
  (systemd-networkd's DHCP took 10+ min on this Wi-Fi — don't move it back).
  Power save disabled. Journal is persistent, capped at 32 MB. Wi-Fi country DE (2026-10-25:
  `cfg80211.ieee80211_regdom=DE` on the boot line + `/etc/conf.d/wireless-regdom`; it was unset, the world domain).
  The unplugged ethernet is `RequiredForOnline=no`, else networkd stays
  "offline" and timesyncd never sets the clock (no RTC battery).
  Each network file sends the hostname over DHCP, so the router serves
  `tv.lan` / `tv`; mDNS gives `tv.local`. Phone page: http://tv.lan:7676
- Deploys come from the laptop: `web/tv/pi/deploy.sh` (overwrites `/opt/tv`). It restarts tvd only when tvd changed,
  and mpv only when an mpv file changed *and* nothing is playing or paused.
- "Shut down when downloads finish" (phone ⏻ sheet, `POST /power {action:"after-downloads", on}`,
  `AutoOff` in tvd): waits for every download, for playback (a pause counts for 20 min),
  then a 60 s warning on the TV; any remote key cancels. State in `/status` `auto_off`.
