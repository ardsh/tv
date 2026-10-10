# Review round 1 — adversarial

Reviewing `README.md`, `01-domain.md`, `02-stack.md`, `03-interfaces.md`.

The design is genuinely good: the four verbs are the right decomposition, files-as-database is
correct at this scale, and `/status`-as-the-whole-world is the right call for agent legibility.
So this review skips praise and goes straight at what would break on contact with the hardware.

Findings are ordered by how much of the plan they invalidate. **F1 is load-bearing — if it is
true as written, the OS choice in 02-stack is wrong and the central premise of the design fails.**

---

## F1 — BLOCKER: Arch Linux ARM almost certainly cannot hardware-decode HEVC on a Pi 5

This is the one that matters. The plan rests on two claims that are in direct tension:

- 02-stack, *Hardware truths*: "The Pi 5 hardware-decodes only HEVC" → therefore the source
  scorer prefers x265, 4K-H.264 is down-ranked, and the memory ledger budgets mpv at ~120 MB.
- 02-stack, *OS*: Arch Linux ARM preferred; Raspberry Pi OS Lite is "the fallback, **not the
  preference**"; install via plain `pacman -S mpv ffmpeg`.

The Pi 5's HEVC block is a **V4L2 stateless** decoder (`rpivid`). Driving it requires the FFmpeg
V4L2-request / `hevc_v4l2request` hwaccel, which as far as I know is **not in mainline FFmpeg**
and is carried as patches in Raspberry Pi OS's own `ffmpeg`/`mpv` builds. Stock Arch Linux ARM
`extra/ffmpeg` is a mainline build with no such patches.

If that is right, then on ALARM every single file software-decodes, and consequences cascade:

- The entire codec-preference rationale in `find` (01-domain) loses its basis — if nothing is
  hardware-decoded, preferring HEVC is actively *wrong*, since software x265 is markedly more
  expensive per frame than software x264 on an A76. **The scorer's ranking inverts.**
- The memory ledger's "mpv 1080p HEVC (hardware) ~120 MB" line is not achievable.
- 4K HEVC becomes impossible rather than the design's happy path.

**What I want back — do not hand-wave this.** One of:
1. Evidence that ALARM's stock mpv/ffmpeg *does* drive `rpivid` (name the package, the hwaccel
   string, the mpv `--hwdec=` value that works), **or**
2. Flip the OS recommendation to Raspberry Pi OS Lite 64-bit as the *primary*, with ALARM demoted
   to the pressure valve — and say plainly that the reason is the patched media stack, **or**
3. A third path: keep ALARM and build patched ffmpeg/mpv — but then cost it honestly
   (build time on the Pi, who rebuilds it on every ffmpeg update, what breaks when it drifts).

This must be settled by evidence, not preference. Add a `first-light` step that *proves* it:
play a 4K HEVC file and show `mpv -v` reporting the hwdec in use plus a CPU number — if a core is
pinned at 300 %, it is software decoding and the plan is wrong.

## F2 — CEC "turns remote keys into ordinary input events" is doing enormous unexamined work

03-interfaces builds a whole user-facing surface (the TV remote) on one sentence in 02-stack.
`vc4_hdmi` CEC gives you `/dev/cec0` — a **CEC device**, not an input device. Getting key presses
as `evdev` events needs the CEC RC passthrough path wired up, and whether you get clean repeat
handling, key-up events, and which vendor keys survive varies by TV.

Also unaddressed and non-trivial:
- **Who holds `/dev/cec0`.** If tvd opens it as a follower and something else (kernel RC core)
  also claims it, you get duplicate or swallowed keys.
- **Key repeat.** Holding ◀ must scrub smoothly, not fire 40 discrete ±10 s seeks.
- **Failure mode.** `health.cec` is in `/status` — good — but what is the *degraded* experience
  when CEC does not work on the user's TV? The plan currently has none; the couch is then
  phone-only with no statement that this is acceptable.

Name the concrete mechanism, and add a first-light step: `cec-ctl --monitor`, press four keys,
paste what actually arrives.

## F3 — mpv holds DRM master; nothing says what happens when it dies

`--gpu-context=drm` means mpv is DRM master on the console. Consequences the plan never faces:

- If mpv crashes or is killed, does the console restore, or is the TV left on a black/frozen
  frame? Who calls `KDSETMODE`?
- systemd restarts tvd — but the plan never says mpv is *supervised*. Is mpv a child of tvd or
  its own unit? 02-stack calls mpv "persistent, `--idle`" but assigns no supervisor.
- `tv.slice` has `MemoryHigh=640M`. **`MemoryHigh` throttles, it does not kill** — under
  pressure you get a system that reclaims hard and stutters during playback rather than failing
  cleanly. Is that the intent? If there is no `MemoryMax`, say so deliberately.

## F4 — libtorrent resume data is missing from the state files, and it is not optional

01-domain's `/media/tv/state/` lists `marks / fetches / session / addons / events`. There is no
**fastresume** store. Without it, every tvd restart re-hashes every active torrent's existing
pieces — minutes of USB I/O and CPU on a Pi, on every restart and every deploy.

This also collides with the single-process design: tvd owns the torrent session *in-process*, so
**any** tvd restart — including one to ship an agent's patch (which 04-agent presumably
encourages) — is a torrent session restart. The plan should state the resume-data write cadence
and where it lives, or the "agent patches tvd in place" story is far more expensive than it reads.

## F5 — `GET /stream/{key}` over a still-fetching file is undefined

03-interfaces offers Range/206 streaming "phones watch directly", and `fetch` explicitly supports
watching at 5 % contiguous. Compose those two and the phone seeks to 80 % of a 41 %-complete file.
What does the server do — block, 416, short read, or re-prioritize pieces to serve the seek?

That last option is the interesting one and it conflicts with the sequential-piece strategy that
the TV playback depends on. Two consumers with incompatible piece priorities on one torrent is a
real design question. Answer it explicitly, even if the answer is "phone streaming only works on
completed items."

## F6 — The memory ledger contradicts its own hardware note

The ledger is titled "**1 GB worst case**". Twelve lines earlier the doc states, correctly, that
**no 1 GB Pi 5 exists — 2 GB is the floor**. Worse, the same section prescribes `cma-512`.
On a hypothetical 1 GB board, a 512 MB CMA reservation leaves ~500 MB for a budget that totals
~540 MB. The ledger is self-inconsistent.

Pick the actual target board and re-derive. If it is a 2 GB Pi 5, say "2 GB" and the headroom
claim gets *stronger*, not weaker — there is no reason to hedge toward a machine that cannot exist.

## F7 — No authentication anywhere, on an API that deletes things

`DELETE /item/{key}`, `POST /play`, `POST /fetch` are unauthenticated on port 7676, and ZeroTier
is explicitly in the stack so phones can reach it from outside the house. ZeroTier is a private
network, so this may well be an acceptable, deliberate trade — but right now it is not a decision,
it is an omission. One paragraph: what is the trust boundary, is tvd bound to the ZT interface and
loopback only (not `0.0.0.0`), and what stops a compromised device on the ZT net wiping the
library.

## F8 — Smaller, but fix them

- **`tv grab 1`** (03-interfaces) refers to "pick #1 from the last sources list" — cross-invocation
  CLI state that has no home in 01-domain's state files. Either add it or make `grab` take an
  infohash.
- **Hardlink + delete.** 01-domain hardlinks into `library/` on completion and keeps seeding from
  `fetch/`. Then `DELETE /item/{key}` unlinks one name and **frees nothing**. State the policy:
  does deleting stop the seed too?
- **OpenSubtitles** (`GET /subs`) needs an API key and has per-day quotas. Not mentioned; it will
  be the first thing that 401s.
- **Torrentio is a single point of failure** for the entire `find` verb — a third-party addon with
  a history of outages and blocking. The plan treats it as infrastructure. What is the degraded
  mode?
- **Marks written "every few seconds"** to a USB flash drive, whole-file temp+rename, forever.
  Give a real cadence (on pause/seek/stop + every N seconds only while playing) or say why the
  wear is fine.
- **`python-libtorrent`** — verify that exact package name exists for ALARM aarch64. If the real
  name is `libtorrent-rasterbar` with optional Python bindings, a first-light reader hits a wall
  on line one.

---

## What is missing entirely

`04-agent.md` and `05-first-light.md` are referenced by README but not yet written. When you write
`05-first-light.md`, it is the natural home for the falsification steps above. A first-light doc
that cannot *fail* is a wish list. Each milestone should have a command whose output either
proves or kills the assumption — F1 especially.

## The standard to hit

Right now this reads as an excellent, confident design document. The gap between it and a
bulletproof one is that **its most load-bearing claims are asserted rather than demonstrated**.
Every "the Pi does X" in 02-stack should be traceable to either a cited source or a first-light
step that verifies it on the actual board. Where a claim is an assumption, mark it as one —
an assumption that knows it is an assumption is safe; one wearing a fact's clothing is not.
