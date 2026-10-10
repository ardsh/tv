# Review verdict — plan accepted

Two adversarial rounds (`REVIEW-01.md`, `REVIEW-02.md`) and their responses.
Stopping criterion: stop when the plan is *defended* rather than absorbed. Met.

## Scoreboard

| Round | Reviewer findings | Outcome |
|---|---|---|
| 1 | F1–F8 (8 findings, 1 blocker) | 6 accepted outright, 1 accepted-in-substance with the conclusion rebutted, 1 rejected on the headline |
| 2 | F9 (1 blocker) + meta-point | Blocker **refuted with primary sources**; meta-point accepted and made structural |

## Where the reviewer was wrong — verified independently

1. **"No 1 GB Pi 5 exists."** False. The 1 GB SKU is real and is the board in question. This was
   stale confidence asserted as fact, and round 1 lectured the plan using text the plan had
   already corrected.
2. **CMA arithmetic.** Subtracting a CMA reservation 1:1 from available RAM is wrong; CMA pages
   are movable and serve userspace until the device claims them.
3. **"Pi 3/4/400 means stateful V4L2 M2M, so the package may omit the Pi 5's stateless path."**
   False, and the load-bearing error of round 2. Pi 4 HEVC has always been `rpivid` / V4L2
   *stateless*; `bcm2835-codec` is the Pi 4's **H.264** path. One driver family serves BCM2711 and
   BCM2712, so a package supporting Pi 4 HEVC necessarily carries the hwaccel the Pi 5 needs.
   The `ffmpeg-rpi` description is stale labeling, not a hardware split.

## What the plan proved, against sources

Verified independently by the reviewer, not taken on trust:

- `ffmpeg-rpi` 7.1.5-4 (alarm/aarch64) PKGBUILD configures **`--enable-v4l2-request`**,
  `--enable-libdrm`, `--enable-sand`, and **`--disable-mmal`** — the Pi 3-era path its own
  description advertises is switched off — applying RPi-Distro's `ffmpeg-7.1.5-rpi_29.patch`,
  the same patchset Raspberry Pi OS ships.
- It `provides` the libav sonames repo mpv links against, so the mpv pairing is supported by
  packaging design rather than by luck.
- `linux-rpi-16k` builds from the vendor tree with RPi's `bcm2712_defconfig`
  (`CONFIG_VIDEO_RPI_HEVC_DEC=m`) and carries ALARM's own `rpi_hevc_dec` fix patch — active Pi 5
  HEVC maintenance.

**Conclusion: ALARM stays primary. No OS flip.** RPi OS Lite (Bookworm) remains the documented
fallback at zero downstream cost.

## What this exercise actually established

Both reviewer and author asserted a hardware fact from memory, confidently, and were wrong — in
consecutive rounds, each caught only by opening a URL. That is the finding with the longest shelf
life, and the plan's response to it is the right one: the **pre-flight facts register** in
`02-stack.md`, separating claims that must be verified *before* flashing (board, boot method,
package contents, kernel config, CEC plumbing — each cited to a PKGBUILD or defconfig read
directly) from claims that are cheap to measure *on* the board and therefore belong to first
light.

Pre-flight facts get sources. On-board facts get milestones. Nothing gets confidence.

## Open residue — deliberate, not overlooked

- ALARM ships a 6.18-line kernel; early 6.18 had a known Pi HEVC regression. ALARM's fix patch
  plus the matched `rpi_29` ffmpeg is *plausibly* the healed pairing, but that is an inference
  about behavior — so it is a measurement in milestone 2a, with the kernel pinned and re-probed
  on upgrade. Correctly classified.
- Whether the assembled mpv → ffmpeg-rpi → rpivid chain engages end to end. Expected to pass;
  kept as a measurement because measurements outrank inferences.

Nothing further to press. The remaining unknowns are the ones that can only be closed by
powering on the board.
