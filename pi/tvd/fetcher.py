"""Downloads: libtorrent in this process, front first, into the library when whole."""
import os, re, shutil, threading, time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import libtorrent as lt                 # in Arch's libtorrent-rasterbar; main starts without this module if it's missing

from .base import box, event, FETCH, LIB, now, read_json, ROOT, STATE, write_durable, write_json
from .text import clean, EPISODE_RE, fmt_size, pretty_name, VIDEO_EXT
from .library import prune_dirs
from .files import film_gone


PLAYABLE_FRACTION = 0.05  # a fetch plays once this much of its start is contiguous...
PLAYABLE_CAP = 200 << 20  # ...or this many bytes, whichever is smaller
RESUME_SAVE_EVERY = 300   # seconds between fastresume writes per active torrent
AHEAD_LOW, AHEAD_OK = 10 * 60, 20 * 60   # seconds in hand of what's being watched: under the first the other
HELD_RATE = 16 << 10                     # downloads wait (at this speed: their peers stay), from the second they go on
TRACKERS = ["udp://tracker.opentrackr.org:1337/announce", "udp://open.demonii.com:1337/announce",
            "udp://open.stealth.si:80/announce", "udp://tracker.torrent.eu.org:451/announce",
            "udp://exodus.desync.com:6969/announce", "udp://explodie.org:6969/announce",
            "udp://tracker.openbittorrent.com:6969/announce", "udp://tracker.dler.org:6969/announce",
            # more places to ask for peers: a season with one or two seeders needs every one (2026-10-21)
            "udp://open.tracker.cl:1337/announce", "udp://tracker.theoks.net:6969/announce",
            "udp://tracker.moeking.me:6969/announce", "udp://p4p.arenabg.com:1337/announce",
            "udp://tracker.bittor.pw:1337/announce", "udp://opentracker.io:6969/announce",
            "udp://tracker.qu.ax:6969/announce", "udp://retracker01-msk-virt.corbina.net:80/announce"]


RESERVE = 1 << 30                       # so much of the stick stays free: the system and the state files need it
STALL_AFTER = 10 * 60                   # seconds of next to no progress before a fetch counts as stuck


def dest_for(ident, filename):
    """Library name from the identity recorded at grab time — no release-name parsing."""
    ext = os.path.splitext(filename or "")[1].lower()
    ext = ext if ext in VIDEO_EXT else ".mkv"
    name = clean(ident.get("name"))
    if ident.get("season") is not None:
        s, e = int(ident["season"]), int(ident["episode"])
        return f"Shows/{name}/Season {s}/{name} S{s:02d}E{e:02d}{ext}"
    if ident.get("id"):
        return f"Movies/{name} ({ident['year']}){ext}" if ident.get("year") else f"Movies/{name}{ext}"
    return f"Downloads/{clean(os.path.splitext(filename or name)[0])}{ext}"


SAMPLE_RE = re.compile(r"(?i)\bsample\b|\btrailer\b")
EP_ANY_RE = re.compile(r"(?i)\bs(\d{1,2})[ ._-]?e(\d{1,3})\b|\b(\d{1,2})x(\d{2,3})\b|\be(?:p|pisode)?[ ._-]?(\d{1,3})\b")


def episode_of(path, season):
    """Episode number of a file in a season pack, or None (wrong season, sample, unparseable)."""
    base = os.path.basename(path)
    m = EP_ANY_RE.search(base) or EP_ANY_RE.search(path)
    if not m:
        return None
    if m[1]:
        return int(m[2]) if int(m[1]) == season else None
    if m[3]:
        return int(m[4]) if int(m[3]) == season else None
    return int(m[5])                    # "E05" alone: the pack is already one season


class Fetcher:
    """libtorrent in-process. Owns fetches.json and state/resume/*.fastresume.

    A fetch is one torrent and the files we want from it: one for a movie or an
    episode, a whole season for a pack. Sequential pieces over the wanted files,
    so the first episode is playable first; every wanted file's first and last
    pieces early, so each one opens and seeks as soon as it starts arriving. Each
    file is linked into the library the moment it is whole.

    Callers outside this class see a *view*: one file merged with its torrent
    ({hash, file, size, offset, piece_length, dest, state, identity, ...}), the
    same shape a single-file fetch always had."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.lock = threading.RLock()
        self.records = {h: self._migrate(r) for h, r in read_json("fetches.json", {}).items()}
        self.handles = {}
        self.livedata = {}
        self.pending_saves = 0
        self.last_resume = {}
        os.makedirs(f"{STATE}/resume", exist_ok=True)
        os.makedirs(FETCH, exist_ok=True)
        self.portmap = {}
        self.ses = lt.session({
            "user_agent": "tvd/1 libtorrent/" + lt.__version__,
            "listen_interfaces": "0.0.0.0:6881,[::]:6881",
            "alert_mask": int(lt.alert_category.error | lt.alert_category.status | lt.alert_category.storage
                              | lt.alert_category.port_mapping),
            # Ask the router to open our port (2026-10-21): without it only peers that take incoming
            # connections can reach us, and a rare season's last seeders are often behind a router
            # too, so the two sides never meet. config.json "port_forwarding": false turns it off.
            "enable_dht": True, "enable_lsd": True,
            "enable_upnp": bool(cfg.get("port_forwarding", True)), "enable_natpmp": bool(cfg.get("port_forwarding", True)),
            "connections_limit": int(cfg.get("connections", 200)), "connection_speed": 5, "active_downloads": 4, "active_seeds": 4, "active_limit": 8,
            "upload_rate_limit": int(cfg.get("upload_kbps", 10)) * 1024,
            # The cap is for what we share. libtorrent also counts the acknowledgements of what
            # we download against it by default: 10 kB/s of those holds downloads to ~0.4 MB/s.
            "rate_limit_ip_overhead": False,
            "max_queued_disk_bytes": 16 << 20,    # this is a 1 GB board
            "aio_threads": 2, "hashing_threads": 1,
            "request_timeout": 10, "piece_timeout": 10, "strict_end_game_mode": False,
        })
        self._save()
        for h, rec in list(self.records.items()):
            if rec.get("state") in ("fetching", "seeding"):
                try:
                    self._add(rec)
                except Exception as e:  # noqa: BLE001
                    event("fetch.error", hash=h, error=f"re-add failed: {e}")
        threading.Thread(target=self._loop, daemon=True, name="torrent").start()

    @staticmethod
    def _migrate(rec):
        """fetches.json from before packs: one file inline -> files: [...]."""
        if "files" in rec:
            return rec
        f = {"index": rec.pop("file_index", None), "dest": rec.pop("dest", None),
             "done": rec.get("state") in ("seeding", "done")}
        for k in ("file", "size", "offset"):
            if k in rec:
                f[k] = rec.pop(k)
        f["linked"] = bool(f["done"] and rec.get("keep"))
        rec["files"] = [f]
        return rec

    # -- bookkeeping

    def _save(self):
        write_json("fetches.json", self.records)

    def view(self, rec, f):
        ident = dict(rec.get("identity") or {})
        if rec.get("pack") and f.get("episode") is not None:
            ident["episode"] = f["episode"]
        ep = EPISODE_RE.search(os.path.basename(f.get("dest") or f.get("file") or ""))
        if ident.get("type") == "series" and ep and (int(ep[1]), int(ep[2])) != (ident.get("season"), ident.get("episode")):
            # The file's own name wins: a whole season grabbed for E08 still holds E09,
            # and E09 must not borrow E08's subtitles (2026-10-10)
            ident.update(season=int(ep[1]), episode=int(ep[2]))
            ident.pop("episode_name", None)
        state = rec.get("state")
        if state == "fetching" and f.get("done"):
            state = "seeding"
        return {"hash": rec["hash"], "name": rec.get("name"), "keep": rec.get("keep"), "pack": rec.get("pack"),
                "piece_length": rec.get("piece_length"), "identity": ident, "state": state,
                "index": f.get("index"), "file": f.get("file"), "size": f.get("size"), "offset": f.get("offset"),
                "dest": f.get("dest"), "episode": f.get("episode")}

    @staticmethod
    def wanted(rec):
        """The files still wanted: a season download can leave episodes out ("skip")."""
        return [f for f in rec.get("files", []) if not f.get("skip")]

    def views(self, skipped=False):
        """Every held file; skipped=True adds the episodes a season download leaves out."""
        for rec in list(self.records.values()):
            for f in rec.get("files", []) if skipped else self.wanted(rec):
                if f.get("dest"):
                    yield {**self.view(rec, f), "skip": bool(f.get("skip"))}

    def by_key(self, key):
        if not key.startswith("file:"):
            return None
        dest = key[5:]
        for rec in self.records.values():
            if rec.get("state") in ("fetching", "seeding", "done"):
                for f in self.wanted(rec):
                    if f.get("dest") == dest:
                        return self.view(rec, f)
        return None

    def _file(self, rec, index):
        return next((f for f in rec.get("files", []) if f.get("index") == index), None)

    def live(self, v):
        """Per-file live numbers for a view: progress, buffered, playable."""
        if v.get("state") != "fetching":
            return {"playable": True, "progress": 1.0, "buffered": v.get("size")}
        return (self.livedata.get(v["hash"], {}).get("files") or {}).get(v["index"], {})

    def file_path(self, v):
        return os.path.join(FETCH, v["hash"], v["file"])

    # -- room on the stick: what the running downloads still need is spoken for

    def needs(self, rec):
        if rec.get("state") != "fetching":
            return 0
        if not rec.get("piece_length"):        # its files aren't known yet: what the source said
            return rec.get("expect") or 0
        here = self.livedata.get(rec["hash"], {}).get("files") or {}
        return sum(int((f.get("size") or 0) * (1 - (here.get(f["index"], {}).get("progress") or 0))) for f in self.wanted(rec) if not f.get("done"))

    def coming(self, but=None):
        return sum(self.needs(r) for h, r in list(self.records.items()) if h != but and not r.get("paused"))

    def no_room(self, need, but=None):
        """Why a download of this many bytes can't run next to the others; None if it can."""
        free, coming = shutil.disk_usage(ROOT).free, self.coming(but)
        if free - coming - need < RESERVE:
            return f"Not enough space: {f'needs {fmt_size(need)}, ' if need else ''}{fmt_size(free) or 'nothing'} free" \
                + (f", {fmt_size(coming)} of it for downloads that are running" if coming else "")

    def _check_room(self, rec):
        """Its real size is known now (a pasted magnet says none before), or it got more episodes: wait if it doesn't fit."""
        if rec.get("state") == "fetching" and not rec.get("paused") and (no := self.no_room(self.needs(rec), rec["hash"])):
            self._out_of_room(rec, no)

    def _out_of_room(self, rec, no):
        self.pause(rec["hash"], True, no)
        rec["short"] = no
        self._save()
        if box.player:
            box.player.say(f"Download paused: {rec.get('name') or ''}\n{no}", 8000)

    # -- verbs

    def grab(self, src, ident, why, keep=True, play=False, wake=True):
        h = src["hash"].lower()
        if not re.fullmatch(r"[0-9a-f]{40}", h):
            raise ValueError("bad infohash")
        pack = bool(src.get("pack") or ident.get("pack"))
        if pack:
            keep = True                    # a season is a download, never a temporary stream
            ident = {k: v for k, v in ident.items() if k not in ("episode", "episode_name", "pack")}
        idx = None if pack else src.get("file_index")
        with self.lock:
            rec = self.records.get(h)
            if rec and rec.get("state") in ("fetching", "seeding", "done"):
                return self._extend(rec, src, ident, idx, pack, keep, play, wake, why)
            need = (src.get("size") or 0) * (src.get("episodes") or 1)
            if no := self.no_room(need):
                raise ValueError(no)
            files = [] if pack else [{"index": idx, "dest": dest_for(ident, src.get("file") or src.get("release")),
                                      "size": src.get("size"), "done": False, "linked": False}]
            rec = {"hash": h, "identity": ident, "name": src.get("release"), "trackers": src.get("trackers") or [],
                   "keep": bool(keep), "why": why, "addedAt": now(), "state": "fetching", "files": files, "expect": need}
            if pack:
                rec["pack"] = {"season": int(ident["season"])}
            if play:
                rec["autoplay"] = {"key": None if pack else f"file:{files[0]['dest']}", "wake": wake, "why": why}
            self.records[h] = rec
            self._save()
            self._add(rec)
        key = f"file:{files[0]['dest']}" if files else None
        event("fetch.added", hash=h, key=key, release=rec["name"], keep=keep, pack=pack, why=why)
        return {"ok": True, "hash": h, "key": key, "pack": pack}

    def _extend(self, rec, src, ident, idx, pack, keep, play, wake, why):
        """The torrent is already here: want one more file of it (or the whole season)."""
        h = rec["hash"]
        if rec.get("paused"):                  # picked again: it's wanted now
            self.pause(h, False, why)
        if keep and not rec.get("keep"):
            self.keep(h)
        target = None
        if not pack and not rec.get("pack"):
            target = self._file(rec, idx) if idx is not None else rec["files"][0]
            if target is None:
                target = {"index": idx, "dest": dest_for(ident, src.get("file") or src.get("release")),
                          "size": src.get("size"), "done": False, "linked": False}
                rec["files"].append(target)
                handle = self.handles.get(h)
                if not handle:                 # finished and stopped: back in the session
                    self._reopen(rec)
                elif rec.get("piece_length"):
                    if rec.get("state") == "seeding":
                        rec["state"] = "fetching"
                    self._fill(rec, handle)
                    self._prioritize(rec, handle)
                event("fetch.extended", hash=h, key=f"file:{target['dest']}", why=why)
        elif pack and not rec.get("pack"):
            self._to_season(rec, int(ident["season"]), why)
        elif rec.get("pack") and ident.get("episode") is not None:
            target = next((f for f in rec["files"] if f.get("episode") == int(ident["episode"])), None)
        key = f"file:{target['dest']}" if target else None
        if play:
            rec["autoplay"] = {"key": key, "wake": wake, "why": why}
        self._save()
        self._check_room(rec)
        return {"ok": True, "hash": h, "key": key, "existing": True}

    def _to_season(self, rec, season, why):
        """Episodes of this torrent were grabbed one by one, now its whole season is
        wanted: it becomes a season download and gets every episode it lacks. Before
        2026-10-25 this did nothing while the TV said "Downloading"."""
        h = rec["hash"]
        handle = self.handles.get(h)
        rec["pack"] = {"season": season}
        rec["identity"] = {k: v for k, v in rec.get("identity", {}).items() if k not in ("episode", "episode_name")}
        before = len(self.wanted(rec))
        if not handle:                         # finished and stopped: back in the session
            self._reopen(rec)
        elif rec.get("piece_length"):          # no metadata yet: _on_metadata fills the season in
            self._fill(rec, handle)
            if len(self.wanted(rec)) > before and rec.get("state") == "seeding":
                rec["state"] = "fetching"
            self._prioritize(rec, handle)
        event("fetch.extended", hash=h, season=season, why=why,      # no metadata yet: counted on fetch.metadata
              added=len(self.wanted(rec)) - before if rec.get("piece_length") and handle else None)

    def _reopen(self, rec):
        """A finished download (stopped seeding) wants more of its torrent. Its folder is
        kept: libtorrent checks the files already there and fetches only the rest."""
        rec["state"] = "fetching"
        self._add(rec, fresh=False)
        handle = self.handles[rec["hash"]]
        if handle.status().has_metadata and rec.get("piece_length"):
            self._fill(rec, handle)
            self._prioritize(rec, handle)
        event("fetch.reopened", hash=rec["hash"])

    def _add(self, rec, fresh=True):
        h = rec["hash"]
        blob = f"{STATE}/resume/{h}.fastresume"
        atp = None
        if os.path.exists(blob):
            try:
                with open(blob, "rb") as f:
                    atp = lt.read_resume_data(f.read())
            except Exception as e:  # noqa: BLE001 — a bad blob costs a re-hash, not the fetch
                event("fetch.resume_rejected", hash=h, error=str(e))
        if atp is None:
            stale = os.path.realpath(f"{FETCH}/{h}")            # a fresh grab starts from an empty dir
            if fresh and stale.startswith(os.path.realpath(FETCH) + os.sep) and os.path.isdir(stale):
                shutil.rmtree(stale)
            trackers = "".join(f"&tr={quote(t, safe='')}" for t in (rec.get("trackers") or []) + TRACKERS)
            atp = lt.parse_magnet_uri(f"magnet:?xt=urn:btih:{h}{trackers}")
            atp.flags |= lt.torrent_flags.default_dont_download    # nothing until we pick the files
            wanted = [f["index"] for f in self.wanted(rec) if f.get("index") is not None]
            if wanted:
                prios = [0] * (max(wanted) + 1)
                for i in wanted:
                    prios[i] = 4
                atp.file_priorities = prios
        atp.save_path = f"{FETCH}/{h}"
        atp.flags |= lt.torrent_flags.sequential_download
        atp.flags &= ~lt.torrent_flags.auto_managed & ~lt.torrent_flags.paused
        atp.download_limit = -1                # a wait for the film on the TV isn't kept
        if rec.get("paused"):
            atp.flags |= lt.torrent_flags.paused
        handle = self.ses.add_torrent(atp)
        for t in TRACKERS:                      # resumed torrents get the newer trackers too
            handle.add_tracker({"url": t})
        self.handles[h] = handle
        if handle.status().has_metadata and rec.get("piece_length"):
            self._prioritize(rec, handle)

    def _fill(self, rec, handle):
        """Metadata is here: give every wanted file its path, size, offset, name."""
        ti = handle.torrent_file()
        fs = ti.files()
        rec["piece_length"] = ti.piece_length()
        rec["name"] = rec.get("name") or ti.name()
        ident = rec.get("identity") or {}
        vids = [i for i in range(fs.num_files()) if os.path.splitext(fs.file_path(i))[1].lower() in VIDEO_EXT
                and not SAMPLE_RE.search(fs.file_path(i)) and fs.file_size(i) > 30 << 20]
        if rec.get("pack"):                    # every episode not held yet (all of them, for a new pack)
            season = rec["pack"]["season"]
            eps = {}
            for i in vids:
                e = episode_of(fs.file_path(i), season)
                if e is not None and (e not in eps or fs.file_size(i) > fs.file_size(eps[e])):
                    eps[e] = i
            held = {f.get("index"): f for f in rec["files"]}
            for e, i in sorted(eps.items()):
                if i in held:
                    held[i].setdefault("episode", e)     # grabbed alone before the season was
                elif e not in {f.get("episode") for f in rec["files"]}:
                    rec["files"].append({"index": i, "episode": e, "done": False, "linked": False,
                                         "dest": dest_for({**ident, "season": season, "episode": e}, fs.file_path(i))})
            if not eps and not rec["files"]:
                event("fetch.error", hash=rec["hash"], error=f"no season {season} episodes found in the pack")
        for f in rec["files"]:
            if f.get("index") is None or f["index"] >= fs.num_files():   # a pasted magnet: the biggest video
                f["index"] = max(vids or range(fs.num_files()), key=fs.file_size)
            i = f["index"]
            f.update(file=fs.file_path(i), size=fs.file_size(i), offset=fs.file_offset(i))
            ext = os.path.splitext(f["file"])[1].lower()
            if not ident.get("id"):                  # the torrent names itself
                f["dest"] = dest_for({}, os.path.basename(f["file"]))
            elif ext in VIDEO_EXT and not f["dest"].endswith(ext):
                f["dest"] = os.path.splitext(f["dest"])[0] + ext
        if rec.get("autoplay") and not rec["autoplay"].get("key") and self.wanted(rec):
            first = min(self.wanted(rec), key=lambda f: (f.get("episode") or 0, f["offset"]))
            rec["autoplay"]["key"] = f"file:{first['dest']}"

    def _on_metadata(self, h):
        handle, rec = self.handles.get(h), self.records.get(h)
        if not handle or not rec:
            return
        with self.lock:
            self._fill(rec, handle)
            self._save()
        self._prioritize(rec, handle)
        self._save_resume(h)                   # restarts never re-ask the swarm for metadata
        event("fetch.metadata", hash=h, files=len(rec["files"]),
              size=sum(f.get("size") or 0 for f in rec["files"]), pack=bool(rec.get("pack")))
        self._check_room(rec)

    def _prioritize(self, rec, handle):
        n = handle.torrent_file().num_files()
        prios = [0] * n
        for f in self.wanted(rec):
            prios[f["index"]] = 4
        handle.prioritize_files(prios)
        order = sorted((f for f in self.wanted(rec) if not f.get("done")), key=lambda f: f["offset"])
        for k, f in enumerate(order):
            v = self.view(rec, f)
            first, last = self._piece_range(v)
            # every file: its tail (the mkv index) early; the first one: its head too
            ends = {last - 1, last} | ({first, first + 1} if k == 0 else set())
            for i, p in enumerate(sorted(ends & set(range(first, last + 1)))):
                handle.piece_priority(p, 7)
                if k < 3:
                    handle.set_piece_deadline(p, 1000 * (i + 1) + 2000 * k)

    def _piece_range(self, v):
        pl = v["piece_length"]
        return v["offset"] // pl, (v["offset"] + max(v["size"], 1) - 1) // pl

    def _fd(self, v):
        return self.livedata.setdefault(v["hash"], {}).setdefault("files", {}).setdefault(v["index"], {})

    def frontier(self, v):
        """Contiguous bytes from the start of this file."""
        if v.get("state") != "fetching":
            return v.get("size") or 0
        handle = self.handles.get(v["hash"])
        if not handle or not v.get("piece_length") or not v.get("size"):
            return 0
        first, last = self._piece_range(v)
        d = self._fd(v)
        p = max(first, d.get("_piece", first))
        while p <= last and handle.have_piece(p):
            p += 1
        d["_piece"] = p
        return max(0, min(v["size"], p * v["piece_length"] - v["offset"]))

    def ready(self, v, pos):
        """Bytes readable from pos onward: the frontier, or pieces a seek already pulled in."""
        if v.get("state") != "fetching":
            return (v.get("size") or 0) - pos
        handle = self.handles.get(v["hash"])
        fr = self.frontier(v)
        if pos < fr or not handle:
            return max(0, fr - pos)
        pl, off = v["piece_length"], v["offset"]
        first = q = (off + pos) // pl
        last = self._piece_range(v)[1]
        while q <= last and q - first < 64 and handle.have_piece(q):
            q += 1
        return max(0, min(v["size"], q * pl - off) - pos)

    def want(self, v, pos):
        """A reader is waiting at byte pos: those pieces now, ahead of the rest."""
        handle = self.handles.get(v["hash"])
        if not handle or not v.get("piece_length"):
            return
        if self.records[v["hash"]].get("paused") and box.player and box.player.mpv.get("paused-for-cache"):
            try:
                self.pause(v["hash"], False, "the film on the TV caught up with it")   # else it freezes there
            except ValueError:
                pass                           # no room for the rest
        last = self._piece_range(v)[1]
        p = (v["offset"] + pos) // v["piece_length"]
        for i in range(6):
            if p + i <= last and not handle.have_piece(p + i):
                handle.set_piece_deadline(p + i, 500 * (i + 1))

    def _chase(self, v, handle, ahead=8):
        """Deadlines on the pieces just past the frontier. Sequential mode alone lets
        one slow peer sit on the next piece forever; a deadline makes libtorrent ask
        several peers for it (time-critical mode), so the buffer edge keeps moving."""
        first, last = self._piece_range(v)
        d = self._fd(v)
        p0 = d.get("_piece", first)
        asked = d.setdefault("_asked", set())
        asked &= set(range(p0, last + 1))           # forget pieces we have passed
        for i in range(ahead):
            p = p0 + i
            if p <= last and p not in asked and not handle.have_piece(p):
                handle.set_piece_deadline(p, 1500 + 750 * i)
                asked.add(p)

    def autoplay(self, h, wake, why, key=None):
        with self.lock:
            rec = self.records[h]
            rec["autoplay"] = {"key": key or (f"file:{rec['files'][0]['dest']}" if rec["files"] else None),
                               "wake": wake, "why": why}
            self._save()

    def pause(self, h, on=True, why="request"):
        """Hold a download, or let it go on. It stays held across restarts, what's here stays
        playable; playing it, or picking it again, lets it go on."""
        with self.lock:
            rec = self.records.get(h)
            if not rec:
                raise FileNotFoundError(h)
            if rec.get("state") != "fetching":
                raise ValueError("that download has finished")
            if bool(rec.get("paused")) == on:
                return {"ok": True, "hash": h, "paused": on, "noop": True}
            if not on and (no := self.no_room(self.needs(rec), h)):
                raise ValueError(no)
            rec["paused"] = on
            rec.pop("short", None)
            handle = self.handles.get(h)
            if handle:
                handle.pause() if on else handle.resume()
                self._save_resume(h)
            self._save()
        event("fetch.paused" if on else "fetch.resumed", hash=h, why=why)
        return {"ok": True, "hash": h, "paused": on}

    def keep(self, h):
        """Play -> Download: a streaming fetch becomes a library item."""
        with self.lock:
            rec = self.records[h]
            rec["keep"] = True
            rec.pop("finishedWatchingAt", None)
            for f in self.wanted(rec):
                if f.get("done"):
                    self._link(rec, f)
            self._save()
        event("fetch.kept", hash=h, keys=[f"file:{f['dest']}" for f in rec["files"]])
        return {"ok": True, "hash": h, "key": f"file:{rec['files'][0]['dest']}" if rec["files"] else None}

    def _unlink_lib(self, rec, f):
        lib = os.path.join(LIB, f["dest"])
        src = os.path.join(FETCH, rec["hash"], f["file"]) if f.get("file") else None
        if os.path.exists(lib) and src and os.path.exists(src) and os.path.samefile(lib, src):
            os.unlink(lib)
            prune_dirs(os.path.dirname(lib), LIB)

    def remove(self, h, delete=True, why="request"):
        """Delete means delete: stop the seed, drop the data, unlink every library name."""
        with self.lock:
            rec = self.records.get(h)
            if not rec:
                raise FileNotFoundError(h)
            keys = [f"file:{f['dest']}" for f in rec["files"] if f.get("dest")]
            p = box.player
            if p and p.session.get("key") in keys and p.session.get("state") != "stopped":
                p.ctl("stop")
            handle = self.handles.pop(h, None)
            if handle:
                self.ses.remove_torrent(handle, lt.session.delete_files if delete else 0)
            if delete:
                for f in rec["files"]:
                    if f.get("dest"):
                        self._unlink_lib(rec, f)
                d = os.path.realpath(f"{FETCH}/{h}")
                if d.startswith(os.path.realpath(FETCH) + os.sep) and os.path.isdir(d):
                    shutil.rmtree(d)
                for key in keys if p else []:
                    film_gone(p, key)
            try:
                os.unlink(f"{STATE}/resume/{h}.fastresume")
            except FileNotFoundError:
                pass
            self.records.pop(h)
            self.livedata.pop(h, None)
            self._save()
        event("fetch.removed", hash=h, keys=keys, deleted=delete, why=why)
        return {"ok": True, "hash": h, "deleted": delete}

    def set_skip(self, h, episode, skip, why="request"):
        """A season download: leave one episode out, or take it back (2026-10-21). A left-out
        episode stops downloading and leaves the library; its bytes go with the download."""
        with self.lock:
            rec = self.records.get(h)
            if not rec or not rec.get("pack"):
                raise FileNotFoundError(f"no season download {h}")
            f = next((x for x in rec["files"] if x.get("episode") == int(episode)), None)
            if not f:
                raise FileNotFoundError(f"episode {episode} isn't in this download")
            if bool(f.get("skip")) == bool(skip):
                return {"ok": True, "noop": True}
            if skip and self.wanted(rec) == [f]:
                raise ValueError("that's the only episode left — delete the download instead")
            if not skip and not f.get("done") and rec.get("state") == "done":
                raise ValueError("this download has finished; get that episode on its own")
            key = f"file:{f['dest']}" if f.get("dest") else None
            p = box.player
            if skip and p and key and p.session.get("key") == key and p.session.get("state") != "stopped":
                p.ctl("stop")
            f["skip"] = bool(skip)
            if skip:
                self._unlink_lib(rec, f)
                f["linked"] = False
                if (rec.get("autoplay") or {}).get("key") == key:
                    first = min(self.wanted(rec), key=lambda x: (x.get("episode") or 0, x.get("offset") or 0))
                    rec["autoplay"]["key"] = f"file:{first['dest']}"
            else:
                if f.get("done") and rec.get("keep"):
                    self._link(rec, f)
                if not f.get("done") and rec.get("state") == "seeding":
                    rec["state"] = "fetching"
            handle = self.handles.get(h)
            if handle and rec.get("piece_length"):
                self._prioritize(rec, handle)
            self._save()
        event("fetch.episode_skipped" if skip else "fetch.episode_wanted", hash=h, episode=int(episode), why=why)
        return {"ok": True, "hash": h, "episode": int(episode), "skip": bool(skip)}

    def remove_file(self, key, why="request"):
        """One episode out of a multi-file fetch: stop wanting it, unlink its name.
        Its bytes go too once the torrent no longer seeds (a seeding torrent would
        error on a missing file); the whole fetch's delete frees everything."""
        v = self.by_key(key)
        if not v:
            raise FileNotFoundError(key)
        rec = self.records[v["hash"]]
        if len(rec["files"]) == 1:
            return self.remove(rec["hash"], why=why)
        with self.lock:
            f = self._file(rec, v["index"])
            p = box.player
            if p and p.session.get("key") == key and p.session.get("state") != "stopped":
                p.ctl("stop")
            self._unlink_lib(rec, f)
            rec["files"].remove(f)
            handle = self.handles.get(rec["hash"])
            if handle and rec.get("piece_length"):
                self._prioritize(rec, handle)
            elif f.get("file"):
                try:
                    os.unlink(os.path.join(FETCH, rec["hash"], f["file"]))
                except FileNotFoundError:
                    pass
            if p:
                film_gone(p, key)
            self._save()
        event("item.deleted", key=key, hash=rec["hash"], why=why)
        return {"ok": True, "deleted": key}

    # -- the loop

    def _loop(self):
        last_tick = 0
        while True:
            self.ses.wait_for_alert(1000)
            for a in self.ses.pop_alerts():
                try:
                    self._alert(a)
                except Exception as e:  # noqa: BLE001
                    event("fetch.error", error=f"alert {type(a).__name__}: {e}")
            if time.time() - last_tick >= 2:
                last_tick = time.time()
                try:
                    self._tick()
                except Exception as e:  # noqa: BLE001
                    event("fetch.error", error=f"tick: {type(e).__name__}: {e}")

    def _hash_of(self, a):
        try:
            return str(a.handle.info_hashes().v1).lower()
        except Exception:  # noqa: BLE001
            return str(a.handle.info_hash()).lower()

    def _alert(self, a):
        kind = type(a).__name__
        if kind == "metadata_received_alert":
            self._on_metadata(self._hash_of(a))
        elif kind == "save_resume_data_alert":
            h = self._hash_of(a)
            if h in self.records:
                write_durable(f"{STATE}/resume/{h}.fastresume", lt.write_resume_data_buf(a.params), backup=False)
            self.pending_saves -= 1
        elif kind == "save_resume_data_failed_alert":
            self.pending_saves -= 1
        elif kind in ("portmap_alert", "portmap_error_alert"):
            ok = kind == "portmap_alert"
            if self.portmap.get("ok") != ok:        # say it once, not on every renewal
                self.portmap = {"ok": ok, "message": a.message()}
                event("fetch.port_mapped" if ok else "fetch.port_map_failed", message=a.message())
        elif kind in ("torrent_error_alert", "file_error_alert", "fastresume_rejected_alert"):
            h = self._hash_of(a)
            self.livedata.setdefault(h, {})["error"] = a.message()
            event("fetch.error", hash=h, kind=kind, error=a.message())
            rec, handle = self.records.get(h), self.handles.get(h)
            if kind == "file_error_alert" and rec and handle and rec.get("state") == "seeding":
                # Everything wanted is here; only the seed failed (2026-10-25: a piece shared
                # with an unwanted file missing from the .parts file, 1300 errors in 2 weeks).
                # Stop seeding, keep the files — as when the seed ratio is reached.
                self._retire(h, rec, handle)
                event("fetch.seed_stopped", hash=h, why="seeding failed: " + a.message()[:200])
        # torrent_finished_alert is not trusted: libtorrent says "finished" whenever
        # nothing is wanted (e.g. the instant metadata lands). _tick checks the files.

    def _retire(self, h, rec, handle):
        """Seeding is over: the torrent goes, its files stay (hardlinked in the library)."""
        with self.lock:
            rec["state"] = "done"
            self.handles.pop(h, None)
            self.ses.remove_torrent(handle)
            try:
                os.unlink(f"{STATE}/resume/{h}.fastresume")
            except FileNotFoundError:
                pass
            self._save()

    def _link(self, rec, f):
        """Hardlink a finished file into the library under its real name."""
        src = os.path.join(FETCH, rec["hash"], f["file"])
        dst = os.path.join(LIB, f["dest"])
        if os.path.exists(dst) and os.path.samefile(src, dst):
            f["linked"] = True
            return
        old_key = f"file:{f['dest']}"
        n = 2
        while os.path.exists(dst):
            base, ext = os.path.splitext(os.path.join(LIB, f["dest"]))
            dst = f"{base} ({n}){ext}"
            n += 1
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        os.link(src, dst)
        f["dest"], f["linked"] = os.path.relpath(dst, LIB), True
        if box.player and f"file:{f['dest']}" != old_key and old_key in box.player.marks:
            box.player.marks[f"file:{f['dest']}"] = box.player.marks.pop(old_key)
        event("fetch.linked", hash=rec["hash"], key=f"file:{f['dest']}")

    def _save_resume(self, h):
        handle = self.handles.get(h)
        if handle and handle.is_valid():
            self.pending_saves += 1
            handle.save_resume_data(lt.torrent_handle.save_info_dict)
            self.last_resume[h] = time.time()

    def _goes_first(self, playing):
        """The download someone watches (or waits to watch) while it's not far enough ahead of
        them: the others wait for it. None: nothing to wait for."""
        v = self.by_key(playing) if playing else None
        if not v or v["state"] != "fetching":
            v = next((self.by_key(r["autoplay"]["key"]) for r in self.records.values() if r.get("state") == "fetching"
                      and not r.get("paused") and (r.get("autoplay") or {}).get("key")), None)
        if not v or v["state"] != "fetching":
            return None
        if time.time() - self.livedata.get(v["hash"], {}).get("moving_at", time.time()) > 60:
            return None                        # nobody shares it: the others' waiting wouldn't help
        s = box.player.session if box.player.session.get("key") == playing else box.player.marks.get(playing) or {}
        ahead = 0
        if f"file:{v['dest']}" == playing and s.get("duration") and v.get("piece_length"):
            pos = int(v["size"] * min(1, (s.get("position") or 0) / s["duration"]))
            ahead = self.ready(v, pos) / v["size"] * s["duration"]
        waiting = any(d.get("held") for d in self.livedata.values())
        return v["hash"] if ahead < (AHEAD_OK if waiting else AHEAD_LOW) else None

    def _tick(self):
        p = box.player
        playing = p.session.get("key") if p and p.session.get("state") in ("playing", "paused") else p and p.playing_afar()
        first = self._goes_first(playing) if p else None
        full = shutil.disk_usage(ROOT).free < RESERVE // 2       # something else filled the stick
        for h, handle in list(self.handles.items()):
            rec = self.records.get(h)
            if not rec:
                continue
            st = handle.status()
            d = self.livedata.setdefault(h, {})
            if not st.errc.value():
                d.pop("error", None)
            d.update(rate=st.download_payload_rate, up=st.upload_payload_rate, peers=st.num_peers,
                     seeds=st.num_seeds, metadata=st.has_metadata, uploaded=st.all_time_upload)
            held = bool(first) and h != first and rec.get("state") == "fetching"
            if held != d.get("held", False):
                handle.set_download_limit(HELD_RATE if held else -1)
                d["held"] = held
            d.setdefault("moving_at", time.time())
            if st.download_payload_rate > 30_000 or rec.get("state") != "fetching" or rec.get("paused") or held:
                d["moving_at"] = time.time()     # anything near-dead for STALL_AFTER counts as stuck
            if not rec.get("piece_length"):
                continue
            if full and rec.get("state") == "fetching" and not rec.get("paused"):
                self._out_of_room(rec, "Not enough space: the stick is full")
            fp = handle.file_progress(lt.torrent_handle.piece_granularity)
            changed = False
            active = None                    # the file the buffer edge is chased for
            for f in sorted(self.wanted(rec), key=lambda f: f["offset"]):
                v = self.view(rec, f)
                fd = self._fd(v)
                if f.get("done"):
                    fd.update(progress=1.0, buffered=f["size"], playable=True)
                    continue
                if fp[f["index"]] >= f["size"]:
                    f["done"], changed = True, True
                    fd.update(progress=1.0, buffered=f["size"], playable=True)
                    if rec.get("keep"):
                        self._link(rec, f)
                    event("fetch.file_done", hash=h, key=f"file:{f['dest']}", size=f["size"])
                    continue
                buf = self.frontier(v)
                playable = buf >= min(f["size"] * PLAYABLE_FRACTION, PLAYABLE_CAP) \
                    and handle.have_piece(self._piece_range(v)[1])
                fd.update(progress=round(fp[f["index"]] / f["size"], 4), buffered=buf, playable=bool(playable))
                if f"file:{f['dest']}" == playing or active is None:
                    active = v
            if active:
                self._chase(active, handle)
            if rec.get("state") == "fetching" and self.wanted(rec) and all(f.get("done") for f in self.wanted(rec)):
                rec.update(state="seeding", completedAt=now())
                rec.pop("paused", None)
                changed = True
                self._save_resume(h)
                event("fetch.completed", hash=h, files=len(rec["files"]))
            if changed:
                self._save()
            ap = rec.get("autoplay")
            if ap and ap.get("key") and p:
                v = self.by_key(ap["key"])
                if v and self.live(v).get("playable"):
                    rec.pop("autoplay")
                    self._save()
                    threading.Thread(target=p.play, kwargs={"key": ap["key"], "why": ap.get("why", "autoplay"),
                                                            "wake": ap.get("wake", True)}, daemon=True).start()
            if rec.get("state") == "fetching" and time.time() - self.last_resume.get(h, 0) > RESUME_SAVE_EVERY:
                self._save_resume(h)
            # seeding enough: stop the seed, keep the files
            total = sum(f.get("size") or 0 for f in self.wanted(rec))
            if rec.get("state") == "seeding" and total and st.all_time_upload >= self.cfg.get("seed_ratio", 0) * total:
                self._retire(h, rec, handle)
                event("fetch.seeded", hash=h, uploaded=st.all_time_upload)
        # Play-only fetches go away a while after they were watched to the end
        keep_h = self.cfg.get("stream_keep_hours", 6)
        for h, rec in list(self.records.items()):
            if rec.get("keep") or not p or not rec["files"]:
                continue
            keys = [f"file:{f['dest']}" for f in self.wanted(rec)]
            watched = lambda m: m.get("finished") and m.get("updatedAt", "") > rec.get("addedAt", "")      # not on an earlier visit
            if all(watched(p.marks.get(k) or {}) for k in keys) and p.session.get("key") not in keys and p.playing_afar() not in keys:
                since = rec.setdefault("finishedWatchingAt", now())
                if since <= (datetime.now(timezone.utc) - timedelta(hours=keep_h)).isoformat(timespec="seconds"):
                    self.remove(h, why=f"watched, play-only, {keep_h} h ago")

    def status(self):
        """One row per fetch; a pack also lists its episodes."""
        out = []
        for h, rec in self.records.items():
            if rec.get("state") == "done" and rec.get("keep"):
                continue                       # just library files now
            d = self.livedata.get(h, {})
            every = sorted(rec.get("files", []), key=lambda f: (f.get("episode") or 0, f.get("offset") or 0))
            files = [f for f in every if not f.get("skip")]
            vs = [self.view(rec, f) for f in files]
            lives = [self.live(v) for v in vs]
            total = sum(v.get("size") or 0 for v in vs)
            got = sum((v.get("size") or 0) * (lv.get("progress") or 0) for v, lv in zip(vs, lives))
            progress = round(got / total, 4) if total else 0
            # the row's Play button: the first episode that is playable and not yet watched
            marks = box.player.marks if box.player else {}
            pick = next((v for v, lv in zip(vs, lives) if lv.get("playable")
                         and not (marks.get(f"file:{v['dest']}") or {}).get("finished")), vs[0] if vs else None)
            lp = self.live(pick) if pick else {}
            ident = rec.get("identity") or {}
            name = (f"{ident.get('name')} · Season {rec['pack']['season']}" if rec.get("pack")
                    else pretty_name(pick["dest"]) if pick and pick.get("dest") else rec.get("name") or h[:8])
            paused = bool(rec.get("paused"))
            held = bool(d.get("held")) and not paused and rec.get("state") == "fetching"
            rate = 0 if paused or held else d.get("rate") or 0
            row = {"hash": h, "key": f"file:{pick['dest']}" if pick and pick.get("dest") else None, "name": name,
                   "release": rec.get("name"), "state": rec.get("state"), "paused": paused, "short": rec.get("short"), "held": held, "keep": rec.get("keep"),
                   "pack": bool(rec.get("pack")), "progress": progress,
                   "buffer": round((lp.get("buffered") or 0) / pick["size"], 4) if pick and pick.get("size") else 0,
                   "playable": bool(lp.get("playable")), "rate": rate, "peers": d.get("peers", 0),
                   "metadata": d.get("metadata", bool(rec.get("piece_length"))), "size": total,
                   "eta": round((total - got) / rate) if rate and rec.get("state") == "fetching" else None,
                   "autoplay": bool(rec.get("autoplay")), "error": d.get("error"),
                   "seeds": d.get("seeds", 0),
                   "stalled": rec.get("state") == "fetching" and time.time() - d.get("moving_at", time.time()) > STALL_AFTER,
                   "tid": ident.get("id"), "type": ident.get("type"),
                   "season": (rec.get("pack") or {}).get("season") or ident.get("season")}
            if rec.get("pack"):                # every episode in the pack, skipped ones included
                live_of = {v["index"]: lv for v, lv in zip(vs, lives)}
                row["episodes"] = [{"episode": f.get("episode"), "key": f"file:{f['dest']}" if f.get("dest") else None,
                                    "skip": bool(f.get("skip")), "size": f.get("size"),
                                    "progress": (live_of.get(f.get("index")) or {}).get("progress", 0),
                                    "playable": bool((live_of.get(f.get("index")) or {}).get("playable"))}
                                   for f in every]
                row["ready"] = sum(1 for lv in lives if (lv.get("progress") or 0) >= 1)
                row["wanted"] = len(files)
            out.append(row)
        return out

    def shutdown(self):
        """Flush fastresume for every torrent that changed (seconds, not a re-hash)."""
        for h, handle in list(self.handles.items()):
            if handle.is_valid() and handle.need_save_resume_data():
                self._save_resume(h)
        deadline = time.time() + 8
        while self.pending_saves > 0 and time.time() < deadline:
            time.sleep(0.1)
        self.ses.pause()
