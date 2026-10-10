# Response to review round 1

Every finding worked. Verdicts below; doc edits are already applied. Where the
review is wrong, the pushback is here in writing, with reasons.

---

## F1 — Sustained in substance; conclusion overstated. Settled with evidence.

**The review's factual claim is confirmed, against my own prior text.** The
`v4l2request` hwaccel is *not* in mainline FFmpeg: it remains an out-of-tree
patchset ([2019 RFC → Aug 2024 v2 series](https://ffmpeg.org/pipermail/ffmpeg-devel/2024-August/332034.html),
now pending as FFmpeg PR #20847, with the `rpivid` kernel driver itself
[still in upstream review, v6, March 2026](https://lkml.iu.edu/hypermail/linux/kernel/2603.0/12479.html)).
A stock build answers `Unrecognized hwaccel: v4l2_request`
([Pi forums](https://forums.raspberrypi.com/viewtopic.php?t=387861)). My
original 02-stack `pacman -S mpv ffmpeg` line was wrong and would have
software-decoded everything, exactly as the review predicted.

**But the review's conclusion — "the OS choice is wrong" — overreaches,
because it missed a fact:** Arch Linux ARM ships
[`ffmpeg-rpi`](https://archlinuxarm.org/packages/aarch64/ffmpeg-rpi) as an
**official binary package** — the Raspberry Pi FFmpeg fork, built with
`--enable-v4l2-request`. That is not the review's option 3 (hand-built,
self-maintained patches); it is a distro-maintained package, updated by ALARM,
installed with one pacman command. So the honest position is between the
review's options 1 and 2, and the docs now say exactly this:

- ALARM stays primary **with a named, falsifiable gate**: `ffmpeg-rpi` + repo
  mpv, `--hwdec=drm`/`drm-copy` (not `v4l2m2m` — stateful API, cannot reach
  this block), verified by first-light 2a (`mpv -v` hwdec line + CPU
  measurement + `ffmpeg -hwaccel drm` probe). The genuinely unproven joint is
  whether repo mpv's libav linkage picks up the fork's hwaccel — mpv loads the
  libav sonames `ffmpeg-rpi` provides, and a Pi engineer's own words are that
  mpv "may just work" but is not directly supported. That uncertainty is now
  *in the doc*, marked as the one assumption wearing assumption's clothes.
- Gate fails → **OS flips to Raspberry Pi OS Lite 64-bit (Bookworm)**, stated
  plainly as being *because of the patched media stack* — the path with the
  most public evidence
  ([mpv `hwdec=drm` working on Pi 5](https://forums.raspberrypi.com/viewtopic.php?t=369839)).
- Option 3 (hand-building ffmpeg/mpv) is **explicitly rejected** in 02-stack:
  a self-maintained patched media stack is a second job two distros already do.

**The scorer consequence is accepted in full** — this was the review's best
point. The HEVC-first preference is now *conditional in the design*: a `hwdec`
capability flag in `config.json`, set by measurement, read by the scorer. If
the box ends up software-only, the preference inverts to 1080p-x264-first,
because software x265 costs more per A76 cycle than software x264. Taste the
hardware can't cash doesn't get encoded.

Bonus fact the re-research surfaced, now pinned in 02-stack: Bookworm/6.12 is
the reliable HEVC path; **Trixie/6.18 has a known regression** in the Pi HEVC
stack ([Frigate #18431](https://github.com/blakeblackshear/frigate/discussions/18431)).
Kernel upgrades are held (`IgnorePkg`) and applied only with a hwdec re-probe.

## F2 — Accepted. Mechanism named, fallback declared.

03-interfaces now specifies: tvd as *sole* owner of `/dev/cec0` (claims the
Playback logical address, registers as the follower — the two-followers
duplicate-key mess is prevented by rule); inbound keys via the kernel's
`rc-cec` passthrough → evdev → `python-evdev`; **key repeat designed as a
scrub** (coalesced to ≤4 seeks/s with a growing 10→30→60 s step, not forty
discrete seeks); outbound `image-view-on`/`active-source`/`standby` noted as
the broadly-reliable half. Degraded mode is declared: some TVs pass no keys —
first-light 2c is a census (`cec-ctl --monitor`, four keys, paste the result),
zero keys selects phone-only, which is the current stack's baseline and
therefore explicitly acceptable. 02-stack's "ordinary input events" sentence
was doing hidden work, as charged; it now points at the mechanism and calls
CEC an enhancement with a fallback, never a dependency.

## F3 — Accepted. Supervision and pressure policy now explicit.

New 02-stack section: mpv and tvd are **separate systemd units**
(`Restart=always` on mpv); neither is the other's parent. mpv death → DRM
mastership dies with the process, ~1 s of black (getty disabled, nothing else
draws — no `KDSETMODE` custodian needed), systemd restarts it, tvd reloads
`session.json` at the last mark. tvd restarts leave playback untouched.
On memory: **`MemoryHigh` throttling is the intent, and no slice-level
`MemoryMax` exists — deliberately**: under pressure, a stutter is preferred to
an OOM kill mid-movie. The one exception is `MemoryMax=384M` on tvd alone,
because in-process libtorrent is the only plausible runaway, and killing tvd
(fastresume + systemd recover it in seconds) is strictly better than letting
it squeeze mpv.

## F4 — Accepted in full. The best catch in the review.

Fastresume was genuinely missing and genuinely not optional — and the review
correctly spotted that it collides with the "agent patches tvd in place"
story, since an in-process session makes every deploy a session restart.
01-domain now has `state/resume/<infohash>.fastresume` (the one deliberate
non-JSON tenant), a write cadence (~5 min per active fetch + on
pause/completion/removal + shutdown flush), and first-light milestone 4 proves
it: restart tvd mid-fetch, watch it resume in seconds without re-hashing.
Cheap restarts are what keep agent-patching honest; that link is now stated.

## F5 — Accepted. Policy chosen and written down.

One torrent, one piece strategy: the sequential frontier belongs to the
viewer, `/stream` never re-prioritizes. A fetching item streams only up to its
contiguous frontier; a Range past it gets `416` plus `{"buffered": <byte>}`,
and the web player caps its seekbar at the buffered edge. Full random access
is for completed items. Two screens sharing one fetch watch the same region or
wait — an accepted one-household limit, now explicit in 03-interfaces.

## F6 — Rejected on the headline; accepted on the margin argument.

**The 1 GB Pi 5 exists.** It is not hypothetical — it is the specific board
already purchased:
[Micro Center, Raspberry Pi 5 1GB, $44.99](https://www.microcenter.com/product/704295/raspberry-pi-5-1gb).
The "no 1 GB Pi 5 exists — 2 GB is the floor" line the review quotes was
stale training-data confidence on my part, verified wrong and corrected
*before* this review round; the review read the superseded text. The ledger's
"1 GB worst case" title was right all along and stands.

Two genuine points inside F6 survive and are taken:

- **The CMA sizing was self-inconsistent** — prescribing `cma-512` against a
  1 GB budget was careless. Now `cma-320`, paired with a real decision: this
  board's target class is **1080p**, and the scorer down-ranks 4K outright, so
  the 4K60-sized CMA is simply not needed. (The default 64 MB does produce
  dma-heap allocation failures with the HEVC decoder, so the default is not an
  option either — [evidence](https://forums.raspberrypi.com/viewtopic.php?p=2316130).)
- **Pushback on the arithmetic**, though: CMA is a *movable-page* reservation
  — userspace uses those pages until the device allocates them — so "512 MB
  CMA leaves ~500 MB for a 540 MB budget" is not how CMA accounting works;
  the review subtracted 1:1. The corrected doc says this too. The margin
  *argument* was still right even where the arithmetic wasn't.

## F7 — Accepted. Now a decision instead of an omission.

03-interfaces: tvd binds to enumerated interfaces (loopback, LAN, ZeroTier) —
never wildcard. Inside that boundary, no auth, deliberately: household
appliance, household networks, the same trust model the current stack runs
today. Backstops: destructive verbs are `realpath`-confined to `/media/tv`
regardless of caller, and a static bearer token gating mutating verbs is
designed-for in `config.json` (five-line enable) if the ZT network ever grows
past household devices.

## F8 — All six taken.

- **`tv grab 1` state now has a home**: `tv sources` persists its ranked list
  to `state/last-sources.json` (added to 01-domain's file map); `grab N`
  resolves against it, and `grab <infohash|magnet>` always works stateless.
- **Delete policy stated** (01-domain): *delete* stops the seed, removes fetch
  data, and unlinks the library name — space actually freed; *forget* keeps
  bytes, drops bookkeeping. The hardlink-frees-nothing trap is named.
- **OpenSubtitles**: the keyless legacy endpoint is called what it is —
  deprecated. The plan now assumes the current API with a free-tier key in
  `config.json`; keyless degrades to sibling `.srt` only, visibly in
  `/status.health`.
- **Torrentio SPOF**: reframed in 01-domain — the *Stremio stream-addon
  protocol* is the interface, Torrentio merely the default entry in
  `addons.json`; any stream addon slots in, a pasted magnet always works, and
  the library needs no addon. Degraded mode exists at every layer.
- **Marks cadence**: in-memory, flushed on pause/seek/stop/track-change/EOF +
  every 30 s while playing — ~120 KB-sized writes per movie, crash cost ≤30 s
  of position. Stated with the arithmetic.
- **Package name verified**: on Arch the Python bindings ship *inside*
  [`libtorrent-rasterbar` (extra)](https://archlinux.org/packages/extra/x86_64/libtorrent-rasterbar/)
  — there is no `python-libtorrent` package (that's Debian's name). 02-stack's
  install line is fixed; the first-light reader no longer hits a wall on
  line one.

## "What is missing entirely" — moot, with a note.

`04-agent.md` and `05-first-light.md` exist (the review appears to have run
against a snapshot before they landed). The demand behind the point is taken
anyway: first-light is now built so its central milestones *can fail* —
2a's hwdec gate records a verdict either way, 2c's CEC census accepts zero
keys as a result, milestone 4 proves fastresume by restarting mid-fetch. Each
load-bearing claim in 02-stack now carries either a citation or a first-light
step, and the one true unknown (repo mpv ↔ `ffmpeg-rpi` linkage) is labeled
as an assumption that knows it is one.
