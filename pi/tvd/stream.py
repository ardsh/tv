"""A film over HTTP: for phones, and for mpv while it's still downloading."""
import os, re, time

from .base import box
from .server import Reply

STALL = 300                        # seconds the TV's player waits without new data before the film counts as cut off


def send_film(rq, path, rec=None, wait=False):
    """Range/206. A still-fetching file goes up to its contiguous frontier: phones get
    416 {"buffered"} past it; the TV's mpv (wait) is held until the pieces arrive, with
    deadlines on exactly the pieces it is waiting for."""
    size = rec["size"] if rec else os.path.getsize(path)
    coming = rec and rec.get("state") == "fetching"
    rng = re.fullmatch(r"bytes=(\d*)-(\d*)", rq.headers.get("Range", ""))
    start, end = 0, size - 1
    if rng:
        if rng[1]:
            start, end = int(rng[1]), int(rng[2]) if rng[2] else size - 1
        else:
            start = max(0, size - int(rng[2]))
    if start >= size:
        return Reply(b"", code=416, headers={"Content-Range": f"bytes */{size}"})
    end = min(end, size - 1)
    if coming and not wait:
        buffered = box.fetcher.frontier(rec)
        if start >= buffered:
            return Reply({"ok": False, "buffered": buffered}, code=416)
        end = min(end, buffered - 1)
    left = end - start + 1
    rq.start(206 if rng else 200, {"Content-Type": "video/x-matroska" if path.endswith(".mkv") else "video/mp4",
                                   "Accept-Ranges": "bytes", "Content-Length": left,
                                   **({"Content-Range": f"bytes {start}-{end}/{size}"} if rng else {})})
    if rq.command == "HEAD":
        return None
    sent = _as_it_comes(rq, path, rec, start, left) if coming else _whole(rq, path, start, left)
    if sent < left:                          # shorter than promised: only the end of the connection says so
        rq.close_connection = True
    return None


def _whole(rq, path, start, left):
    with open(path, "rb") as f:
        return rq.connection.sendfile(f, start, left)        # the kernel copies it; Python never holds it


def _as_it_comes(rq, path, rec, start, left):
    pos, end, stalled, f = start, start + left, None, None
    try:
        while pos < end:
            n = min(1 << 20, end - pos)
            if rec.get("state") == "fetching":
                rec = box.fetcher.by_key(f"file:{rec['dest']}") or rec      # it may finish mid-read
                ready = box.fetcher.ready(rec, pos)
                if ready <= 0:
                    stalled = stalled or time.time()
                    if time.time() - stalled > STALL or rec["hash"] not in box.fetcher.records:
                        break
                    box.fetcher.want(rec, pos)
                    time.sleep(0.25)
                    continue
                stalled = None
                n = min(n, ready)
            f = f or open(path, "rb")
            f.seek(pos)
            chunk = f.read(n)
            if not chunk:
                break
            rq.wfile.write(chunk)
            pos += len(chunk)
    finally:
        if f:
            f.close()
    return pos - start
