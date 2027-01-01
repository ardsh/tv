# Stack

Three moving parts. Each earns its place; nothing else gets one.

## The parts

| Part | What | Why this one |
|---|---|---|
| **mpv** | The player. Persistent process, `--idle`, JSON IPC socket, `--vo=gpu --gpu-context=drm` | Lowest-footprint serious player; renders to KMS from a bare console (no display server at all); uses the Pi 5's HEVC hardware decoder; live `sub-add`; the IPC protocol replaces the entire 1700-line play-agent |
| **tvd** | The spine. **One Python package** (`pi/tvd/`, stdlib + the libtorrent bindings that ship inside Arch's `libtorrent-rasterbar`) | libtorrent *in-process* deletes the whole separate torrent-daemon-plus-WebUI-API layer while giving direct piece-priority control (sequential, first/last, per-file) — the exact primitives the streaming trick needs. Python because the agent must be able to read a whole subject in one breath (a module each, in layers: `tvd/__init__.py`) and patch it in place on the Pi; on a 1 GB board the ~120 MB it costs is affordable and the honest trade |
| **files** | `/media/tv/state/` (see [01-domain.md](01-domain.md)) | `cat` is the admin UI |

Supporting cast (not services, just tools): `ffmpeg` (thumb frames),
`yt-dlp` (YouTube/Twitch into mpv), `cec-ctl` (TV remote & power),
`claude` (the operator — [04-agent.md](04-agent.md)).

If tvd ever needs to be harder, colder, smaller: it's a small spec with a
tiny API, and a Go rewrite (single static binary, ~15 MB) is a weekend swap
behind the same interfaces. That is the escape hatch, not the plan.

## Hardware truths that shaped the design

These are the non-negotiables research turned up; the design leans into them
instead of fighting them.

- **The Pi 5 hardware-decodes only HEVC** (4K60, V4L2 *stateless*, the
  `rpivid` driver). H.264/VP9/AV1 are software-decoded — fine at 1080p on the
  A76 cores, doomed at high-bitrate 4K. The board is the **Pi 5 1 GB**
  (the Micro Center budget variant) — same BCM2712/A76 silicon as its bigger
  siblings, so all decode behavior applies; the memory ledger below is written
  for exactly this budget.
- **The HEVC hwaccel is NOT in mainline FFmpeg.** Driving `rpivid` requires
  the out-of-tree `v4l2request` hwaccel (upstreaming is in flight as FFmpeg
  PR #20847 plus a kernel driver series, but not landed). A vanilla ffmpeg
  reports `Unrecognized hwaccel: v4l2_request`. It ships today only in
  patched builds: Raspberry Pi OS's ffmpeg, LibreELEC's, and — decisive for
  us — **ALARM's official `ffmpeg-rpi` package** (the RPi fork, built with
  `--enable-v4l2-request`). mpv engages it with `--hwdec=drm` /
  `--hwdec=drm-copy` (*not* `v4l2m2m`, which is the stateful API and cannot
  reach this block). Probe: `ffmpeg -v verbose -hwaccel drm -i file -f null -`.
- **The source scorer's HEVC preference is therefore conditional, and says
  so in code**: it reads a `hwdec` capability flag that first-light measurement
  sets (see [05-first-light.md](05-first-light.md) milestone 2). Hardware HEVC
  proven → prefer x265, allow 4K-HEVC. Software-only box → the preference
  *inverts*: 1080p x264 is the cheapest thing an A76 decodes; x265 costs more
  per frame in software. Never encode taste the hardware can't cash.
- **Kernel version is load-bearing**: Bookworm/6.12-era kernels are the
  well-trodden HEVC path; early Trixie/6.18 had a known regression in the Pi
  HEVC decode stack (FFmpeg and GStreamer both affected). ALARM currently
  ships `linux-rpi-16k` 6.18.x *with its own `rpi_hevc_dec` fix patch* and a
  matched `ffmpeg-rpi` (rpi_29 patchset) — plausibly the healed pairing, but
  that is an inference: milestone 2a measures it. Either way, pin the kernel
  (`IgnorePkg` on Arch) and upgrade it deliberately, with a hwdec re-probe.
- **DRM/KMS direct output is the efficient path**: mpv fullscreen on the bare
  console can hand frames to the hardware scaler; a desktop would only add
  memory, latency, and failure modes. `dtoverlay=vc4-kms-v3d,cma-320` in
  config.txt — the default 64 MB CMA gives dma-heap allocation failures with
  the HEVC decoder; 320 MB covers 1080p (and most 4K) comfortably. On this
  1 GB board the target class is **1080p**: the scorer down-ranks 4K sources
  outright, so the cma-512 that 4K60 setups use is not needed. (CMA is a
  *movable-page* reservation — userspace uses it until the decoder allocates —
  so it is not subtracted 1:1 from the ledger, but it is real pressure under
  load; 320 is the deliberate balance.)
- **HDMI carries the remote too — with wiring, not magic**: the kernel's
  `vc4_hdmi` driver exposes a CEC adapter (`/dev/cec0`, HDMI0 — the port next
  to USB-C). That is a CEC device, not an input device; getting key presses as
  evdev events takes the RC-passthrough path spelled out in
  [03-interfaces.md](03-interfaces.md), it varies by TV brand, and the design
  treats it as an *enhancement with a declared fallback*, never a dependency.
  Outbound CEC (power the TV on, claim the input, standby) is the simple half
  and works broadly.
- **Audio is just ALSA** to the HDMI device. No PipeWire daemon. (Bluetooth
  headphones, if ever wanted: `bluez-alsa`, a 15 MB add-on, later.)
- **Flash is consumable**: OS on the SD card; media, torrent data, and all
  state on a USB-3 drive; swap on zram (zstd, half of RAM — compressed pages
  beat SD I/O every time); journald persistent but capped at 32 MB (it started volatile; a remote-only box that loses its logs on every reboot can't be diagnosed); `noatime` everywhere. The SD
  card becomes stateless: keep a flashed spare and the box is disposable.
- **Power and heat are real**: official 27 W PSU (USB drive + sustained
  software decode), active cooler, verify `vcgencmd get_throttled` clean under
  a two-hour x264 file.

## OS

**Arch Linux ARM (aarch64), conditional on one gate.** Two known tricks, not
one:

1. *Boot*: the stock image's U-Boot + `linux-aarch64` won't boot a Pi 5 —
   replace them with `linux-rpi-16k` (the firmware boots it directly).
2. *Video*: stock `extra/ffmpeg` **cannot** drive the HEVC block (see hardware
   truths above). Install **`ffmpeg-rpi`** — ALARM's official binary package
   of FFmpeg + the RPi-Distro patchset — in its place. Its stale pkgdesc says
   "RPi 3/4/400", but descriptions aren't evidence; its contents are, and they
   have been verified at the source (see the pre-flight register below):
   the PKGBUILD configures `--enable-v4l2-request`. **Measured on the board
   (2026-10-08): the pairing with repo mpv does *not* hold** — `ffmpeg-rpi`
   is FFmpeg 7.1 (soname `.61`) while repo mpv now links stock FFmpeg 9
   (`.63`), so pacman installs both side by side and mpv never sees the
   hwaccel. The fix is one deliberate exception to the rule below: **mpv is
   built once on the Pi against `ffmpeg-rpi`** into `/usr/local`
   ([scripts/build-mpv.sh](scripts/build-mpv.sh), ~10 min, headless options
   only). FFmpeg itself stays distro-maintained; only the player is ours, and
   it is rebuilt only when `ffmpeg-rpi` or `libplacebo` bump their soname. The ALARM kernels are built from
   raspberrypi/linux with RPi's own defconfigs, which ship the HEVC decoder
   module; `linux-rpi-16k` even carries ALARM's own `rpi_hevc_dec` fix patch,
   i.e. the distro actively maintains this driver for the Pi 5. Milestone 2 of
   [05-first-light.md](05-first-light.md) remains the empirical confirmation
   that the assembled chain engages on this board and this kernel build —
   expected to pass, kept because measurements outrank inferences. If it
   somehow fails → the OS flips to Raspberry Pi OS Lite 64-bit (Bookworm), the
   path with the most public evidence behind it, at zero downstream cost —
   every other part of the design is distro-agnostic. What we will *not* do is
   maintain hand-built ffmpeg/mpv on the Pi: a patched media stack rebuilt by
   hand on every upstream bump is a second job, and two distros already do it
   for us.

**2a verdict (2026-10-08, measured):** hardware HEVC works on ALARM +
`linux-rpi-16k` 6.18.53 — 1080p 10-bit x265 decodes via `/dev/video19` at
10.7× real-time for 1/8 the CPU of software; in mpv (`--hwdec=drm`,
`drm_prime[rpi4_10]`) a minute of playback with HDMI audio costs ~7 % of one
core. `hwdec=true`. No OS flip. Board facts learned on the way: the user needs
`video,render,audio` groups; the display is `/dev/dri/card1` (card0 is v3d);
the TV is on HDMI-A-2 → ALSA `hdmi:CARD=vc4hdmi1`.

Then it's ordinary Arch: `pacman -S ffmpeg-rpi libtorrent-rasterbar
yt-dlp v4l-utils ttf-dejavu alsa-utils zram-generator zerotier-one` (on Arch the Python
libtorrent bindings ship *inside* `libtorrent-rasterbar` — there is no
separate `python-libtorrent` package; on Debian/RPi OS there is).
Network: **Wi-Fi via `iwd` with its own DHCP** (`EnableNetworkConfiguration`)
and DNS through systemd-resolved; `systemd-networkd` only keeps the unused
ethernet port, and `systemd-networkd-wait-online` is masked. Measured
2026-10-08: networkd's DHCP on Wi-Fi took **10½ minutes** to get a lease after
association (and the wait-online timeout added 2 min to every boot) — with iwd
doing DHCP the box boots in 13 s and has its address at 12 s. tvd re-checks its
bind addresses every 10 s, so a late Wi-Fi never strands the API on loopback.
Wi-Fi power save is disabled (`[DriverQuirks] PowerSaveDisable=*`). Ethernet
is still better if a cable ever reaches the TV; ZeroTier for phones away from
home — same as today.

The out-of-tree patch situation is temporary by nature — the `v4l2request`
hwaccel and the `rpivid`/`rpi_hevc_dec` driver are both in active upstream
review — so the long-term answer is "vanilla everything"; the gate exists for
the meantime.

## Pre-flight facts register

Rule (adopted from review round 2): **anything that determines what we install
or buy is verified against a primary source before the SD card is flashed** —
those mistakes are the ones discovered after sunk cost starts arguing back.
Everything else may be settled empirically on the board, and first light is
built to do exactly that. The register:

| # | Claim | Verified against |
|---|---|---|
| P1 | The board: Pi 5 1 GB exists and is the target | [Micro Center SKU](https://www.microcenter.com/product/704295/raspberry-pi-5-1gb) + the physical box |
| P2 | ALARM boots a Pi 5 via `linux-rpi-16k` (no U-Boot) | [community guides](https://kiljan.org/2023/11/24/arch-linux-arm-on-a-raspberry-pi-5-model-b/) + [ALARM forum](https://archlinuxarm.org/forum/viewtopic.php?f=67&t=16869) |
| P3 | `ffmpeg-rpi` contains the stateless hwaccel: configure has `--enable-v4l2-request` (+ `libudev`, `libdrm`, `sand`), source = ffmpeg 7.1.5 + RPi-Distro `rpi_29` patch | [PKGBUILD](https://github.com/archlinuxarm/PKGBUILDs/blob/master/alarm/ffmpeg-rpi/PKGBUILD), flags read directly |
| P4 | ~~`ffmpeg-rpi` `provides` the libav sonames repo mpv links~~ **False by the time of flashing**: it provides `.61`, repo mpv needs `.63` (FFmpeg 9). A `provides=` array is not a soname check — the register's one miss, caught by 2a as designed. Resolution: mpv built against `ffmpeg-rpi` | `pacman -Si mpv` vs `pacman -Sii ffmpeg-rpi`, on the board |
| P5 | The ALARM Pi 5 kernel exposes the HEVC decoder: `linux-rpi-16k` = raspberrypi/linux + `bcm2712_defconfig`, which sets `CONFIG_VIDEO_RPI_HEVC_DEC=m`; ALARM adds its own `rpi_hevc_dec` fix patch | [linux-rpi-16k PKGBUILD](https://github.com/archlinuxarm/PKGBUILDs/tree/master/core/linux-rpi-16k) + [bcm2712_defconfig](https://github.com/raspberrypi/linux/blob/rpi-6.18.y/arch/arm64/configs/bcm2712_defconfig) |
| P6 | CEC RC passthrough is compiled in: `CONFIG_MEDIA_CEC_RC=y`, `CONFIG_DRM_VC4_HDMI_CEC=y` | same defconfig |
| P7 | The pkgdesc "RPi 3/4/400" is stale labeling, not a hardware split: Pi 4 HEVC is *also* `rpivid`/stateless — one driver family serves BCM2711 and BCM2712, so the package's HEVC path **is** the Pi 5 path | [unified driver upstreaming](https://www.phoronix.com/news/Raspberry-Pi-HEVC-H265-Decode) · [Pi 4 rpivid = stateless](https://forums.raspberrypi.com/viewtopic.php?t=322979) |

What deliberately remains empirical (first light, on the board): whether the
assembled chain *engages* (2a), whether the 6.18-era kernel + rpi_29 ffmpeg
pairing is regression-free (2a), what this TV's CEC actually passes (2c),
thermals and 4K limits (2b). Those are cheap to measure and expensive to
research — the opposite polarity of the register above.

## The memory ledger (1 GB worst case)

| | RSS |
|---|---|
| base system (kernel, systemd, networkd, sshd, journald→RAM) | ~140 MB |
| tvd (Python + in-process libtorrent, few active fetches) | ~120–180 MB |
| mpv playing 1080p HEVC (hardware) / x264 (software), demuxer capped | ~120 / ~200 MB |
| zerotier | ~15 MB |
| **total, worst case** | **~540 MB** |

Roughly half the machine stays free for the page cache and for whatever else
the Pi is asked to be.

## Supervision and pressure policy (deliberate, not implied)

- **mpv and tvd are separate systemd units.** `tv-mpv.service`
  (`Restart=always`, `RestartSec=1`) owns the display; `tv-tvd.service` owns
  everything else and *reconnects* to mpv's socket with backoff — neither is
  the other's parent, so either can die or be redeployed alone.
- **When mpv dies** it exits DRM mastership with the process; the TV shows
  black (getty on tty1 is disabled) for the ~1 s until systemd restarts it,
  then tvd reloads `session.json` — same item, last mark, minus a few seconds.
  No `KDSETMODE` heroics, no console corruption to manage, because nothing
  else ever draws.
- **When tvd restarts** (including agent patches) playback *continues
  untouched* — mpv is a separate process — and the torrent session resumes
  from fastresume blobs (see [01-domain.md](01-domain.md)) instead of
  re-hashing; a restart costs seconds, not minutes. Cheap tvd restarts are
  what make "the agent patches tvd in place" honest.
- **Memory policy, chosen on purpose**: `tv.slice` carries
  `MemoryHigh=640M` and **no `MemoryMax`** — under pressure the slice is
  throttled and reclaimed, which can stutter playback, rather than OOM-killed,
  which ends the movie. The one exception: `tv-tvd.service` gets
  `MemoryMax=384M`, because in-process libtorrent is the only plausible
  runaway and killing *it* (systemd restarts it, fastresume recovers it) is
  strictly better than letting it squeeze mpv. mpv itself is never the killed
  party. `CPUWeight=500` on mpv so frames beat background jobs.

## Streaming culture kept from the old stack

Sequential + first/last-piece priority from the instant of the grab; playable
at 5 % contiguous; public tracker list refreshed daily; nothing monitored,
nothing automatic, every grab explicit. These were the good ideas — they move
in unchanged.

## Sources

Pi 5 codecs: [RPi forums — codec confusion](https://forums.raspberrypi.com/viewtopic.php?t=357870) ·
[no hw H.264](https://forums.raspberrypi.com/viewtopic.php?t=391283) ·
[HN](https://news.ycombinator.com/item?id=38068801).
mpv on DRM/KMS: [RPi forums — mpv hw decode](https://forums.raspberrypi.com/viewtopic.php?t=345598) ·
[Gentoo wiki](https://wiki.gentoo.org/wiki/Mpv).
mpv IPC: [ipc.rst](https://github.com/mpv-player/mpv/blob/master/DOCS/man/ipc.rst).
ALARM on Pi 5: [kiljan.org](https://kiljan.org/2023/11/24/arch-linux-arm-on-a-raspberry-pi-5-model-b/) ·
[ALARM forum](https://archlinuxarm.org/forum/viewtopic.php?f=67&t=16869).
Kernel CEC: [RPi forums — CEC basics](https://forums.raspberrypi.com/viewtopic.php?t=375184).
zram on small Pis: [ArchWiki](https://wiki.archlinux.org/title/Zram) ·
[sizing](https://pidiylab.com/setting-up-zram-on-raspberry-pi/).
v4l2request not mainline / upstreaming: [FFmpeg-devel v2 series](https://ffmpeg.org/pipermail/ffmpeg-devel/2024-August/332034.html) ·
[rpivid mainlining (2026)](https://lkml.iu.edu/hypermail/linux/kernel/2603.0/12479.html) ·
[stock ffmpeg lacks it (Pi forums)](https://forums.raspberrypi.com/viewtopic.php?t=387861).
ALARM's packaged fork: [ffmpeg-rpi (aarch64)](https://archlinuxarm.org/packages/aarch64/ffmpeg-rpi).
mpv `hwdec=drm` on Pi 5 / Trixie 6.18 regression: [Pi forums — mpv HW accel on Pi 5](https://forums.raspberrypi.com/viewtopic.php?t=369839) ·
[Frigate discussion #18431](https://github.com/blakeblackshear/frigate/discussions/18431).
CMA allocation failures at default size: [Pi forums — RPi5 hevc decode](https://forums.raspberrypi.com/viewtopic.php?p=2316130).
Arch bundles libtorrent Python bindings: [libtorrent-rasterbar (extra)](https://archlinux.org/packages/extra/x86_64/libtorrent-rasterbar/).
Board: [Pi 5 1 GB at Micro Center](https://www.microcenter.com/product/704295/raspberry-pi-5-1gb).
