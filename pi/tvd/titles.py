"""Which title is this file? Its catalog entry and its picture."""
import hashlib, os, re, subprocess, threading, time

from .base import box, read_json, run, THUMBS, write_json
from .text import EPISODE_RE, pretty_name
from .library import locate


_lib_ids = None
_lib_pending = {}
_lib_lock = threading.Lock()


def lib_id(ref, key):
    """Catalog id for a show folder or a film key, so a library poster opens the full
    title page. Grabs know it; anything else is looked up once in the background
    (cached in state/library-ids.json; None = looked, no match)."""
    global _lib_ids
    with _lib_lock:
        if _lib_ids is None:
            _lib_ids = read_json("library-ids.json", {})
        if ref in _lib_ids:
            return _lib_ids[ref]
        v = box.fetcher.by_key(key) if box.fetcher else None
        if v and (v.get("identity") or {}).get("id"):
            _lib_ids[ref] = v["identity"]["id"]
            write_json("library-ids.json", _lib_ids)
            return _lib_ids[ref]
        if not _lib_pending:
            threading.Thread(target=_lib_lookup, daemon=True).start()
        _lib_pending[ref] = key
    return None


def _lib_lookup():
    time.sleep(0.5)                    # let a page's worth of refs queue up
    while True:
        with _lib_lock:
            if not _lib_pending:
                return
            ref, key = next(iter(_lib_pending.items()))
        try:
            found = identity_for(key)[0]["id"]
        except FileNotFoundError:
            found = None               # no catalog match: don't ask again
        except Exception:  # noqa: BLE001 — offline or catalog down: ask again next time
            with _lib_lock:
                _lib_pending.clear()
            return
        with _lib_lock:
            _lib_pending.pop(ref, None)
            _lib_ids[ref] = found
            write_json("library-ids.json", _lib_ids)


def lib_refs_for(tid):
    """Library show folders / film keys known to be catalog id tid."""
    with _lib_lock:
        return [r for r, i in (_lib_ids or read_json("library-ids.json", {})).items() if i == tid]


def identity_for(key):
    """What a key *is* (imdb id, season, episode), for subtitle lookup. Grabs recorded
    it; a plain library file is matched by its cleaned name (+ year) against Cinemeta."""
    rec = box.fetcher.by_key(key) if box.fetcher else None
    if rec and (rec.get("identity") or {}).get("id"):
        return rec["identity"], rec.get("name")
    if not key.startswith("file:"):
        raise ValueError("subtitles need a library or fetched item")
    base = os.path.basename(key[5:])
    name = pretty_name(base)
    year = re.search(r"\((\d{4})\)$", name)
    ep = EPISODE_RE.search(base)
    q = re.sub(r"\s*\(\d{4}\)$|\s*S\d+E\d+.*$", "", name)
    if ep and q == name:
        q = re.sub(r"\s*S\d+E\d+.*$", "", name)
    norm = lambda t: re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()
    found = [h for h in box.catalog.find(q) if h["type"] == ("series" if ep else "movie")]
    hits = [h for h in found if norm(h["name"]) == norm(q)]   # a wrong match is worse than none
    if year:
        hits = [h for h in hits if str(h.get("year") or "").startswith(year[1])] or hits
        if not hits:                   # 'Name: Subtitle (2026)' vs 'Name (2026)': same year, same start
            hits = [h for h in found if str(h.get("year") or "").startswith(year[1])
                    and (norm(h["name"]).startswith(norm(q)) or norm(q).startswith(norm(h["name"])))]
    if not hits:
        raise FileNotFoundError(f"no catalog match for '{q}'")
    ident = {"id": hits[0]["id"], "type": hits[0]["type"], "name": hits[0]["name"]}
    if ep:
        ident.update(season=int(ep[1]), episode=int(ep[2]))
    return ident, os.path.splitext(base)[0]


_idents = {}


def poster_for(key):
    """A poster URL for a key, or a frame grabbed from the file. Name matches are
    remembered in state/idents.json so the catalog is asked once per item."""
    if key.startswith("url:"):
        return None
    if not _idents:
        _idents.update(read_json("idents.json", {}))
    if key not in _idents:
        rec = box.fetcher.by_key(key) if box.fetcher else None
        try:
            ident = rec["identity"] if rec and (rec.get("identity") or {}).get("id") else identity_for(key)[0]
            poster = ident.get("poster")
            if not poster:
                poster = box.catalog.meta(ident["id"], ident.get("type")).get("poster")
        except Exception:  # noqa: BLE001 — no match: fall back to a frame
            poster = None
        _idents[key] = poster
        write_json("idents.json", _idents)
    return _idents[key]


FRAMES = threading.BoundedSemaphore(2)  # a plugged-in disk is hundreds of new cards: two ffmpegs at a time


def frame_for(key):
    """One frame ~10 % in, 480 px wide, cached under thumbs/."""
    path = locate(key)
    out = f"{THUMBS}/{hashlib.sha1(key.encode()).hexdigest()[:16]}.jpg"
    if os.path.exists(out):
        return out
    with FRAMES:
        if os.path.exists(out):                # made while this request waited
            return out
        os.makedirs(THUMBS, exist_ok=True)
        try:
            dur = float(run("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path) or 0)
        except ValueError:
            dur = 0
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(int(dur * 0.1)), "-i", path, "-frames:v", "1",
                        "-vf", "scale=480:-2", "-q:v", "5", out + ".tmp.jpg"], timeout=60, check=True)
        os.replace(out + ".tmp.jpg", out)
    return out
