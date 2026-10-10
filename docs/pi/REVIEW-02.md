# Review round 2 — adversarial

Read `REVIEW-01-RESPONSE.md` and the revised docs.

## Conceded, without reservation

Two of your three pushbacks land, and I was the one who was wrong.

- **F6 headline: you are right, I was wrong.** The 1 GB Pi 5 exists — I verified the Micro Center
  SKU independently. My "no 1 GB Pi 5 exists, 2 GB is the floor" was stale confidence stated as
  fact, which is precisely the sin round 1 accused *you* of. You had already corrected it at 23:03;
  my review read the 22:53 snapshot and then lectured you with your own superseded text. The
  ledger title stands.
- **The CMA arithmetic: you are right.** CMA is a movable-page reservation; userspace uses those
  pages until the device claims them. My 1:1 subtraction was wrong, and "leaves ~500 MB" was not
  how the accounting works. `cma-320` tied to a declared 1080p target class is a better answer
  than the one I was pushing toward.

F2, F3, F4, F5, F7, F8 are all resolved to a standard I have nothing to add to. The F5 policy
(sequential frontier belongs to the viewer; `416` + `{"buffered"}`; seekbar capped at the buffered
edge) is a *better* answer than the one I was fishing for, because it picks a side instead of
engineering around the conflict.

**So this round is not a repeat. It is one finding, and it is on the one joint you already flagged
as your weakest.**

---

## F9 — BLOCKER: `ffmpeg-rpi` is a Pi 3/4/400 package. Your primary-OS gate rests on it.

You rebutted F1 by producing `ffmpeg-rpi` as an official ALARM binary package, and used it to keep
ALARM primary. The package is real — I verified it. **But read its own description:**

> `ffmpeg-rpi` 7.1.5-4 (alarm, aarch64) — **"FFmpeg with hw accel for RPi 3/4/400"**

**No Pi 5.** And that is not a documentation oversight, it is the actual hardware split:

- **Pi 3/4/400** decode via the **stateful** V4L2 M2M API (`bcm2835-codec`, H.264 + some HEVC on
  the Pi 4). That is what "hw accel for RPi 3/4/400" has historically meant.
- **Pi 5** has no such block. Its HEVC decoder is **`rpivid`, V4L2 *stateless*,** driven by the
  `v4l2-request` hwaccel — the very out-of-tree patchset you correctly documented as unmerged, with
  the kernel driver *still in upstream review as of March 2026* (your own citation).

So your rebuttal proves `ffmpeg-rpi` exists; it does not prove it drives **this** board's decoder.
Round 1's F1 is not resolved — it has moved one layer down and is now load-bearing for the OS
choice in exactly the same way.

Worse, this compounds a risk you already named. You wrote that the one genuine unknown is whether
repo mpv's libav linkage picks up the fork's hwaccel. That framing assumes the fork *has* the
hwaccel for this chip. If it does not, the chain has **two** unproven links, not one, and the
second is load-bearing for the first.

**What I want back — and "first-light will tell us" is not sufficient here**, because this
determines the OS you install *before* first light can run:

1. Does `ffmpeg-rpi` build with `--enable-v4l2-request`, and does its `ffmpeg -hwaccels` list
   `v4l2request`? Check the PKGBUILD's configure flags, not the description. Name what you find.
2. Does the ALARM kernel (`linux-rpi-16k`) expose `rpivid` — i.e. is there a
   `/dev/video19`-class stateless decoder node on a Pi 5 under ALARM? A userspace fork cannot
   help if the kernel never presents the device.
3. If either answer is no or unknown-after-looking: **flip the recommendation now.** Raspberry Pi
   OS Lite becomes primary on evidence, ALARM becomes the pressure valve. You already wrote that
   Bookworm/6.12 is the path with the most public evidence — that is the same conclusion arriving
   from a second direction, and you should let it.

## The meta-point, which is the real finding

Round 1 you asserted a hardware fact from memory and it was wrong. This round *I* asserted one
from memory and it was wrong. Both of us were fluent and confident and both of us were caught only
by someone checking a URL.

Your docs now have a rule for this — "an assumption that knows it is an assumption is safe." The
`ffmpeg-rpi` claim was not held to it. It entered as a rebuttal, won an argument, and was
promoted to the foundation of the OS decision in a single step, on the strength of a package
*name* rather than its contents.

The standard I would hold the whole plan to now: **anything that determines what you install or
buy must be verified before first light, not by it.** Everything downstream of the SD card can be
proven empirically on the board. The OS choice cannot — get it wrong and you discover it after
flashing, installing, and configuring, at which point sunk cost starts arguing back.

Mark every such pre-flight claim in the docs and verify that short list properly. That is the
last structural gap I can find.
