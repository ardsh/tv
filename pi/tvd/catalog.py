"""Titles, episodes and ranked sources, from Stremio addons (plain HTTP + JSON)."""
import json, math, os, re, threading, time
import urllib.error, urllib.request
from urllib.parse import quote, urlparse

from .base import box, event, now, STATE, write_durable, write_json
from .text import clean, EPISODE_RE
from .library import library, show_dir
from .titles import lib_refs_for


_cache = {}


def http_json(url, ttl=0, timeout=15):
    hit = _cache.get(url)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    req = urllib.request.Request(url, headers={"User-Agent": "tvd/1 (+https://github.com/)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.load(r)
    if ttl:
        _cache[url] = (time.time(), data)
    return data


def kept_json(url, name, ttl):
    """http_json kept on the disk (state/meta/<name>.json): the copy at once, and a new one
    fetched behind it when it's older than ttl. Waits for the internet only the first time."""
    path = f"{STATE}/meta/{name}.json"
    try:
        old = time.time() - os.path.getmtime(path) > ttl
        with open(path, "rb") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = None

    def fetch():
        try:
            new = http_json(url)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            try:
                write_durable(path, json.dumps(new, ensure_ascii=False).encode(), backup=False)
            except FileNotFoundError:          # someone else asked for it at the same moment, and was first
                pass
            return new
        finally:
            _fetching.discard(path)
    if data is None:
        return fetch()
    if old and path not in _fetching:
        _fetching.add(path)

        def behind():
            try:
                fetch()
            except (OSError, ValueError):          # offline: the copy will do
                pass
        threading.Thread(target=behind, daemon=True).start()
    return data


_fetching = set()


def title_card(m):
    return {"id": m.get("imdb_id") or m.get("id"), "type": m.get("type"), "name": m.get("name"),
            "year": m.get("releaseInfo") or m.get("year"), "poster": m.get("poster"),
            "rating": m.get("imdbRating")}


class Catalog:
    """Cinemeta for titles; any Stremio stream addon for sources. Plain HTTP + JSON."""

    def __init__(self, cfg):
        self.cfg = cfg

    @property
    def base(self):
        return self.cfg["addons"]["catalog"].rstrip("/")

    def _parallel(self, fns):
        out = [None] * len(fns)

        def run(i, fn):
            try:
                out[i] = fn()
            except Exception as e:  # noqa: BLE001 — one slow addon must not sink the answer
                out[i] = e
        ts = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(fns)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(20)
        return out

    def find(self, q):
        qq = quote(q.strip())
        res = self._parallel([lambda t=t: http_json(f"{self.base}/catalog/{t}/top/search={qq}.json", ttl=600)
                              for t in ("movie", "series")])
        movies, series = [r.get("metas", []) if isinstance(r, dict) else [] for r in res]
        cards = [title_card(m) for pair in zip(movies + [None] * len(series), series + [None] * len(movies))
                 for m in pair if m]        # interleave: the best movie and best series both surface
        exact = q.strip().lower()
        cards.sort(key=lambda c: (c["name"] or "").lower() != exact)
        return cards[:30]

    def rows(self):
        """One row per catalog in every manifest of addons.catalogs. Catalogs that
        need input we can't give are skipped; genre/search/skip are optional enough
        (Cinemeta's "New" lists a required genre, but the bare endpoint answers)."""
        manifests = self._parallel([lambda u=u: http_json(u, ttl=24 * 3600)
                                    for u in self.cfg["addons"].get("catalogs", [])])
        rows = []
        for url, m in zip(self.cfg["addons"].get("catalogs", []), manifests):
            if not isinstance(m, dict):
                event("find.addon_failed", addon=urlparse(url).netloc, error=str(m))
                continue
            base = url.rsplit("/manifest.json", 1)[0]
            for c in m.get("catalogs", []):
                if c.get("type") not in ("movie", "series"):
                    continue
                if any(e.get("isRequired") and e.get("name") not in ("genre", "search", "skip")
                       for e in c.get("extra", [])):
                    continue
                genres = next((e.get("options") or [] for e in c.get("extra", []) if e.get("name") == "genre"), [])
                rows.append({"base": base, "addon": m.get("name"), "type": c["type"], "id": c["id"], "genres": genres,
                             "name": " ".join((c.get("name") or c["id"]).split())})
        return rows

    def genres(self):
        seen = []
        for r in self.rows():
            if r["id"] in ("top", "imdbRating"):            # "year" lists years, not genres
                seen += [g for g in r["genres"] if g not in seen]
        return seen

    def discover(self, genre=None):
        rows = self.rows()
        if genre:                      # only catalogs that can filter by it; "New" lists years
            rows = [r for r in rows if genre in r["genres"] and r["id"] != "year"]
        extra = f"/genre={quote(genre)}" if genre else ""
        res = self._parallel([lambda r=r: http_json(f"{r['base']}/catalog/{r['type']}/{r['id']}{extra}.json", ttl=6 * 3600)
                              for r in rows])
        out = []
        for r, d in zip(rows, res):
            titles = [title_card(m) for m in (d.get("metas", []) if isinstance(d, dict) else [])
                      if (m.get("imdb_id") or m.get("id") or "").startswith("tt")][:40]
            if titles:
                for t in titles:
                    t["type"] = t["type"] or r["type"]
                out.append({"shelf": f"{r['name']} · {'Movies' if r['type'] == 'movie' else 'Series'}",
                            "addon": r["addon"], "titles": titles})
        return out

    def meta(self, tid, kind=None):
        """Cinemeta answers /meta/movie/<series id> with a bare stub, so with no
        type given ask both and keep the one that is really there."""
        def one(t):
            try:
                return kept_json(f"{self.base}/meta/{t}/{tid}.json", f"{t}-{clean(tid)}", 6 * 3600).get("meta") or {}
            except urllib.error.HTTPError:
                return {}
        if kind:
            found = [one(kind)]
        else:
            movie, series = self._parallel([lambda: one("movie"), lambda: one("series")])
            movie, series = (x if isinstance(x, dict) else {} for x in (movie, series))
            found = [series] if series.get("videos") else [movie, series]
        for m in found:
            if m.get("name"):
                return m
        raise FileNotFoundError(tid)

    def title(self, tid, kind=None, marks=None):
        m = self.meta(tid, kind)
        mine = {}                                  # identity id -> fetch/library item we hold
        for v in (box.fetcher.views(skipped=True) if box.fetcher else []):
            ident = v.get("identity") or {}
            if ident.get("id") == tid and not (v["skip"] and ident_id(ident) in mine):
                mine[ident_id(ident)] = v
        for ref in lib_refs_for(tid):          # files we have that weren't grabbed here
            for i in library():
                key = i["key"]
                if i.get("fetching"):
                    continue
                ep = EPISODE_RE.search(os.path.basename(key))
                if ep and show_dir(key) == ref:
                    mine.setdefault(f"{tid}:{int(ep[1])}:{int(ep[2])}", {"dest": key[5:], "hash": None, "keep": True,
                                                                          "state": "done"})
                elif key == ref:
                    mine.setdefault(tid, {"dest": key[5:], "hash": None, "keep": True, "state": "done"})

        refs, seen = set(lib_refs_for(tid)), {}    # watched here once, and deleted
        for key, mark in (marks or {}).items():
            ep = EPISODE_RE.search(os.path.basename(key)) if show_dir(key) in refs else None
            if mark.get("finished") and (ep or key in refs):
                seen[f"{tid}:{int(ep[1])}:{int(ep[2])}" if ep else tid] = {k: mark.get(k) for k in ("finished", "updatedAt")}

        def local(vid):
            f = mine.get(vid)
            if not f:
                return None
            key = f"file:{f['dest']}"
            return {"key": key, "hash": f["hash"], "keep": f.get("keep"), "state": f.get("state"),
                    "skip": bool(f.get("skip")), "episode": f.get("episode"), "mark": (marks or {}).get(key)}
        out = {**title_card(m), "description": m.get("description"), "runtime": m.get("runtime"),
               "genres": m.get("genres") or m.get("genre"), "background": m.get("background"),
               "logo": m.get("logo"),
               "trailer": next((f"https://www.youtube.com/watch?v={t['ytId']}" for t in m.get("trailerStreams") or []
                                if t.get("ytId")), None)}
        if m.get("type") == "series":
            eps = sorted((v for v in m.get("videos", []) if (v.get("season") or 0) > 0),
                         key=lambda v: (v["season"], v.get("episode") or v.get("number") or 0))
            out["episodes"] = [{"season": v["season"], "episode": v.get("episode") or v.get("number"),
                                "name": v.get("name") or v.get("title"), "released": v.get("released"),
                                "thumbnail": v.get("thumbnail"),
                                "local": local(vid := f"{tid}:{v['season']}:{v.get('episode') or v.get('number')}"), "seen": seen.get(vid)}
                               for v in eps]
        else:
            out.update(local=local(tid), seen=seen.get(tid))
        return out

    def sources(self, tid, season=None, episode=None, pack=False, save=True):
        """Ranked sources for a movie, an episode, or (pack) a whole season. Packs come
        from the same stream addon: every season pack contains the first episode, so
        its list holds them all; we keep the releases named for the season alone.
        save: a person looks at the list, and may pick from it by number."""
        kind = "series" if season is not None else "movie"
        m = self.meta(tid, kind)
        ident = {"id": tid, "type": kind, "name": m.get("name"),
                 "year": (re.match(r"\d{4}", str(m.get("releaseInfo") or m.get("year") or "")) or [None])[0],
                 "poster": m.get("poster")}
        sid = tid
        n_eps = 1
        if pack:
            season = int(season)
            eps = sorted(v.get("episode") or v.get("number") or 0 for v in m.get("videos", []) if v.get("season") == season)
            if not eps:
                raise FileNotFoundError(f"no season {season}")
            n_eps, episode = len(eps), eps[0]
            ident.update(season=season, pack=True)
            sid = f"{tid}:{season}:{episode}"
        elif season is not None:
            ident.update(season=int(season), episode=int(episode))
            sid = f"{tid}:{int(season)}:{int(episode)}"
            for v in m.get("videos", []):
                if v.get("season") == int(season) and (v.get("episode") or v.get("number")) == int(episode):
                    ident["episode_name"] = v.get("name") or v.get("title")
        urls = self.cfg["addons"]["streams"]
        res = self._parallel([lambda u=u: http_json(f"{u.rstrip('/')}/stream/{kind}/{sid}.json", ttl=900)
                              for u in urls])
        seen, srcs = set(), []
        for u, r in zip(urls, res):
            if not isinstance(r, dict):
                event("find.addon_failed", addon=urlparse(u).netloc, error=str(r))
                continue
            for st in r.get("streams", []):
                src = parse_stream(st, urlparse(u).netloc)
                if src and (src.get("hash"), src.get("file_index"), src.get("url")) not in seen:
                    seen.add((src.get("hash"), src.get("file_index"), src.get("url")))
                    is_pack = season is not None and is_season_pack(src["release"], int(season))
                    if pack and (not is_pack or src.get("kind") != "torrent"):
                        continue
                    src["score"], src["tags"] = score_source(src, self.cfg.get("hwdec"), season is not None)
                    if is_pack:
                        src["tags"].append("pack")
                    if pack:
                        src.update(pack=True, episodes=n_eps)
                    srcs.append(src)
        srcs.sort(key=lambda x: -x["score"])
        srcs = srcs[:20]
        for n, src in enumerate(srcs, 1):
            src["n"] = n
        if save:
            write_json("last-sources.json", {"at": now(), "identity": ident, "sources": srcs})
            event("find.sources", id=sid, count=len(srcs))
        return {"identity": ident, "sources": srcs}


def is_season_pack(release, season):
    """'Show.S02.1080p…', 'Show Season 2 …', 'Show S02 Complete' — but not 'S02E03'."""
    t = (release or "").lower()
    if re.search(rf"\bs0?{season}[ ._-]?e\d{{1,3}}\b|\b{season}x\d{{2}}\b", t):
        return False
    return bool(re.search(rf"\bs0?{season}\b(?![ ._-]?e\d)|\bseason[ ._-]*0?{season}\b", t))


def ident_id(ident):
    if ident.get("season") is not None:
        return f"{ident['id']}:{ident['season']}:{ident['episode']}"
    return ident.get("id")


def parse_stream(st, addon):
    """One Stremio stream object -> a Source. Torrent (infoHash) or direct (url)."""
    lines = [l.strip() for l in (st.get("title") or st.get("description") or "").split("\n") if l.strip()]
    info = next((l for l in lines if "👤" in l or "💾" in l), "")
    text = [l for l in lines if l != info and not l.startswith(("Multi Audio", "🇬"))]
    hints = st.get("behaviorHints") or {}
    src = {"addon": addon, "release": text[0] if text else (st.get("name") or "").replace("\n", " "),
           "file": hints.get("filename") or (text[-1] if len(text) > 1 else None),
           "quality": (st.get("name") or "").replace("\n", " ").strip(), "seeders": None, "size": None}
    if m := re.search(r"👤\s*(\d+)", info):
        src["seeders"] = int(m[1])
    if m := re.search(r"💾\s*([\d.]+)\s*([KMGT]B)", info):
        src["size"] = int(float(m[1]) * {"KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}[m[2]])
    elif hints.get("videoSize"):
        src["size"] = int(hints["videoSize"])
    if m := re.search(r"⚙️\s*(.+)$", info):
        src["provider"] = m[1].strip()
    if st.get("infoHash"):
        src.update(kind="torrent", hash=st["infoHash"].lower(), file_index=st.get("fileIdx"),
                   trackers=[s[8:] for s in st.get("sources", []) if s.startswith("tracker:")])
    elif st.get("url"):
        src.update(kind="url", url=st["url"])
    else:
        return None                        # externalUrl / ytId etc.: not something the box plays
    return src


FOREIGN = re.compile(r"\b(rus|russian|ukr|ukrainian|ita|italian|vostfr|french|truefrench|german|deutsch|"
                     r"spanish|espanol|castellano|latino|nordic|hindi|tamil|telugu|dubbed|korsub|hc)\b")


def score_source(src, hwdec, is_episode):
    """The house taste (docs/pi/01-domain.md). The codec preference is keyed to what
    this box *measured* it can hardware-decode — `hwdec` in config.json — and inverts
    on a software-only box. 4K is down-ranked, never hidden. Returns (score, tags)."""
    t = " " + re.sub(r"[._\[\]()+-]", " ", " ".join(filter(None, [src["release"], src.get("file"), src["quality"]])).lower()) + " "
    tags, score = [], 0.0
    seeders = src.get("seeders")
    if src.get("kind") == "url":
        score += 30; tags.append("direct")      # no swarm needed: as fast as the line
    elif seeders is not None:
        score += math.log10(seeders + 1) * 20 if seeders else -40
    res = ("2160p" if re.search(r" (2160p|4k|uhd) ", t) else "1080p" if " 1080p " in t or " 1080i " in t
           else "720p" if " 720p " in t else "480p" if re.search(r" (480p|576p|sd) ", t) else None)
    score += {"1080p": 40, "720p": 22, "2160p": -35, "480p": -20, None: 0}[res]
    codec = ("av1" if " av1 " in t else "hevc" if re.search(r" (x265|h265|h 265|hevc) ", t)
             else "h264" if re.search(r" (x264|h264|h 264|avc) ", t) else None)
    if hwdec:
        score += {"hevc": 18, "h264": 6, "av1": -40, None: 0}[codec]
    else:
        score += {"h264": 18, "hevc": -25, "av1": -40, None: 0}[codec]
    if re.search(r" (dv|dovi|dolby ?vision) ", t):
        score -= 25; tags.append("DV")           # profile 5 renders purple without a DV pipeline
    elif re.search(r" (hdr|hdr10|hdr10plus) ", t):
        score -= 8; tags.append("HDR")
    if " remux " in t:
        score -= 20; tags.append("remux")
    if re.search(r" (web ?dl|webrip|web|amzn|nf|dsnp|hmax|atvp) ", t):
        score += 8
    if re.search(r" (cam|camrip|hdcam|telesync|ts|hdts|tc|scr|screener) ", t):
        score -= 80; tags.append("cam")
    if FOREIGN.search(t) and not re.search(r" (eng|english|multi) ", t):
        score -= 36; tags.append("foreign")
    gb = (src.get("size") or 0) / 1e9
    if gb:
        hi, mid, lo = (5, 3, 0.15) if is_episode else (15, 8, 0.7)
        score -= 30 if gb > hi else 8 if gb > mid else 15 if gb < lo else 0
    if " 10bit " in t or " 10 bit " in t:
        tags.append("10-bit")
    tags = [x for x in (res, codec and codec.upper()) if x] + tags
    return round(score, 1), tags
