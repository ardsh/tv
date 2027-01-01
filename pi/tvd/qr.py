"""The way in for a phone: the page's address as a QR code, large on the black screen, small over a film that's been
paused for a while. Shown by mpv (osd-overlay, ASS)."""
import time

from .base import box, live
from .network import NET
from .menu import ass_text


N, DATA, CHECK = 25, 34, 10                    # version 2, level L: the smallest that holds any http://<IPv4>:<port>


def _times(a, b):
    """a · b in the field QR codes calculate in, GF(256)."""
    r = 0
    while b:
        r ^= a * (b & 1)
        a, b = a << 1 ^ 0x11D * (a >> 7), b >> 1
    return r


def _checked(words):
    """The data and its Reed-Solomon check words: read right even with a few squares wrong."""
    gen, root = [1], 1
    for _ in range(CHECK):
        gen = [a ^ _times(b, root) for a, b in zip(gen + [0], [0] + gen)]
        root = _times(root, 2)
    rest = list(words) + [0] * CHECK
    for i in range(len(words)):
        for j, g in reversed(list(enumerate(gen))):    # the first one last: it clears rest[i]
            rest[i + j] ^= _times(g, rest[i])
    return bytes(words) + bytes(rest[-CHECK:])


def qr(text):
    """Rows of squares, True = dark. Up to 32 bytes."""
    data = text.encode()
    words = int(f"0100{len(data):08b}{''.join(f'{b:08b}' for b in data)}0000", 2).to_bytes(len(data) + 2, "big")
    words += (b"\xec\x11" * DATA)[:DATA - len(words)]
    at = {}
    for i in range(N):                                                       # the two dotted lines
        at[6, i] = at[i, 6] = i % 2 == 0
    for mid_r, mid_c, size, light in ((3, 3, 4, (2, 4)), (3, N - 4, 4, (2, 4)), (N - 4, 3, 4, (2, 4)), (18, 18, 2, (1,))):
        for r in range(max(0, mid_r - size), min(N, mid_r + size + 1)):      # the three corners and the small one
            for c in range(max(0, mid_c - size), min(N, mid_c + size + 1)):
                at[r, c] = max(abs(r - mid_r), abs(c - mid_c)) not in light
    kind = [b == "1" for b in "111011111000100"]                             # level L, mask 0; twice, and a dark square
    at.update(zip([(8, c) for c in (0, 1, 2, 3, 4, 5, 7, 8)] + [(r, 8) for r in (7, 5, 4, 3, 2, 1, 0)], kind))
    at.update(zip([(r, 8) for r in range(N - 1, N - 8, -1)] + [(8, c) for c in range(N - 8, N)], kind))
    at[N - 8, 8] = True
    bits = iter("".join(f"{b:08b}" for b in _checked(words)) + "0" * 7)
    for i, right in enumerate([*range(N - 1, 6, -2), 5, 3, 1]):              # two columns at a time, up and down by turns
        for r in range(N) if i % 2 else reversed(range(N)):
            for c in (right, right - 1):
                if (r, c) not in at:
                    at[r, c] = (next(bits) == "1") ^ ((r + c) % 2 == 0)
    return [[at[r, c] for c in range(N)] for r in range(N)]


def draw(addr, wifi, size, words, mid, y0):
    """ASS of the code, from y0 down and with its middle at x = mid, on a light card (phones need the margin)."""
    side, edge = N * size, 4 * size
    x0, below = mid - side // 2, y0 + side + edge
    box_at = lambda x, y, w, h: f"m {x} {y} l {x + w} {y} {x + w} {y + h} {x} {y + h}"
    shape = lambda col, path: f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H{col}&\\p1}}{path}{{\\p0}}"
    line = lambda y, fs, col, text: f"{{\\an8\\pos({mid},{y})\\fs{fs}\\bord0\\shad0\\1c&H{col}&}}{text}"
    dark = " ".join(box_at(x0 + c * size, y0 + r * size, size, size) for r, row in enumerate(qr(addr)) for c, on in enumerate(row) if on)
    return "\n".join([shape("D8D8D8", box_at(x0 - edge, y0 - edge, side + 2 * edge, side + 2 * edge)), shape("000000", dark)] + words * [
        line(below + 24, 42, "D8D8D8", "Scan to use your phone as the remote"),
        line(below + 80, 32, "909090", addr.removeprefix("http://") + (f"   ·   Wi-Fi: {ass_text(wifi)}" if wifi else ""))])


# When, how large (pixels a square), with words?, and where: it moves every 5 minutes, as a picture that stays burns into some TVs.
BLACK = 1.5, 20, True, ((960, 250), (360, 250), (1560, 250))     # a good quarter of the width. Not at once: the next episode may follow
PAUSED = 180, 10, False, ((1700, 95), (1700, 590))               # small, at the right edge, above the subtitles


def watch_idle(player):
    """Background: the code is there while the screen is black or a film has been paused for long, and gone at once
    when that ends. Never with the menu, nor in the first moment after it: what was picked there may be starting."""
    seen, shown, kind, since = 0, None, None, 0
    while True:
        seen = live.wait(seen, 1)
        mpv, t = player.mpv.sock, time.monotonic()     # another mpv: it restarted, and shows nothing of ours
        now = {"playing": None, "paused": PAUSED}.get(player.session.get("state"), BLACK)
        if now is not kind:
            kind, since = now, t
        want = (mpv,)
        if kind:
            wait, size, words, places = kind
            if box.menu and box.menu.is_open:
                since = max(since, t + 1.5 - wait)
            still = t - since - wait
            if still >= 0 and NET.get("addr"):
                want = mpv, NET["addr"], NET.get("wifi"), size, words, *places[int(still // 300) % len(places)]
        if want == shown or not mpv:
            continue
        try:
            player.mpv.cmd("osd-overlay", 62, *(("ass-events", draw(*want[1:])) if want[1:] else ("none", "")), 1920, 1080, 0)
            shown = want
        except (ConnectionError, RuntimeError, OSError):    # mpv restarting: the next look does it
            pass
