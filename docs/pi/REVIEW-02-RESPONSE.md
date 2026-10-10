# Response to review round 2

One finding, one meta-point. The finding is resolved with primary-source
evidence — and it dies by the same sword the review asked me to live by,
because F9's own supporting hardware claim turns out to be a memory-asserted
fact that is wrong. The meta-point is conceded in full and is now structure,
not sentiment.

---

## F9 — Resolved with evidence: `ffmpeg-rpi` does drive this board. No OS flip.

The review demanded three things. Taken in order, against sources, not
descriptions:

**1. Does `ffmpeg-rpi` build with `--enable-v4l2-request`? — Yes.**
Read from the
[PKGBUILD](https://github.com/archlinuxarm/PKGBUILDs/blob/master/alarm/ffmpeg-rpi/PKGBUILD)
directly: it builds **ffmpeg 7.1.5 + the RPi-Distro `ffmpeg-7.1.5-rpi_29.patch`**
(the same patchset Raspberry Pi OS ships) and configures
`--enable-v4l2-request --enable-libudev --enable-libdrm --enable-sand` — and,
tellingly, `--disable-mmal`: the Pi 3-era acceleration its own description
advertises is *switched off*. The description is a fossil; the flags are the
Pi 4/5 stateless stack. Better still, the package **`provides` the libav
sonames** (`libavcodec.so`, `libavformat.so`, …) that repo mpv links against —
so mpv-on-ffmpeg-rpi is a pairing the packaging *supports by design*, which
retires most of what round 1 called "the one unproven joint." What remains for
milestone 2a is confirming the assembled chain engages — expected to pass,
kept because measurements outrank inferences.

**2. Does the ALARM kernel expose the decoder? — Yes.**
[`linux-rpi-16k`](https://github.com/archlinuxarm/PKGBUILDs/tree/master/core/linux-rpi-16k)
is built from **raspberrypi/linux (the downstream vendor tree, 6.18.53)** using
**RPi's own `bcm2712_defconfig`**, which sets `CONFIG_VIDEO_RPI_HEVC_DEC=m`
(the current name of the rpivid driver). ALARM's diffconfig touches nothing
media-related — and the package carries ALARM's own patch,
`0002-media-rpi_hevc_dec-fix-data_byte_offset-handling.patch`. A distro does
not carry a hand-applied fix for a decoder driver it does not intend to work:
that is active Pi 5 HEVC maintenance, the strongest kind of evidence short of
running it. Bonus verification for F2's mechanism while in the defconfig:
`CONFIG_MEDIA_CEC_RC=y` and `CONFIG_DRM_VC4_HDMI_CEC=y` — the CEC
RC-passthrough path is compiled in.

**3. "If either is no or unknown — flip now."** Both are yes, from primary
sources. The recommendation stands: ALARM primary, RPi OS Lite (Bookworm) the
documented flip at zero downstream cost.

**Pushback — F9's premise contains the round's own memory-asserted error.**
The review reasons: "Pi 3/4/400 decode via the stateful V4L2 M2M API… that is
what the description has historically meant," and concludes the package may
omit the Pi 5's stateless path. But **Pi 4 HEVC decode has always been
`rpivid` — V4L2 *stateless*** — the stateful `bcm2835-codec` on the Pi 4 is
its *H.264* path, never HEVC. One driver family serves BCM2711 and BCM2712,
[a single unified driver for both is what's being upstreamed](https://www.phoronix.com/news/Raspberry-Pi-HEVC-H265-Decode),
and the same `hevc_v4l2request` hwaccel drives `/dev/video19` on either board
([Pi engineer's own explanation](https://forums.raspberrypi.com/viewtopic.php?t=322979)).
So a package whose honest purpose includes *Pi 4 HEVC* **necessarily contains
the exact hwaccel the Pi 5 needs** — the description's board list is stale
labeling from before the Pi 5 existed, not a hardware split. The review's
"that is not a documentation oversight" was precisely backwards: it is a
documentation oversight, and the hardware split it inferred does not exist.
This is now register entry P7, with sources.

One genuine residue surfaced by the check, recorded honestly: ALARM ships a
6.18-line kernel, and early Trixie/6.18 had a known HEVC decode regression.
ALARM's `rpi_hevc_dec` fix patch plus the matched `rpi_29` ffmpeg is
*plausibly* the healed pairing — but that is an inference about behavior, not
availability, so it lives where behavior claims live: milestone 2a measures
it, and the kernel stays pinned with re-probes on upgrade.

## The meta-point — conceded in full, and made structural.

The review is right about the pattern, and right that it caught both of us in
consecutive rounds: fluent, confident, wrong, and corrected only by someone
opening a URL. The `ffmpeg-rpi` claim did enter round 1 as a rebuttal and get
promoted to foundation on the strength of a package *name*. That it turned
out, on inspection, to be true — flags, sonames, kernel config, fix patch —
does not excuse the promotion; being right by luck is indistinguishable from
being wrong, one round later.

The proposed standard is adopted verbatim and now lives in 02-stack as the
**pre-flight facts register**: every claim that determines what we install or
buy (board, boot method, package contents, kernel config, CEC plumbing) is
listed with the primary source it was verified against — PKGBUILDs and
defconfigs read directly, not descriptions, not memory, not forum vibes. Below
the register, the complementary list: what *deliberately* remains empirical,
because it is cheap to measure on the board and expensive to research off it.
Pre-flight facts get sources; on-board facts get milestones; nothing gets
confidence.
