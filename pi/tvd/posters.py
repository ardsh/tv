"""Pictures and rows for Browse on the TV, kept on disk so that it opens at once."""
import hashlib, os, re, subprocess, threading, time
import urllib.request

from .base import box, event, read_json, STATE, write_json
from .network import online


# mpv draws images given as raw BGRA files (overlay-add), on top of the menu's ASS layer
# (osd.c renders OSDTYPE_EXTERNAL2 after EXTERNAL). Each poster is fetched once, scaled
# and converted with ffmpeg, and kept under state/posters/.
POSTER_W, POSTER_H = 240, 360          # 2 rows of 7 (2026-10-22/23: 3 rows of 10 were too small)
POSTERS = f"{STATE}/posters"


def poster_file(url):
    return f"{POSTERS}/{hashlib.sha1(url.encode()).hexdigest()[:16]}-{POSTER_W}x{POSTER_H}.bgra"


class PosterFetcher:
    """Fetches posters in the background, newest requests first; calls on_ready after each."""

    def __init__(self):
        self.want, self.busy, self.lock = [], set(), threading.Lock()
        self.on_ready = None
        for i in range(3):
            threading.Thread(target=self._work, daemon=True, name=f"poster-{i}").start()

    def ask(self, urls):
        with self.lock:
            for u in reversed(urls):
                if u and u not in self.busy and not os.path.exists(poster_file(u)):
                    if u in self.want:
                        self.want.remove(u)
                    self.want.append(u)              # newest at the end: popped first

    def _work(self):
        while True:
            with self.lock:
                u = self.want.pop() if self.want else None
                if u:
                    self.busy.add(u)
            if not u:
                time.sleep(0.2)
                continue
            try:
                os.makedirs(POSTERS, exist_ok=True)
                out = poster_file(u)
                req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0 tvd/1"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    img = r.read(4 << 20)
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "image2pipe", "-i", "-",
                                "-vf", f"scale={POSTER_W}:{POSTER_H}:force_original_aspect_ratio=increase,"
                                       f"crop={POSTER_W}:{POSTER_H},format=bgra",
                                "-f", "rawvideo", out + ".tmp"], input=img, capture_output=True, timeout=20, check=True)
                os.replace(out + ".tmp", out)
                if self.on_ready:
                    self.on_ready()
            except Exception:  # noqa: BLE001 — no poster: the card shows its name instead
                pass
            finally:
                with self.lock:
                    self.busy.discard(u)


POSTER_Q = PosterFetcher()
# Browse rows kept on disk (2026-10-22): the menu opens at once from the last copy, even
# right after a restart, and a copy older than an hour is refreshed in the background.
SHELF_FRESH = 3600


def _shelf_file(genre):
    return f"browse-{re.sub(r'[^a-z0-9]+', '-', genre.lower()).strip('-')}.json" if genre else "browse.json"


def cached_shelves(genre=None):
    """(rows, age in seconds) from disk, or (None, None)."""
    c = read_json(_shelf_file(genre), None)
    if not isinstance(c, dict) or not c.get("rows"):
        return None, None
    return c["rows"], time.time() - c.get("at", 0)


def fetch_shelves(genre=None):
    rows = box.catalog.discover(genre)
    if rows:
        write_json(_shelf_file(genre), {"at": time.time(), "rows": rows})
    return rows


def warm_browse(per_row):
    """Keep Popular & new (and the first posters of every row) ready: once online, then every 6 h."""
    time.sleep(60)
    while True:
        try:
            if online():
                rows = fetch_shelves()
                POSTER_Q.ask([c.get("poster") for r in rows for c in r["titles"][:per_row] if c.get("poster")])
        except Exception as e:  # noqa: BLE001 — offline or a catalog down: next round
            event("browse.warm_failed", error=str(e)[:200])
        time.sleep(6 * 3600)
