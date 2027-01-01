# Pi TV

A Raspberry Pi 5 behind the living-room TV that does one thing: *put something on*. This file
describes all of it: what it is for, how it is built, how each part works and why it is built that way.

Where to look for what:

| File | For |
|---|---|
| this file | the whole system, from the idea to the details |
| [`pi/CLAUDE.md`](pi/CLAUDE.md) | the operating notes that live on the box itself (`/opt/tv/CLAUDE.md`): exact facts, house rules, quirks |
| [`docs/pi/`](docs/pi/README.md) | the design documents: domain, stack, interfaces, the agent as operator |
| `pi/` | the code, exactly as it runs on the box |

The rest of this repository (`docker-compose.yml`, `catalog/`, `scripts/`, `v2/`) is a separate media
stack for a laptop. The Pi uses none of it.

**Contents**

1. [Purpose](#1-purpose)
2. [The system at a glance](#2-the-system-at-a-glance)
3. [Hardware](#3-hardware)
4. [The operating system](#4-the-operating-system)
5. [From power-on to the menu](#5-from-power-on-to-the-menu)
6. [tvd, the program in the middle](#6-tvd-the-program-in-the-middle)
7. [mpv and the picture](#7-mpv-and-the-picture)
8. [Sound](#8-sound)
9. [The TV remote (HDMI-CEC)](#9-the-tv-remote-hdmi-cec)
10. [The TV menu](#10-the-tv-menu)
11. [The phone page](#11-the-phone-page)
12. [Finding something to watch](#12-finding-something-to-watch)
13. [Downloads](#13-downloads)
14. [Playing and remembering](#14-playing-and-remembering)
15. [Subtitles](#15-subtitles)
16. [Links, albums and streams](#16-links-albums-and-streams)
17. [Apps: YouTube and Web](#17-apps-youtube-and-web)
18. [Plug-in disks](#18-plug-in-disks)
19. [The same TV on a computer](#19-the-same-tv-on-a-computer)
20. [Network](#20-network)
21. [Data on disk](#21-data-on-disk)
22. [The HTTP API](#22-the-http-api)
23. [The command line](#23-the-command-line)
24. [Memory, overload and failures](#24-memory-overload-and-failures)
25. [Security](#25-security)
26. [Deploying and testing](#26-deploying-and-testing)
27. [Working on the box: house rules](#27-working-on-the-box-house-rules)
28. [Known limits and open points](#28-known-limits-and-open-points)
29. [Glossary](#29-glossary)

---

## 1. Purpose

A television is a place where you say "put something on" and something good comes on. There is one
household, one TV and one screen of state. The system has four verbs, and anything that is none of them
is not built:

- **find**: what is there? Search and browse titles, and list the sources of one.
- **fetch**: get it, front first, so that watching starts long before the download ends.
- **play**: on the TV, now.
- **remember**: where was I? On every screen, the same answer.

What follows from that:

- **It is an appliance.** It starts by itself, recovers by itself and is controlled from the sofa: with the
  TV's own remote, or with a phone. Nobody has to log in anywhere.
- **It is small.** The board has 1 GB of RAM. One player, one program, a folder of plain files. No
  database, no containers, no desktop, no build step.
- **Nothing happens unasked.** No torrent is fetched without a person's explicit pick. The TV is not
  switched on or over unless a person asked for it.
- **It never loses your place**, and it does not lose data when the power goes.
- **It can be read.** All state is small JSON files, one request returns the whole world, and every
  event is logged. A person or an AI agent can see what is going on in a minute, and repair it.
- **The stick is the TV.** The system, the films, the downloads and the places in them are on one USB
  stick. Put it in a computer and the same TV runs there; put it back and it goes on.
- **It is fast to use.** Pages are drawn from what is known and completed afterwards; the start is
  tuned from the firmware up.

## 2. The system at a glance

```
   phone / laptop browser              TV remote                      ssh / an agent
          │ HTTP :80                       │ HDMI-CEC                      │ `tv …` (JSON)
          ▼                                ▼                               ▼
 ┌─────────────────────────────────────────────────────────────────────────────────────┐
 │ tvd  — one Python program, standard library + libtorrent                             │
 │  server, api · Player · Catalog · Fetcher · Cec · TvMenu · Apps · Disks · Mover      │
 └───┬──────────────┬───────────────┬───────────────┬────────────────┬─────────────────┘
     │ JSON IPC     │ libtorrent    │ HTTPS         │ systemd, chvt  │ JSON files
     ▼              ▼               ▼               ▼                ▼
   mpv ──► HDMI   peers       Cinemeta,          cage + VacuumTube  /media/tv/state
     │  (DRM/KMS)             Torrentio,         (YouTube, Web)     /media/tv/library
     ▼                        OpenSubtitles                         /media/tv/fetch, subs …
  PipeWire ──► TV (HDMI) or a Bluetooth speaker
     ▲
  librespot (Spotify Connect: "Pi TV")
```

| Part | What it does | Runs as |
|---|---|---|
| **mpv** | the player: owns the screen, decodes, draws subtitles and the menu | `mpv.service` |
| **tvd** | everything else: API, page, remote, menu, downloads, memory of what was watched | `tvd.service`, with its ports in `tvd.socket` |
| **PipeWire + WirePlumber** | mixes and routes sound | user session of `alarm` |
| **librespot** | makes the box a Spotify Connect speaker | `librespot.service` |
| **cage + seatd** | a one-window display server for apps, only while one is open | unit `tv-app` |
| **iwd** | Wi-Fi, with its own DHCP | `iwd.service` |
| **the page** | the phone remote, one static HTML file | served by tvd |

Two decisions carry most of the design:

- **mpv and tvd are separate services.** Either can restart alone. A new tvd version does not stop a film,
  and a restarted mpv gets its film back from tvd, at its place.
- **mpv draws straight to the screen** (DRM/KMS). There is no desktop, X or Wayland under it. That saves
  memory, and nothing else can appear on the TV.

## 3. Hardware

- **Raspberry Pi 5, 1 GB.** Four Cortex-A76 cores at 2.4 GHz.
- **One USB 3 stick** (Lexar, 128 GB) in a blue port. There is no SD card; the Pi boots from the stick.
- **A Samsung TV on HDMI**, on either port of the Pi:

  | Port | Sound card | CEC device |
  |---|---|---|
  | HDMI-A-1 (next to the power plug) | `vc4hdmi0` | `/dev/cec0` |
  | HDMI-A-2 | `vc4hdmi1` | `/dev/cec1` |

  The display device is `/dev/dri/card1` for both (`card0` is the 3D unit). tvd and PipeWire find the port.
- Optional: a Bluetooth speaker (JBL), plug-in USB disks.

Facts of this hardware that shape the software:

- The Pi 5 decodes **only HEVC (H.265)** in hardware: about 7 % of one core for 1080p. H.264 is decoded by
  the processor, which is fine at 1080p. 4K is avoided. The ranking of sources prefers HEVC for that reason.
- The hardware decoder needs a patched FFmpeg (`ffmpeg-rpi`), and memory reserved for it
  (`cma-320` in `config.txt`).
- The stick reads 170 MB/s in large pieces, but each small read takes 1 ms. A start is thousands of small
  reads, so the start is organised around that (section 5).
- A Pi has no clock battery. The time is wrong until the network gives it.
- A loose power plug is a power cut. All state files are written so that they survive one.

## 4. The operating system

Arch Linux ARM (64-bit), kernel `linux-rpi` with 4 kB pages. F2FS needs its block size to be the page
size, so the 16k kernel cannot mount this stick.

**The stick has two partitions:**

| Partition | Label | Type | Holds |
|---|---|---|---|
| 1, 512 MB | `TVBOOT` | FAT | firmware files, kernel, `config.txt`, `cmdline.txt` → `/boot` |
| 2, the rest | `tvroot` | F2FS | the system **and** the films → `/` |

System and films share one filesystem on purpose: a finished download is *hard-linked* into the
library. It has two names and takes its space once.

**Pinned packages** (`IgnorePkg`): `linux-rpi` and `ffmpeg-rpi`. An upgrade of either means testing hardware
decoding again, and rebuilding mpv for `ffmpeg-rpi` ([`docs/pi/scripts/build-mpv.sh`](docs/pi/scripts/build-mpv.sh)):
the packaged mpv links another FFmpeg and cannot reach the decoder. Installing a package is always a
full `pacman -Syu`.

**What tvd's user may do.** Everything runs as `alarm`, in the groups for video, sound, input and seat.
tvd uses `sudo` without a password for the few root jobs: restart mpv, re-read the TV, switch consoles,
mount disks, power.

**System settings** (`pi/systemd/`, installed by `deploy.sh`):

| File | Does |
|---|---|
| `mpv.service`, `tvd.service`, `librespot.service` | the services |
| `tvd.socket` | the ports of the phone page, open before tvd is (section 11) |
| `tv-wifi.conf` | two switches of the Wi-Fi driver, for a quick connection (section 20) |
| `iwd.conf` | the settings of `iwd`: it does DHCP, and tries a failed Wi-Fi again after 2 s (section 20) |
| `tv.slice` | their common memory limits (section 24) |
| `92-tv-stick.rules`, `tv-stick-check.service` | the fast start (section 5) |
| `90-tv-disks.rules` | mounts plug-in disks (section 18) |
| `91-tv-uinput.rules`, `tv-modules.conf` | tvd's virtual keyboard for apps |
| `sysctl-tv.conf`, `zram-tv.conf` | memory reserve; compressed swap in RAM |
| `logind-tv.conf` | no login prompts on other consoles |
| `tv.tmpfiles` | makes `/run/tv` for mpv's socket |

[`docs/pi/scripts/provision.sh`](docs/pi/scripts/provision.sh) sets up a fresh system: packages, groups, sound, Bluetooth, Wi-Fi.

## 5. From power-on to the menu

The aim is the shortest time until the remote and the phone page work. Measured on this box:

| Step | Done after |
|---|---|
| Firmware, before it reads the stick | 6.3 s |
| Firmware hands over to Linux | 8.9 s |
| *Linux starts to count here* | *0 s* |
| The stick is mounted | 1.9 s |
| systemd runs | 3 to 4.5 s |
| The ports of the phone page are open | 6.3 s |
| mpv runs | 6.6 s |
| Wi-Fi connected | 8.4 s |
| **tvd answers: remote, menu and phone page work** | **8.7 s** |
| Sound system ready, downloads loaded | 12 s |

That is 18 s after the power is connected. A phone that asks between 8.4 and 8.7 s waits for its answer and gets no error.

### How the time is saved

The limit is the stick, not the processor. tvd's own work at its start is 0.15 s; the rest is waiting for
small reads, and every other program that reads at the same moment makes that longer. A start is about 5,500 reads.

1. **Small read-ahead.** `92-tv-stick.rules` sets it to 128 kB. The kernel picks 2 MB for this stick, and then
   each small read brings up to 2 MB along. With 128 kB, tvd and mpv read half as much and start 1.5 to 2 s earlier.
2. **No start system (initramfs).** The drivers for the stick and for F2FS are built into the kernel, so it
   mounts the stick itself. `config.txt` names no initramfs, and `cmdline.txt` finds the stick by partition
   number (`root=PARTUUID=…`), because labels need an initramfs.
3. **No waiting for the stick.** `usb-storage.delay_use=0` removes the kernel's pause of one second.
4. **Quiet.** No serial console and few messages (`quiet loglevel=3`). Each line on a serial console holds the kernel up.
5. **Order.** tvd is `Type=notify`: it reports when it answers. Bluetooth, Spotify and the user session with
   PipeWire start only then (`Before=` in `tvd.service`).
6. **Nothing waits that need not.** tvd answers first, and loads libtorrent and the downloads afterwards, in the background. It waits for
   no network: systemd opens its ports, and the kernel reports a new address.
7. **Quick Wi-Fi.** Connected 1.5 s after the search begins (section 20).

What does not help here, measured: reading all needed files in one go before (it holds up everything else), a compressed kernel (unpacking
takes what loading saves), writing the log to the stick later, and setting the read-ahead before systemd starts (0.2 s).

### If the stick has an error

A mounted stick cannot be checked, and without an initramfs it is mounted from the beginning. So there are two ways
to start:

| | Normal start | Repair start |
|---|---|---|
| Firmware reads | `config.txt` | `tryboot.txt` |
| Kernel line | `cmdline.txt` (`root=PARTUUID=…`) | `cmdline-repair.txt` (`root=LABEL=tvroot … fsck.repair=preen`) |
| Initramfs | none | `initramfs-linux.img`: checks the stick, then mounts it |

F2FS notes an error in its checkpoint. `tv-stick-check.service` looks at those flags
(`/sys/fs/f2fs/<dev>/stat/cp_status`: `0x8` error, `0x10` needs a check) at each normal start. If one is set, it
restarts once with `reboot "0 tryboot"`. The firmware uses `tryboot.txt` for that one start only, so the next start is
normal again. With `preen`, the check reads the whole stick (70 s with 77 GB on it) only if there is an error.

By hand: `sudo systemctl reboot --reboot-argument="0 tryboot"`.

> A copy of the system on another stick has another `PARTUUID`. Put the new one (`lsblk -no PARTUUID`) in `/boot/cmdline.txt`,
> or the Pi cannot find its system.

### The firmware

The Pi keeps its firmware settings in a chip on the board, not on the stick:

```
BOOT_UART=1                  its log goes over the slow serial line
BOOT_ORDER=0xf461            tries SD card, then NVMe, then USB
NET_INSTALL_AT_POWER_ON=0    no offer of a network installation each time the power is connected (it takes 5.7 s)
```

Any stick, SD card or NVMe disk with a system on it starts: that is `BOOT_ORDER`. The SD card stays first, as it is the way to
repair the chip. The network installation is still there if nothing is found to start from.

To change a setting: read the chip (`/dev/spidev10.0`), change the copy with `rpi-eeprom-config` from Raspberry Pi's `rpi-eeprom`
repository, make the checksum file with `rpi-eeprom-digest`, put both as `pieeprom.upd` and `pieeprom.sig` in `/boot`, and restart. The firmware
writes it by itself. Then remove the two files. A copy of the chip is on the laptop: `~/.local/share/pi-tv/pi-firmware-chip-backup.bin`.

The firmware's own log is in memory, at the address in `/proc/device-tree/chosen/log`, with a time in microseconds before each line.

### When the TV comes on later than the Pi

mpv takes the size of the TV only at its start, and PipeWire looks for the TV's sound only at its start. A TV that is off
gives neither. `watch_screen` in tvd therefore looks every second until the first picture, then every 5 s:

- It has the kernel read the TV's data (EDID) again when that is missing or new.
- No sound output for the TV: it restarts WirePlumber, waits for the output, and turns the sound track of a film that is on back on.
- mpv is at another size than the TV prefers: it restarts mpv, once per TV and size. A film comes back at its place.
- The first picture on a TV comes with a line of help for 60 s, above the QR code of the black screen (section 11).

## 6. tvd, the program in the middle

`pi/tvd/` is a Python package. It needs only the standard library, plus the libtorrent module. Installing is copying, and an agent can read one
subject at a time and change it in place.

The modules are in layers. Each one imports only from those above it in this table:

| Module | Job |
|---|---|
| `base` | paths, state files, the log, settings; `box` and `live` (below) |
| `text`, `keys` | names, times, languages; key codes |
| `network`, `system` | internet, Wi-Fi, who may talk to tvd; memory, power, `AutoOff` |
| `hotspot` | the Pi's own Wi-Fi, where it knows no other (section 20) |
| `disks`, `links`, `library` | plug-in disks; links to videos on web pages; what is here, by show and film |
| `titles`, `catalog`, `subs` | which title a file is; titles and sources from Stremio addons; subtitles |
| `later` | the watchlist, new episodes |
| `files`, `fetcher` | move and delete; the torrent session |
| `sound`, `player` | speakers and volume; play, remember, recover, and the connection to mpv's socket |
| `qr`, `posters`, `menu`, `apps` | the QR codes and the idle screen; the menu on the TV and its pictures; YouTube and Web |
| `screen`, `cec` | the picture follows the TV; the TV remote, and the TV's power and input |
| `server`, `stream`, `api` | HTTP itself; a film over HTTP; every route, as a small function |
| `main` | puts it together: `assemble()` makes the parts, then the page answers, then the rest starts |

- **`box`** holds the parts that run (`box.player`, `box.fetcher`, `box.menu`, …). A part finds another one there. A part that is not there is `None`:
  the downloads for the first seconds, the menu and the apps on a computer.
- **`live`** is the news: `event()` and the player call `live.changed()`, and whoever shows the state waits for that. Nobody has to ask again and again.

It runs as many small threads: one per HTTP connection, one that reads mpv's socket, one for the remote, one for the torrent
session, and the watchers. Slow work never runs on the thread that reads the remote or mpv.

**Item keys.** Everything playable has a key, and marks, subtitles and queues hang on it:

| Key | Is |
|---|---|
| `file:Movies/Name (2020).mkv` | a file in the library, by its path there |
| `file:@Disk/path/film.mkv` | a file on a plug-in disk |
| `url:https://…` | a link |

An item that is still downloading has the key that it will have in the library, so nothing changes when it is complete.

**Events.** Everything that happens is one line in `state/events.ndjson`: `{"at": …, "event": "play.started", "key": …, "why": …}`.
The names are grouped: `play.*`, `fetch.*`, `subs.*`, `cec.*`, `remote.key`, `app.*`, `disk.*`, `move.*`, `net.*`, `screen.*`, `audio.*`, `power.*`,
`state.unreadable`, `tvd.*`. `why` says who or what caused it. The log is only added to.

## 7. mpv and the picture

mpv is always running, idle on a black screen, with no keys of its own. tvd tells it everything over a Unix socket
(`/run/tv/mpv.sock`, one JSON object per line) and gets told: position, pause, duration, volume and title arrive by themselves.

- **Output**: `vo=gpu`, `gpu-context=drm`. mpv has console 1.
- **Decoding**: `hwdec=drm`: HEVC in hardware.
- **Any TV**: the output is the size that the TV itself prefers. mpv draws at 1920x1080 on every TV
  (`drm-draw-surface-size`), and the display hardware scales that. The menu and posters are placed in 1080p
  coordinates, so they are right everywhere, and a 4K TV costs the board nothing extra. This TV prefers 1024x768: that is
  its panel, stretched to a wide picture by the TV. 1024x768 *without* TV data (an empty `edid`) means that the TV has not answered.
- **Subtitles**: large, bold and white, with a thick black outline, so that they can be read on snow.
- **Buffers**: 64 MB ahead, 16 MB back, for the small memory.
- **Volume** goes up to 150 %, for quiet films.

## 8. Sound

PipeWire is between the players and the speakers. mpv and Spotify both play into it, and it sends the sound to the TV over
HDMI or to a paired Bluetooth speaker. The volume that you change is that of the output: for the speaker, the speaker's own.

- `tv audio` lists the outputs; blue on the remote switches between TV and speaker; the page has both.
- Pairing: put the speaker in pairing mode; the page or `tv bt scan` searches for about 20 s and lists what it finds. Then pair and connect it there.
- PipeWire runs in the user session of `alarm`, which stays open without a login ("lingering"). WirePlumber's check that a user sits at the
  machine is off (`80-headless-bluetooth.conf`), or Bluetooth sound would never connect.
- Spotify: choose "Pi TV" in the Spotify app (Premium). The login comes from the phone and stays.
- The TV takes stereo only.
- **Night sound** (the player on the phone; 5 on the remote): quiet voices get louder and loud scenes softer. It is an mpv filter, a compressor with a limiter (`NIGHT` in
  `player.py`), so it works for films and links, not for YouTube's app or Spotify. On two films it took the loudness range from 11 to 6 LU, and it costs no time that can be measured. It stays on until it is
  switched off, also over a restart.

## 9. The TV remote (HDMI-CEC)

The TV passes keys of its own remote to the Pi through the HDMI cable. The kernel turns them into input events, and tvd
reads those. tvd is the only program that uses the CEC device.

**The TV must believe that the Pi is on screen.** A Samsung sends keys only to the "active source", and answers "Not
Available" otherwise. So tvd:

- registers on the CEC line only when it is not registered yet, as registering again makes the TV forget the Pi;
- answers the TV's questions itself (`SET_STREAM_PATH`, `ROUTING_*`, `REQUEST_ACTIVE_SOURCE`, `MENU_REQUEST`, power status);
- keeps looking if the TV is off when it starts.

If keys stop, choose the Pi's input on the TV again, or tap **Reconnect remote** on the page (`POST /cec/claim`). Playing something for a person sends "switch on"
and "show me" to the TV; `wake: false` prevents that. A TV that reads as disconnected gets neither: nothing plays on it (`Player.no_tv`).
This Samsung reads so when it is off.

**Keys while something plays**

| Key | Does |
|---|---|
| OK, ▶, ⏸ | play or pause; hold OK for 2 s: menu |
| ◀ ▶ | 10 s back or forward; held: 30 s, then 60 s |
| ⏪ ⏩ | 1 minute; again within 2.5 s: 2, 4, 8, at most 10 minutes; held: 10-minute steps |
| ▲ ▼ | volume |
| ■, Back | stop, and keep the place |
| 0 | back to where I was before the last jump, and forth |
| 1 | subtitles: next, off |
| 2 | audio language; never off |
| 3 | information, and what is next |
| 4 / 6 | subtitles earlier / later |
| 5 | menu |
| 7 / 8 | Browse / Search |
| 9 | Pi TV ↔ the app |
| green / yellow | speaker volume − / + |
| red | mute |
| blue | TV ↔ Bluetooth speaker |

**Keys on the black screen**: ▲ ▼ or 5 menu, ▶ Browse, ◀ Search, a number shows Continue watching and then plays that line, 9 YouTube, OK goes on with the last film.

Hold Back for 3 s anywhere: "Shut down?". The TV keeps its own volume, mute and channel keys for itself.

## 10. The TV menu

Everything that the phone can do, without the phone. tvd draws it, through mpv's overlay, on the black screen or over the film. Back goes
up one level, 5 closes it, and it closes itself after 3 minutes without a key. The right side of each row shows the number key that does the same.

- **Continue watching**: the last items with the time left. ■ takes one off the list; its place is kept.
- **Search**: an on-screen keyboard, with results at the right while you type. Then sources, then Play or Download.
- **Browse**: *Popular & new* and *By genre*: rows of posters. The rows and pictures are stored, so that they open at once and are
  refreshed in the background.
- **Library**: downloads on top, then the Pi's films and shows, then each plug-in disk. ■ on a film or episode opens its options: play, start
  over, watched, skip, delete.
- **Settings**: Wi-Fi with password entry or set up with a phone (section 20), sound, free up space, restart, shut down, and the state of the box.
- While something plays: **Episodes** (this season and all others, from the catalog), **Subtitles** (choice, timing, download, language), **Audio**, **Night sound** and the **Sleep timer**.

On every on-screen keyboard: ⏪ deletes, ⏩ is a space, ■ clears, ▶ is Done, and Back always leaves.

**Typing on a phone.** While a keyboard is open on the TV, every open phone page shows a field for it: what is typed there is on the TV at once, and *Done* presses the keyboard's last key. A QR code beside the TV's keyboard
opens the page with that field. It works for the TV menu (search, Wi-Fi password) and for the Web app, on its start page and on websites; not for YouTube, which has a keyboard of its own. A password is never sent back to the phones.

Posters are made by `ffmpeg` into raw 240x360 pictures and shown as mpv overlays 1 to 14.

## 11. The phone page

`http://tv.local`, on the home Wi-Fi; with a FRITZ!Box also `http://tv.fritz.box`. One HTML file (`pi/index.html`) without a build step, which can be added to the home
screen. It shows what `/live` reports and calls the API; it keeps no state of its own.

**The TV shows the way to it.** The black screen has a QR code with the number of the Pi (`http://192.168.178.154`), and below it that number and the name of the Wi-Fi:
a phone must be on the same one. It is there 1.5 s after the screen turns black, as soon as the Pi has an address, and makes way at once for the menu, an app or a film.
A paused film gets a small one after 3 to 4 seconds, without words, at the right edge; it goes as the film goes on.
After 10 minutes of black the code gets small and dim, with the time below it: the TV is seen to be on, and the room stays dark. After an hour the TV goes to standby (section 14).
The code follows a change of the address. Every 5 minutes it moves, because a still picture burns into some TVs. tvd makes the code itself (`tvd/qr.py`).

**It is live.** The page keeps one line open (`GET /live`, server-sent events). tvd sends the state as soon as something changes: a key on the remote
is on the phone in less than 0.1 s. A playing film's time runs by itself and is not sent. A hidden page closes the line. Nothing heard for
20 s means "offline".

**It answers early and without errors.** systemd opens the ports (`tvd.socket`) and keeps them, also while tvd starts or restarts. Who asks then waits a moment for the answer.

**It is light.** One connection serves many requests (HTTP/1.1 keep-alive). Text is compressed: the page is 34 kB on the way (117 kB as a file), and nothing at all if the phone
has this version (`ETag`). Films go from the file to the network inside the kernel (`sendfile`). All open phones share one look at the state.

- **Home**: Continue watching, new episodes, the watchlist, recently added, downloads.
- **Find**: search and browse, by genre and by service.
- **Library**: shows with the next episode, films, each plug-in disk, albums.
- **A title**: episodes with pictures and ✓ for watched, a button that continues, sources to pick.
- **The player**: on every page as a small bar, with the volume in it: two buttons and a slider. A tap opens seek, subtitles, audio, timing, and *Boost*, which makes one film louder than 100 %. An app on the TV (YouTube) gets the volume alone.
- **⏻**: restart, shut down, shut down when downloads finish, sleep timer, free up space (also a tap on "GB free" at the top). **🌐**: bookmarks of the Web app.

A title of which something is here is drawn at once from the library. The details of the catalog come from `state/meta/` and are refreshed
behind the page when they are older than 6 hours. Only the first visit to a new title waits for the internet.

## 12. Finding something to watch

**Titles** come from Stremio *addons*: plain HTTP with JSON, no key.

| Addon | Gives | Setting |
|---|---|---|
| Cinemeta | titles, episodes, posters, search | `addons.catalog`, `addons.catalogs` |
| a streaming catalog | rows per service (Netflix, HBO Max, Disney+, …) | `addons.catalogs` |
| Torrentio | sources for a title | `addons.streams` |
| OpenSubtitles v3 | subtitles | `addons.subtitles` |

Every catalog in the manifests becomes a row in Browse. An addon can be replaced by any other with the same protocol. The library itself, and a pasted magnet
link, work without any addon.

**Sources are ranked** (`score_source`) for this box:

- many sharers are good, on a logarithmic scale; none is bad;
- 1080p first, then 720p; 4K is shown, but far down;
- HEVC before H.264, as the hardware decodes it (`hwdec` in the configuration turns that around); AV1 far down;
- Dolby Vision, HDR, remuxes, cinema recordings and foreign dubs lose points, and so do sizes that are too large or too small to be good.

The list is short and numbered. A person picks. Nothing is fetched otherwise.

**The watchlist** keeps titles for later without taking space: ☆ *Save for later* on a title's page, on the phone and on the TV. It is a row on the phone's Home and Find, and in the TV's Browse. Name and poster are stored with it
(`watchlist.json`), so it shows without internet. A film leaves it when it is watched to the end, a show when an episode is, if that is after it was saved.

**New episodes** (`later.py`). Soon after the start and every 6 hours tvd looks at the shows that someone follows: an episode watched in the last year, or a place on the watchlist. An episode is new if it
came out in the last 30 days, is later than the last one that is here or was watched, and has a source. The earlier ones that are missing are counted with it ("8 new: S4E03 – S4E10"). They are a row above the watchlist, and a hint next
to *Browse* in the TV menu. Nothing is downloaded by itself. Offline, the last answer stays (`new-episodes.json`).

## 13. Downloads

libtorrent runs inside tvd. A *fetch* is one torrent and the files wanted from it: a film, an episode or a season.

**Play or Download.** *Play* is temporary: it is deleted 6 hours after it is finished. *Download* stays in the library. `POST /fetch/<hash>/keep` turns the first into the second.

**Front first.** Pieces come in order, and the first and last piece of each file early, so that it opens and can be searched.
It is playable when 5 % of the start is here (at most 200 MB). "Play when ready" starts it by itself at that point. mpv reads
an unfinished file through tvd (`/stream/<key>?wait=1`), which holds a read until its piece has come.

**What you watch goes first.** While the film on the TV has less than 10 minutes in hand, the other downloads wait at 16 kB/s (`held`). They go on when it
has 20 minutes. They do not wait if the film gets under 30 kB/s for a minute, as nobody shares it then.

**Pause.** Each download can be held: ❚❚ on the phone, ■ in the TV's Downloads, `tv fetches pause <hash>`. That survives a restart.
Playing it, picking it again, or the film on the TV running dry lets it go on.

**Seasons.** A season pack wants each episode of that season. Samples and other seasons are left out. Single episodes can be skipped. Each
episode goes into the library when it is whole.

**When it is done**, the file is hard-linked into `library/` under a clean name. The identity was recorded with the pick, so no name has to be guessed. Then the torrent
leaves the session: there is no seeding (`seed_ratio: 0`).

**Speed.** Up to 200 peers over all downloads, 16 public trackers added to each torrent, and the router is asked to open port 6881. Uploads are limited to 10 kB/s. libtorrent
normally counts the confirmations of received data in that limit, which would hold downloads to about 0.4 MB/s; `rate_limit_ip_overhead` is off for that reason.

**Stuck.** Under 30 kB/s for 10 minutes is `stalled`: the page offers another source.

**Restarts** cost seconds. libtorrent's own notes (`state/resume/`) are saved every few minutes and at the end, so nothing has to be checked again.

**Room on the stick.** 1 GB always stays free. What running downloads still need is spoken for, so a new one starts only if it fits next to them (`Fetcher.no_room`).
A pasted magnet says its size only after the first contact: it then waits, with the reason, if it does not fit. A download that waits for space goes on when a person says so and
there is room. If something else fills the stick, every download stops at 0.5 GB. The list of sources shows the free space and marks what does not fit.

**Delete means delete**: it ends the torrent, removes its data and the library name, and the space is free. Two things stay: of a watched item, that it was watched and its subtitles;
of any item, subtitles that a person made. So a show goes on with the right episode, and its page shows ✓ for what was watched and deleted.

**Free up space** (`files.spare`) lists what can go without a loss: watched films and episodes, and what was only played and then not touched for 2 days. Nothing that is on, nothing from
plug-in disks. A person ticks and confirms; the watched ones are ticked already.

## 14. Playing and remembering

- The place is written at each pause, jump, stop and end, and every 30 s while playing. A crash costs half a minute at most.
- Playing something again goes on 5 s before its place. Under 30 s, or in the last minute, it starts at the beginning.
- **The queue** is the rest of the show, in the show's order and not the folder's. Another folder of videos plays in path order. The Pi's own `Movies` folder is not a playlist.
- An episode that was open for less than 30 s does not count for "what is next".
- **After a restart of mpv or tvd** the same item comes back at its place (`session.json`). **After a start of the Pi** nothing plays by itself: the black screen shows the QR code, and OK goes on with the last film.
- A stream that ends early is not "watched": it is noted as `play.cut_short` and tried again.

### The sleep timer, and a TV that nobody watches

On the phone (⏻, or the player) and in the TV menu: in 30, 60 or 90 minutes, or at the end of this episode. Then the film stops, its place is kept, and the TV goes to standby over
CEC. The Pi stays on, and downloads go on. In the last minute the sound fades (mpv's `volume-gain`, so that the volume itself stays as it was). Any key on the remote in that minute
gives 30 minutes more, and does nothing else. With "at the end", no next episode starts.

A screen that is black or paused for 60 minutes (`idle_standby_minutes`) goes to standby the same way, one minute after a message that any key cancels. It does not count while the menu, an app or the Wi-Fi setup is open, or while Spotify
plays on the TV.

The Pi sends standby only if the TV shows the Pi: on another input someone may be watching. The log says 20 s later whether the TV obeyed (`cec.standby`, `tv_gone`).

## 15. Subtitles

**Which one comes on.** English, else Albanian (`subtitle_langs`: `eng`, `sqi`; mpv's `slang` is the same). Your own choice for an item, a track or *off*, with its timing, is kept with its
place. A new episode takes the last choice for that show. If the video has none in your languages, the best match is downloaded and switched on, and the one for the next
episode is fetched ahead (`auto_subs: false` stops that).

**Finding others.** *Find subtitles* searches OpenSubtitles, without a key. It shows up to 30, your languages first, and a list of every language there is. The order comes from
the hash of the file, the release group, the source, the frame rate and the words of the name.

**Repair.** People upload all sorts of files:

- `tidy_srt` numbers a file again and sets the blank lines right. mpv refuses a whole file if its first number is missing.
- `albanian_letters` gives Albanian its letters back. The service reads old Albanian files with the wrong alphabet, so *ë* arrives as *ė*, and *ç* as *ē*.
- A file that mpv still cannot read is refused with a message, and never stops the other subtitles of that item.

**Where they are.** `/media/tv/subs/<first 16 hex digits of sha1(key)>/<lang>-<id>.srt`. A file that is put there by hand as `<lang>-<name>.srt` appears under its name: `sqi-natural.srt` is
"Albanian · natural".

**Hand-made Albanian.** Some subtitles in the library are edited or translated for this household: *Home Alone* 1 and 2 (corrected in place), and *Friends* S06E10 and S06E11
(`sqi-natural.srt`). The aim is spoken, natural Albanian: the meaning and the joke, not the English words. The form: at most two lines of about 42 characters, correct ë and ç, the timing of the
video, no translator credits.

## 16. Links, albums and streams

A pasted address plays on the TV too (`POST /play {url}`, `tv play <url>`):

1. A known video site, such as YouTube or Twitch: `yt-dlp` gives mpv the stream (H.264 up to 1080p).
2. A file-sharing site that tvd knows (`FILE_HOSTS`): the video is read from the page. An album page or folder becomes a playlist, listed under *Albums*.
3. Any other page: `sniff.js` opens it in an invisible Chromium, presses Play and takes the first video request. That runs with a memory limit of its own, and only if enough memory is free.

Streams that need the page's identity go through `/relay/…` in tvd, which sends the right headers and cleans up disguised pieces. Nothing is decrypted: pages with copy protection
find nothing. A link that expires in the middle of a film is looked up again and goes on.

**From a phone.** The link field on Home takes any link, and a magnet: it plays as it downloads, or goes to the library if the TV is off (`POST /share`).

**From another app's share menu.** A web page can only be there itself over https, which the Pi does not have. On Android the free app *HTTP Shortcuts* does it. Home has the two steps: get
the app, then set it up, which opens the app with the address of `/share.json`; the Pi gives it there the name "Pi TV" and its own address. After that: Share → HTTP Shortcuts, in YouTube, a browser or any app. The shared text may have
words around the link. The app shows the Pi's answer, for example "Playing on the TV".

## 17. Apps: YouTube and Web

Menu → **Apps**. **YouTube** is VacuumTube: YouTube's own TV page with an ad blocker. **Web** is any website, on a home page of its own with search, bookmarks and recent sites.

**One screen, two consoles.** mpv has console 1. An app runs on console 2, in `cage`, a display server for one window, as the systemd unit `tv-app`. Switching is a console
switch, in under 0.1 s. mpv is stopped while an app has the screen, to free its memory. A film that was on is unloaded at its place and comes back paused.

**Leaving** (5, 9, or Back on the first page) freezes the app: no sound, processor or network. It continues at the same point later, and is closed after 30 minutes without use.

**The remote in an app.** tvd takes the remote for itself and types into the app through a virtual keyboard. Colour keys stay volume, mute and speaker.

**Web** (`pi/webapp/`, on VacuumTube's Electron): sites get their phone version at 1.5 times the size. The arrows move between links, and OK is a real mouse click. A text field opens an on-screen keyboard. `sites/<domain>.js`,
`.css` and `.json` adapt single sites. Ads and trackers are filtered. Pop-ups and notifications are refused. Sites with copy protection do not play.

**An app that fills the memory** is ended before it can block the box: section 24.

## 18. Plug-in disks

A USB disk is mounted by itself at `/media/tv/disks/<label>` (`disk-mount`, started by udev), and is a library of its own while it is in. Its films and places come back with it.

- *Move to <disk>* copies a film, reads the copy back, compares the checksum, and only then deletes the original.
- **Eject** it on the page before you pull it out.
- The Pi's own stick is never treated as such a disk.

## 19. The same TV on a computer

`python3 pi/pc.py` runs this TV on a Linux computer that has the stick in it. It is for when the TV is elsewhere, and to let downloads go on.

- **The same program.** It loads the package `tvd` and makes the same parts (`assemble(tv=False)`) on `127.0.0.1:7677` with the stick's `media/tv`. The page opens in a window of its own (Chrome, `--app`), and films in an mpv window. The
  mouse works as in any player.
- **The same places.** A film goes on where it was on the TV, and the other way round.
- **One window.** A second start brings the first one to the front.
- `--install` adds it to the applications menu and opens it when the stick is plugged in (`pi-tv.service`, a user unit that is tied to the stick).

**Without the stick, when the Pi is on**, the same window shows the Pi's page, with a switch on top: films play on **this PC** (the default) or on **the TV**.

- On the PC, mpv reads the film from the Pi over the network (`/stream`). Nothing is copied. mpv reads ahead into memory, so a film often plays on even if the Pi goes off.
- The Pi says what to play: the place, the downloaded subtitles and the choice made for them, the next episode (`POST /afar/<key>`, the same code as for the TV). The PC reports the place every 10 s, so the film goes on where it was, on the TV or here.
  A subtitle that is picked in mpv's own menu is for this time only.
- If the Pi is off, the place is kept on the computer and told later. The newest place wins.
- "Shut down when downloads finish" waits for the film on the PC, and its download goes first.
- The TV can play something else meanwhile.
- The window talks to `127.0.0.1:7677` (`pi/lan.py`), which passes everything on to the Pi except `/here`, which plays. It answers only that address.
- Plug the stick in, and the same window goes on from the stick. Put it back in the Pi, and it finds the Pi again.

### On a phone, or a computer without this app

In a normal browser, every film's picture, every episode and every ⋯ menu have *Play on this phone* (📱, Android) or *Play on this computer* (💻). The film plays in the device's own player, straight from the Pi.
Nothing is stored on the device.

- **Android**: the link is an `intent:` address, so Android shows its own list of players (MX Player, VLC, …).
- **A computer**: the browser downloads a small playlist file (`GET /open/<key>`) that holds only the film's address. Open it. A Mac gets `.xspf`, which belongs to VLC there. Every other computer gets `.m3u`, which opens in
  the default player for it.
- **Subtitles**: `GET /files/<folder>/` shows the library as a folder of files, with the downloaded subtitles beside the film. English (the first of `subtitle_langs`) has exactly the film's name (`<film>.srt`), the others their
  language too (`<film>.Albanian.srt`). MX Player looks there and shows the first by itself. VLC and mpv do not look.
- **The window before it plays** has a download for each of those, and always one for English and Albanian. What the Pi does not have yet, it gets from OpenSubtitles (`POST /subfiles/<key>`). English it gets at once as the
  window opens. Chrome calls a download without https insecure; choose *Keep*.
- It only plays: the place is not kept.
- "Shut down when downloads finish" waits while such a player reads the film.
- Not shown on an iPhone, nor in the Pi TV window, which plays in mpv.

**The Pi must never fail because of the computer:**

- What only holds for a computer is not saved on the stick (`keep_for_the_pi`): no playing session, and no volume.
- Subtitle paths are read relative to `media/tv`, as the stick is mounted elsewhere.
- Parts that need the box are off: remote, Wi-Fi switching, apps, power.
- Closing the window saves everything and unmounts the stick; unfinished downloads go on at the next start, here or on the Pi. The boot partition, which the desktop mounts too, is released at once.

**Pulling the stick out while it is open** is survivable. What was written is on the stick within 4 s. Both windows stay. mpv reads far ahead, up to 4 GB, so a film often plays to its end from memory. `pc.py` starts itself
again into a waiting state, keeps the place on the computer, and goes on when the stick is back. If the film was watched on the Pi since, the newer place wins.

## 20. Network

- **Wi-Fi** by `iwd`, which also does DHCP. Several networks are saved; it takes the strongest one in range, on 2.4 or 5 GHz.
- **Two driver switches** (`tv-wifi.conf`) make the connection quick and steady. `feature_disable=0x200000`: no statistics of every channel after
  the first search, which take 3.2 s in which nothing connects. `roamoff=1`: the chip does not change the access point by itself, which cuts
  the line for 2 s; iwd still does that when the signal gets weak.
- **A first try that fails** is normal: about 1 start in 3, on one of the two bands or on both (`connect-failed, status: 16`, which only says that the join did not succeed).
  `iwd` tries again after 2 s (`iwd.conf`; without that setting it waits 60 s), and after 5 s tvd helps with quick tries of its own.
- **If the Wi-Fi has no internet** for 2 minutes, tvd moves to another saved network that has.
- **Names**: `tv.local` (from the Pi itself), and the router's own name for it: `tv.fritz.box`, `tv.lan` or `tv`. The number works too. tvd shows it on the black screen, with a QR code (section 11), in
  the menu under Settings, and for 5 s over a film when it changes. The kernel reports the change (rtnetlink).
- **Ports**: 80, so that the name alone is enough, and 7676. Both for IPv4 and IPv6: a router's name has both addresses, and a phone takes either.
- **Who gets an answer**: section 25.
- **Cable**: the port exists as `end0`, and gets an address by `systemd-networkd`. See section 28.
- The time comes from the network at each start.

### A place where the Pi knows no Wi-Fi

No phone can reach the page there, so the Pi makes a Wi-Fi of its own (`tvd/hotspot.py`). After 5 s of black screen without Wi-Fi, tvd looks around:

- **A saved Wi-Fi is in range:** tvd joins it, with up to 5 quick tries. The TV shows a bar and "Joining …, try 2 of 5". If all fail, the Pi's own Wi-Fi comes on, and the TV says why.
- **None is in range:** the Pi's own Wi-Fi comes on at once.

It also comes on from the TV menu: Settings → Wi-Fi → *Set up with a phone*. The TV then shows a QR code and two steps, and the name and password as text:

1. **Scan, and join this Wi-Fi.** It is called `WLAN-` and the last six digits of the Pi's network card, like many routers. Its password is made of words, without digits or symbols, and stays the same.
2. **Tap "Sign in to Wi-Fi"**, which the phone offers by itself. Or open the phone's Wi-Fi settings and tap this Wi-Fi there.

**Why the "sign in" window.** This Wi-Fi has no internet, so a phone with mobile data uses that for its browser, whatever the address or name, and the Pi never hears of it. Only the "sign in" window is tied to the Wi-Fi.
A phone offers it when its check for the internet is led to another page. So the Pi answers every name with its own address and sends the check on to its page. That address must not be a private one
(`10.…`, `192.168.…`): Android then says "no internet" and offers nothing. It is `203.0.113.1`, from a range that is only for documentation. In a browser, with mobile data off, every name leads to the page too (`tv.lan`).
The log has what a phone asked for (`hotspot.phone`).

The page (`setup.html`) has two ways on:

- **Give the TV a Wi-Fi.** Pick one from the list, or type the name of a hidden one, and type its password. The Pi has one radio, so its own Wi-Fi ends and the phone loses it; the TV says what happens.
  It worked: after a bar with "Joining …" the black screen shows the usual code with the new address, after about 15 s. It did not: after up to half a minute the Pi's Wi-Fi is back with the reason. A password that was saved stays saved until the new one works.
- **Use the TV without Wi-Fi.** From then on the address is the usual remote, for every phone that joins: the library, the places in films and the TV's settings work. Finding and downloading need the internet.
  This stays until somebody picks *Set up Wi-Fi* on the page, opens Wi-Fi in the TV menu, or restarts the Pi.

**It gives way to a known Wi-Fi.** After a power cut a router can start slower than the Pi. Every 2 minutes the Pi ends its own Wi-Fi and looks for the known ones, unless the setup page is open, a film is on, or the TV is used without Wi-Fi.

How: `iwd` is the access point and gives the addresses (`/var/lib/iwd/ap/`); `DisableHT=true`, because the chip refuses 802.11n on 2.4 GHz there; tvd answers the names on port 53, which `tvd.service` allows it (`AmbientCapabilities`).
Passwords go to `iwd` as files, never on a command line, which `sudo` writes to the log.

## 21. Data on disk

```
/media/tv/
  library/Movies/…              films
  library/Shows/<Name>/Season N/  episodes
  fetch/<hash>/                 torrent data (the library's files are hard links to it)
  subs/<16 hex>/                downloaded and hand-made subtitles
  thumbs/                       pictures from videos
  disks/<label>/                plug-in disks
  state/
    config.json                 settings
    marks.json                  key → place, duration, finished, subtitle choice
    session.json                what is on, and the queue
    fetches.json                downloads: identity, files, why
    idents.json, library-ids.json   which title a file is
    watchlist.json, new-episodes.json   for later; what came out of the shows someone follows
    last-sources.json, last-subs.json   the last numbered lists
    continue-hidden.json, albums.json, net.json
    hotspot.json                the password of the Pi's own Wi-Fi
    browse*.json, meta/, posters/   stored catalog pages, details, pictures
    resume/<hash>.fastresume    libtorrent's notes
    events.ndjson               the log
    broken/                     state files that could not be read
```

**Written to survive a power cut.** `write_durable` writes a new file, forces it to the stick, renames it, forces the folder too, and keeps the last version as `.bak`. `read_json` takes the newest copy
that can be read, and moves a broken one to `broken/`.

**Settings** (`config.json`; all have a default):

| Setting | Default | Is |
|---|---|---|
| `hwdec` | `true` | prefer HEVC sources |
| `bind` | loopback, `wlan0`, `eth0`, `zt*` | where tvd answers: interface names |
| `cec` | `auto` | which CEC device |
| `connections` | 200 | peers over all downloads |
| `upload_kbps` | 10 | upload limit in kB/s |
| `seed_ratio` | 0 | stop sharing after this ratio |
| `port_forwarding` | `true` | ask the router for a port |
| `stream_keep_hours` | 6 | how long a finished *Play* stays |
| `subtitle_langs` | `["eng", "sqi"]` | subtitle languages, in order |
| `auto_subs` | `true` | download subtitles by itself |
| `idle_standby_minutes` | 60 | TV to standby when the screen is black or paused for so long; 0 = never |
| `apps`, `addons` | | apps with their memory limit; catalogs and sources |

**The code** is in `/opt/tv` on the stick, a copy of `pi/`.

## 22. The HTTP API

Ports 80 and 7676, JSON. There is no login (section 25). An error is JSON too: `{"ok": false, "error": …}` with a status of 400 or more.

| Request | Does |
|---|---|
| `GET /status` | everything: session, downloads, continue, moves, disk, health |
| `GET /live` | the same as server-sent events: at once, at each change, and every 15 s |
| `GET /events?since=&event=` | the log (`since`: a time, or `30m`, `3h`, `2d`) |
| `GET /find?q=` · `/discover?genre=` · `/genres` | search and browse |
| `GET /title/<id>` | details, episodes, what is here |
| `POST /watchlist {id, type, name, year, poster, on?}` | save a title for later, or take it off; the list is in `/shows`, with the new episodes |
| `GET /sources/<id>?s=&e=` · `&pack=1` | ranked sources; season packs |
| `GET /library` · `/shows` · `/shelves` · `/albums` | what is here |
| `GET /thumb/<key>` | poster, or a picture from the video |
| `GET /stream/<key>` | the video, for other devices |
| `GET /open/<key>` · `GET /files/<folder>/` · `/files/<folder>/<file>` | for a phone's or computer's own player: a playlist file; the library as folders of films with their subtitles |
| `GET /subfiles/<key>` · `POST {lang}` | a film's downloaded subtitles: language and address; get the best one online |
| `POST /afar/<key>` · `GET /subfile/<key>?f=` | for a player on another machine: what to play; which subtitles (`{tracks}`); its place (`{position, duration}`); a subtitle file |
| `POST /play {key \| path \| url, start?, wake?}` | on the TV |
| `POST /ctl {cmd, value?}` | pause, seek, next, prev, stop, sub, aud, vol, night, … |
| `GET /tracks` · `/subs?key=&lang=` · `POST /subs {n}` | subtitle and audio tracks; search; install |
| `POST /mark/<key> {watched}` · `DELETE /mark/<key>` | watched; forget the place |
| `POST /fetch {source, identity \| n \| magnet, keep?, play?}` | start a download |
| `GET /fetches` · `DELETE /fetch/<hash>` | list; delete |
| `POST /share {text}`, or the text as `text/plain` · `GET /share.json` | play the link or magnet in a text; the setup for HTTP Shortcuts |
| `POST /fetch/<hash>/keep` · `/pause {paused}` · `/skip {episode, skip}` | keep; hold; leave an episode out |
| `DELETE /item/<key>` | delete from the library |
| `GET /spare` · `POST /spare {keys}` | what can go without a loss; delete these |
| `POST /move {keys, disk}` · `DELETE /move/<id>` · `POST /disk/<label>/eject` | plug-in disks |
| `GET /audio` · `POST /audio {output}` | sound outputs |
| `GET /audio/volume` · `POST /audio/volume {step \| set \| mute}` | how loud; louder also ends a mute |
| `POST /bluetooth/scan` · `/pair` · `/connect` · `/disconnect` | speakers |
| `GET /apps` · `POST /apps/<id>` · `/apps/leave` · `DELETE /apps` | apps |
| `GET /web` · `POST /web` · `/web/open {url}` | bookmarks of the Web app |
| `POST /cec/claim` | reconnect the remote |
| `GET /setup` · `POST /setup {name, password}` · `{alone}` | on the Pi's own Wi-Fi: networks in range; join one; use the TV without |
| `POST /type {text, done?}` | into the keyboard that is open on the TV (`typing` in `/status`) |
| `POST /sleep {minutes \| end}` · `{}` | the TV off then; no sleep timer |
| `POST /power {action}` | `off`, `reboot`, `after-downloads` |

`/status` is built so that one request is enough to understand the state. `health` has mpv, the remote, internet, temperature, low voltage and free memory.

## 23. The command line

`tv` on the box (`/opt/tv/tv`). Every command prints JSON; `tv help` lists all.

```
tv status                          the whole state
tv events --since 1d               what happened
tv find "severance"                search
tv sources <id> -s 2 -e 3          numbered sources
tv grab 1  |  tv stream 1          download  |  play without keeping
tv fetches [pause|resume <hash>]   downloads
tv play enola                      play by name, from its place
tv pause | seek +30 | next | stop
tv subs [lang]  ·  tv subs get 2   find and take a subtitle
tv audio  ·  tv bt scan            sound
tv rm <key>                        delete
```

`tv play --no-wake …` does not touch the TV's power or input: use that for tests.

## 24. Memory, overload and failures

1 GB is enough if nothing can take all of it.

- **`tv.slice`** (mpv and tvd) is slowed down above 850 MB, not killed: a stutter is better than a dead film. tvd has a hard limit of 600 MB, and 100 MB that nobody can take from it, so that the remote always works.
- **Swap is compressed RAM** (zram, zstd, as large as the RAM), and is used early (`swappiness 180`): moving idle memory there is cheaper than reading program code from the stick again.
- **16 MB stay free** for the kernel, or the Wi-Fi driver cannot receive.
- **An app** gets 700 MB. tvd ends it when the box waits for memory for more than a quarter of the time, or when memory or swap runs out. If an app does not answer, 5 ends it.
- **The invisible Chromium** for links gets 480 MB and no swap, and starts only with 380 MB free.

| What fails | What happens |
|---|---|
| mpv | systemd restarts it in 1 s; the film comes back at its place |
| tvd | the film plays on; tvd restarts in 2 s and connects again |
| power | at the next start: the black screen; OK goes on with the same film, at most 30 s back |
| a state file | the last good copy is used |
| the stick has an error | one repair start (section 5) |
| Wi-Fi without internet | another saved network |
| No known Wi-Fi | the Pi's own, for setting up or for the remote alone (section 20) |
| TV off at the start | picture, sound and remote are found when it comes on |
| TV off or unplugged | the film pauses within 7 s and keeps its place; nothing plays or goes on until the TV is there, and the page says why |
| the stick gets full | downloads wait, with the reason; nothing else is deleted by itself |
| a download without sharers | marked as stuck, another source offered |

## 25. Security

**Everyone on the home Wi-Fi may use the TV.** That is the intention: whoever has the Wi-Fi password belongs to the household. So the page has no login or PIN.

- **Every connection is checked** (`lets_in` in `tvd/network.py`): it must arrive on a named interface (`bind`) and come from a private address or from the same network.
  An IPv6 address of the Pi is public, so the second rule keeps the internet out even if the router lets something through.
- **The Pi's own Wi-Fi** has a password (WPA2) that only the TV shows. It leads to the Pi and nowhere else.
- **Another website cannot use the TV** through a phone's browser: a request that changes something must come from the page itself (`Origin`).
- Deleting is confined to `/media/tv` by its real path, whoever asks.
- Subtitles are only loaded from the subtitle addon's own servers.
- Websites run in the app's own profile, without pop-ups, and cannot leave their site.
- On a computer, the page answers only that computer.
- `ssh` accepts keys only: no passwords, no root.

## 26. Deploying and testing

**Deploy**: `pi/deploy.sh <host>` copies `pi/` to `/opt/tv`, installs the system files, and restarts only what changed: tvd if `tvd/` or its units changed, mpv only if its
settings changed *and* nothing is on. The page and the command line are read at each use, and need no restart. `npm install --omit=peer` in `pi/webapp/` first, for the ad filter.

**With the stick in a computer**, the same files can be copied to `opt/tv` on it.

**Test**: `python3 pi/test_tvd.py`, about 1 minute; it needs libtorrent, ffmpeg, mpv and zbar. It runs the *real* tvd against torrents on the same machine, a stand-in mpv and a stand-in TV. Nothing leaves the computer. Twelve parts run side by side, and each can run alone:

| Part | Proves |
|---|---|
| `black` | a QR reader gets the page's address from the black screen; the code follows the address, makes way for the menu and a film, and comes back in a long pause |
| `downloads` | full speed under the upload limit; pause holds, survives a restart and ends when needed |
| `lan` | the real `pc.py` plays the Pi's films over the network: place, subtitles, next episode; the Pi goes off in the middle and nothing is lost |
| `later` | new episodes of followed and saved shows, once there is a source; the watchlist from the phone and the remote, and what leaves it |
| `priority` | the watched film goes first; the others go on later |
| `screen` | the size follows the TV, the film comes back, the sound is found, no restart loop |
| `setup` | without Wi-Fi the Pi's own comes on; a phone gives it another; a wrong password costs nothing; a known one comes back; the remote works without any |
| `sleep` | the timer fades the sound, keeps the place and turns the TV off; a key gives more time; no next episode; an idle screen goes off, but not under music or on another input; night sound lifts a whisper and lowers a bang |
| `space` | downloads that do not fit together wait; a full stick stops them; watched films go, and what is known of them stays; a shared text plays its link or magnet |
| `subs` | damaged files are repaired; a bad file does not stop the others |
| `type` | a phone finds the TV's open keyboard by its code and types there; a password stays on the TV |
| `web` | many requests on one connection, compression, parts of a film, live news, strangers and other websites kept out |

**Measure a start**: `systemd-analyze`, and `journalctl -b -o short-monotonic -u tvd -u mpv`. The firmware's part is only in its own log (section 5).

**Try a change to the start safely**: put it in `tryboot.txt` and restart with `"0 tryboot"`. If it fails, connect the power again, and the Pi starts as before. If a normal start fails, put the stick in a computer and correct `config.txt` or `cmdline.txt`
on `TVBOOT`.

## 27. Working on the box: house rules

- Do not switch the TV on or over unless a person asked.
- Do not move anyone's place in a film. If a test did, put it back.
- No torrent without a person's explicit pick, and the reason goes into the log.
- Do not interrupt what plays: restart nothing while someone watches.
- Delete only through `tv rm` or the page.
- Leave the volume where it was.
- Do not run `cec-ctl --playback` by hand: the TV forgets the Pi.
- Packages: full upgrades only; the pinned ones stay.

## 28. Known limits and open points

**Start**
- The rest is mostly the stick, which takes one request at a time. A small USB SSD answers small reads many times faster, and can still be put in a computer.
- A Pi that stays on needs no start at all; without a film or download it uses about 3 W.

**Network cable**
- The port is called `end0`, but `bind` lists `eth0`: the phone page does not answer over the cable.
- With both connected, the Wi-Fi is used first (route metric 303 against 1024).

**Not tried on the real devices yet**
- Standby over CEC (the sleep timer, an idle screen): whether this TV obeys.
- On the Pi's own Wi-Fi, a phone's "Sign in to Wi-Fi" window with mobile data on.
- The present start with the TV switched on, or switched on later.
- 200 connections on this Wi-Fi, and the download speed on the Pi.
- Really pulling the stick out of the computer in the middle of a film, and the window opening by itself.

**By design**
- No 4K, no Dolby Vision, no surround sound, no copy-protected streams.
- One TV, one film at a time. Two screens can share an unfinished download only near the same place.
- Old backups of the start files (`*.bak*`) are on `TVBOOT`; the system does not use them.

## 29. Glossary

| Word | Means |
|---|---|
| **CEC** | the wire in HDMI for remote keys, power and input switching |
| **DRM/KMS** | the kernel's way to show a picture without a desktop |
| **EDID** | the data with which a TV describes itself: sizes, sound |
| **F2FS** | a filesystem made for flash memory |
| **Fetch** | one torrent and the files wanted from it |
| **Hard link** | a second name for the same file, without a second copy |
| **Initramfs** | a small start system in memory, used here only for repairs |
| **IPC** | how tvd talks to mpv: JSON over a local socket |
| **Item, key** | something playable, and its name in the system |
| **Mark** | the remembered place and choices for one item |
| **Read-ahead** | how much more than asked the kernel reads |
| **tryboot** | the firmware's "use the other settings for one start" |
| **zram** | swap space in compressed RAM |
