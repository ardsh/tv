"""The way in for a phone: the page's address as a QR code, large on the black screen, small over a paused
film; and the way onto the Pi's own Wi-Fi while that's on. Shown by mpv (osd-overlay, ASS)."""
import time

from .base import box, live
from .network import NET
from .text import ass_text


# (squares a side, bytes of data, check bytes) of versions 2 to 5 at level L: one block each, one small square
VERSIONS = (25, 34, 10), (29, 55, 15), (33, 80, 20), (37, 108, 26)


def _times(a, b):
    """a · b in the field QR codes calculate in, GF(256)."""
    r = 0
    while b:
        r ^= a * (b & 1)
        a, b = a << 1 ^ 0x11D * (a >> 7), b >> 1
    return r


def _checked(words, check):
    """The data and its Reed-Solomon check words: read right even with a few squares wrong."""
    gen, root = [1], 1
    for _ in range(check):
        gen = [a ^ _times(b, root) for a, b in zip(gen + [0], [0] + gen)]
        root = _times(root, 2)
    rest = list(words) + [0] * check
    for i in range(len(words)):
        for j, g in reversed(list(enumerate(gen))):    # the first one last: it clears rest[i]
            rest[i + j] ^= _times(g, rest[i])
    return bytes(words) + bytes(rest[-check:])


def qr(text):
    """Rows of squares, True = dark. Up to 106 bytes."""
    data = text.encode()
    N, room, check = next(v for v in VERSIONS if v[1] >= len(data) + 2)
    words = int(f"0100{len(data):08b}{''.join(f'{b:08b}' for b in data)}0000", 2).to_bytes(len(data) + 2, "big")
    words += (b"\xec\x11" * room)[:room - len(words)]
    at = {}
    for i in range(N):                                                       # the two dotted lines
        at[6, i] = at[i, 6] = i % 2 == 0
    for mid_r, mid_c, size, light in ((3, 3, 4, (2, 4)), (3, N - 4, 4, (2, 4)), (N - 4, 3, 4, (2, 4)), (N - 7, N - 7, 2, (1,))):
        for r in range(max(0, mid_r - size), min(N, mid_r + size + 1)):      # the three corners and the small one
            for c in range(max(0, mid_c - size), min(N, mid_c + size + 1)):
                at[r, c] = max(abs(r - mid_r), abs(c - mid_c)) not in light
    kind = [b == "1" for b in "111011111000100"]                             # level L, mask 0; twice, and a dark square
    at.update(zip([(8, c) for c in (0, 1, 2, 3, 4, 5, 7, 8)] + [(r, 8) for r in (7, 5, 4, 3, 2, 1, 0)], kind))
    at.update(zip([(r, 8) for r in range(N - 1, N - 8, -1)] + [(8, c) for c in range(N - 8, N)], kind))
    at[N - 8, 8] = True
    bits = iter("".join(f"{b:08b}" for b in _checked(words, check)) + "0" * 7)
    for i, right in enumerate([*range(N - 1, 6, -2), 5, 3, 1]):              # two columns at a time, up and down by turns
        for r in range(N) if i % 2 else reversed(range(N)):
            for c in (right, right - 1):
                if (r, c) not in at:
                    at[r, c] = (next(bits) == "1") ^ ((r + c) % 2 == 0)
    return [[at[r, c] for c in range(N)] for r in range(N)]


LINES = (24, 42, "D8D8D8"), (80, 32, "A0A0A0")                                    # below a code: how far, font size, colour
CLOCK = (4, 130, "808080"), (150, 30, "606060")                                   # below a dim one: the time, and the number
STEPS = (20, 42, "FFFFFF"), (74, 42, "FFFFFF"), (136, 32, "B0B0B0"), (180, 32, "B0B0B0")


def draw(heading, codes, part, width, y0, dim=False):
    """ASS: a heading, and the codes about `width` wide and with their top at y0. A code: what it says, the x of its
    middle, and the lines below it. It's on a light card (phones need the margin). part: a bar, full at 1.
    dim: for a room where nobody looks; a phone still reads it."""
    box_at = lambda x, y, w, h: f"m {x} {y} l {x + w} {y} {x + w} {y + h} {x} {y + h}"
    shape = lambda col, path: f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H{col}&\\p1}}{path}{{\\p0}}"
    line = lambda x, y, fs, col, text: f"{{\\an8\\pos({x},{y})\\fs{fs}\\bord2\\shad0\\1c&H{col}&}}{ass_text(text)}"
    if part is not None:
        return "\n".join([line(960, 460, 50, "FFFFFF", heading), shape("404040", box_at(660, 550, 600, 10)),
                          shape("D8D8D8", box_at(660, 550, int(600 * part), 10))])
    ev = [line(960, y0 - 140, 50, "FFFFFF", heading)]
    for text, mid, *words in codes:
        rows = qr(text)
        size = width // len(rows)
        side, edge, x0 = len(rows) * size, 4 * size, mid - len(rows) * size // 2
        ev += [shape("686868" if dim else "D8D8D8", box_at(x0 - edge, y0 - edge, side + 2 * edge, side + 2 * edge)),
               shape("000000", " ".join(box_at(x0 + c * size, y0 + r * size, size, size)
                                        for r, row in enumerate(rows) for c, on in enumerate(row) if on))]
        ev += [line(mid, y0 + width + width // 6 + dy, fs, col, w) for w, (dy, fs, col) in zip(words, CLOCK if dim else STEPS if len(words) > 2 else LINES)]
    return "\n".join(ev)


# When, how wide, and where: it moves every 5 minutes, as a picture that stays burns into some TVs.
BLACK = 1.5, 500, ((960, 250), (360, 250), (1560, 250))     # a good quarter of the width. Not at once: the next episode may follow
IDLE = 600                                                  # black for so long: small and dim, with the time. So the TV is seen to be on
PAUSED = 3, 250, ((1700, 95), (1700, 590))                  # small, at the right edge, above the subtitles, without words
SETUP = 0, 430, ((960, 240), (760, 270), (1160, 210))       # no Wi-Fi: what we do about it, or the code for the Pi's own (hotspot.py)


def watch_idle(player):
    """Background: the code is there while the screen is black or a film is paused, and gone at once
    when that ends. Never with the menu, nor in the first moment after it: what was picked there may be starting."""
    seen, shown, kind, since = 0, None, None, 0
    while True:
        seen = live.wait(seen, 1)
        mpv, t = player.mpv.sock, time.monotonic()     # another mpv: it restarted, and shows nothing of ours
        now = {"playing": None, "paused": PAUSED}.get(player.session.get("state"), BLACK)
        sign = now and box.hotspot and box.hotspot.sign()
        now = SETUP if sign else now
        if now is not kind:
            kind, since = now, t
        want = (mpv,)
        if kind:
            wait, width, places = kind
            if box.menu and box.menu.is_open:
                since = max(since, t + 2.5 - wait)     # 1.5 s after it closes: we may see that up to 1 s late
            still = t - since - wait
            x, y = places[int(still // 300) % len(places)]
            if still >= 0 and sign:
                want = mpv, sign[0], tuple((code, x, *words) for code, *words in sign[1]), sign[2], width, y
            elif still >= 0 and NET.get("addr"):
                number = NET["addr"].removeprefix("http://") + (f"   ·   Wi-Fi: {NET['wifi']}" if NET.get("wifi") else "")
                idle = kind is BLACK and still > IDLE
                want = mpv, "", ((NET["addr"], x, *((time.strftime("%H:%M"), number) if idle else ("Scan to use your phone as the remote", number) if kind is BLACK else ())),), None, width // 2 if idle else width, y, idle
        if want == shown or not mpv:
            continue
        try:
            player.mpv.cmd("osd-overlay", 62, *(("ass-events", draw(*want[1:])) if want[1:] else ("none", "")), 1920, 1080, 0)
            shown = want
        except (ConnectionError, RuntimeError, OSError):    # mpv restarting: the next look does it
            pass
