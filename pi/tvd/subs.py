"""Subtitles: found, repaired, installed, and which ones belong to a file."""
import collections, hashlib, os, re, struct, threading
import urllib.error, urllib.parse, urllib.request

from .base import box, event, ROOT, SUBS, write_durable, write_json
from .text import clean, LANG_NAMES, same_lang
from .library import resolve
from .titles import identity_for
from .catalog import http_json, ident_id


GETTING = threading.Lock()             # held while get_sub is at it


def subs_dir(key):
    return f"{SUBS}/{hashlib.sha1(key.encode()).hexdigest()[:16]}"


def subs_for(key):
    d = subs_dir(key)
    return [os.path.join(d, f) for f in os.listdir(d)] if os.path.isdir(d) else []


def here(path):
    """A saved path under media/tv, as it is on this machine: the stick is /media/tv on the
    Pi and /run/media/… in a computer (pc.py)."""
    return f"{ROOT}/{path.split('/media/tv/', 1)[1]}" if "/media/tv/" in path else path


def sub_file_lang(path):
    """Downloads are saved as <lang>-<id>.srt."""
    return os.path.basename(path).split("-", 1)[0]


def given_name(path):
    """What a person called a subtitle file they made ("natural"); "" for a downloaded one, which has a number."""
    name = os.path.splitext(os.path.basename(path))[0][len(sub_file_lang(path)) + 1:]
    return name if re.search("[a-z]", name) else ""


def preferred_first(files, langs):
    """The preferred languages in their order (English, unless config says otherwise), then the rest; the newest of each first."""
    place = lambda f: next((i for i, c in enumerate(langs) if same_lang(sub_file_lang(f), c)), len(langs))
    return sorted(files, key=lambda f: (place(f), -os.path.getmtime(f)))


def subs_beside(key, langs):
    """[(file name, language, path)]: the downloaded subtitles as if they lay beside the film, for players that look there.
    The first has exactly the film's name, which such a player shows by itself; the others have their language in it too."""
    stem, out = os.path.splitext(os.path.basename(key))[0], {}
    files = preferred_first(subs_for(key), langs)
    for f in files:
        code = sub_file_lang(f)
        lang = f"{LANG_NAMES.get(code, code)} {given_name(f)}".strip()
        names = (f"{stem}{tail}.srt" for tail in ("" if f == files[0] else f".{lang}", *(f".{lang} {n}" for n in range(2, 99))))
        out[next(n for n in names if n not in out)] = lang, f
    return [(name, lang, f) for name, (lang, f) in out.items()]


def os_hash(path):
    """OpenSubtitles' file hash: size + the 64-bit little-endian sum of the first
    and last 64 KiB. A match means a subtitle timed for exactly this file."""
    size = os.path.getsize(path)
    if size < 2 * 65536:
        return None, size
    h = size
    with open(path, "rb") as f:
        for off in (0, size - 65536):
            f.seek(off)
            h += sum(struct.unpack("<8192Q", f.read(65536)))
    return f"{h & 0xFFFFFFFFFFFFFFFF:016x}", size


def sub_tracks(player, key):
    """Subtitle tracks already in what's playing (embedded, sidecar, or added)."""
    if player.session.get("key") != key or player.session.get("state") == "stopped":
        return []
    tracks = player.mpv.get("track-list", []) or []
    return [{"id": t["id"], "lang": t.get("lang"), "title": t.get("title"), "selected": bool(t.get("selected")),
             "external": bool(t.get("external")), "forced": bool(t.get("forced"))}
            for t in tracks if t.get("type") == "sub"]


def track_view(player):
    """What's playing's subtitle and audio tracks, and subtitle timing: no network."""
    s = player.session
    if not s.get("key") or s.get("state") == "stopped":
        return {"sub": [], "audio": [], "sub_delay": 0}
    tracks = player.mpv.get("track-list", []) or []
    return {"sub": sub_tracks(player, s["key"]),
            "audio": [{"id": t["id"], "lang": t.get("lang"), "title": t.get("title"), "selected": bool(t.get("selected")),
                       "channels": t.get("demux-channel-count")} for t in tracks if t.get("type") == "audio"],
            "sub_delay": player.mpv.get("sub-delay", 0) or 0}


def subs_answer(key, cfg, player, lang=None, fix=None):
    """The sheet's whole answer: tracks we already have, plus a search that may fail
    on its own (no internet, no catalog match) without hiding the tracks."""
    out = {"key": key, "tracks": sub_tracks(player, key), "subs": [],
           "delay": player.mpv.get("sub-delay", 0) if player.session.get("key") == key else 0}
    try:
        out.update(find_subs(key, cfg, lang, player=player, fix=fix))
    except FileNotFoundError as e:
        out["search_error"] = f"Couldn't identify this video in the catalog ({e})."
    except ValueError as e:
        out["search_error"] = str(e)
    except (urllib.error.URLError, OSError) as e:
        out["search_error"] = f"The Pi couldn't reach the subtitle service ({getattr(e, 'reason', e)})."
    return out


RELEASE_SOURCES = {"bluray": "bluray", "bdrip": "bluray", "brrip": "bluray", "bdremux": "bluray", "remux": "bluray",
                   "webdl": "web", "webrip": "web", "web": "web", "amzn": "web", "nf": "web", "dsnp": "web",
                   "hdtv": "hdtv", "pdtv": "hdtv", "dvdrip": "dvd", "dvd": "dvd", "hdrip": "web"}


def release_bits(name):
    """Words, release group, and source family of a release name."""
    n = os.path.splitext(name or "")[0] if re.search(r"\.\w{2,4}$", name or "") else (name or "")
    words = set(re.split(r"[ ._\-\[\]()]+", n.lower())) - {""}
    flat = re.sub(r"[^a-z0-9]", "", n.lower())
    group = re.search(r"-([A-Za-z0-9]+)(?:\[[^\]]*\])?$", n.strip())
    source = next((v for k, v in RELEASE_SOURCES.items() if k in words or (len(k) > 3 and k in flat)), None)
    return words, (group[1].lower() if group else None), source


def release_for(key):
    """The most telling name we have for an item's release: the file's own name
    inside the torrent (library files are renamed), else the torrent's name."""
    v = box.fetcher.by_key(key) if box.fetcher and key.startswith("file:") else None
    names = [os.path.basename(v["file"]) if v and v.get("file") else None, v and v.get("name"),
             os.path.basename(key[5:]) if key.startswith("file:") else None]
    return " ".join(n for n in names if n)


def find_subs(key, cfg, lang=None, save=True, player=None, fix=None):
    """Subtitles for key, best first: the preferred language, then a hash match (timed
    for this exact file), the same release group, the same source (web / bluray /
    hdtv), the same frame rate, and shared words in the release name.
    fix = {"q": title, "season", "episode"}: the person's correction of what this is.
    "langs" is every language there is for it, to pick from (then asked for with lang):
    a list of 30 is full after the preferred ones."""
    fix = {k: v for k, v in (fix or {}).items() if v not in (None, "")}
    try:
        ident, release = identity_for(key)
    except FileNotFoundError:
        if not fix.get("q"):
            raise
        ident, release = {}, None
    if fix:
        ident = dict(ident)
        if fix.get("q"):
            want = "series" if fix.get("season") else None
            hits = [h for h in box.catalog.find(fix["q"]) if not want or h["type"] == want]
            if not hits:
                raise FileNotFoundError(f"no catalog match for '{fix['q']}'")
            ident = {"id": hits[0]["id"], "type": hits[0]["type"], "name": hits[0]["name"]}
        if fix.get("season") and fix.get("episode"):
            ident.update(type="series", season=int(fix["season"]), episode=int(fix["episode"]))
        elif ident.get("type") == "movie":
            ident.pop("season", None), ident.pop("episode", None)
    base = f"{cfg['addons']['subtitles'].rstrip('/')}/subtitles/{ident['type']}/{ident_id(ident)}"
    extra = {}
    try:
        path = resolve(key)
        v = box.fetcher.by_key(key) if box.fetcher else None
        if not v or v.get("state") != "fetching":      # a half-fetched file hashes to nonsense
            h, size = os_hash(path)
            if h:
                extra = {"videoHash": h, "videoSize": str(size)}
    except (FileNotFoundError, ValueError, OSError):
        pass
    rel = release_for(key) or release or ""
    if extra:
        extra["filename"] = os.path.basename(rel.split(" ")[0]) or "video"
    subs = None
    if extra:
        try:
            subs = http_json(f"{base}/{urllib.parse.urlencode(extra, quote_via=urllib.parse.quote)}.json",
                             ttl=3600).get("subtitles", [])
        except (urllib.error.URLError, OSError, ValueError):
            subs = None                        # extras are optional; ask again without them
    if subs is None:
        subs = http_json(f"{base}.json", ttl=3600).get("subtitles", [])
    preferred = cfg.get("subtitle_langs", ["eng"])
    langs = [lang] if lang else preferred
    count = collections.Counter(x["lang"] for x in subs)
    there = sorted(({"lang": c, "name": LANG_NAMES.get(c, c), "n": n} for c, n in count.items()),
                   key=lambda x: (next((i for i, p in enumerate(preferred) if same_lang(p, x["lang"])), len(preferred)), x["name"]))
    words, group, source = release_bits(rel)
    fps = player.mpv.get("container-fps") if player and player.session.get("key") == key else None

    def facts(x):
        xw, xg, xs = release_bits(x.get("movieReleaseName") or x.get("subtitleFileName") or "")
        xg = (x.get("releaseGroup") or xg or "").lower() or None
        return {"hash": x.get("m") == "h", "group": bool(group and xg == group),
                "source": bool(source and xs == source),
                "fps": bool(fps and x.get("fpsMilli") and abs(x["fpsMilli"] / 1000 - fps) < 0.05),
                "same": len(words & xw)}

    def rank(x):
        li = next((i for i, l in enumerate(langs) if same_lang(l, x["lang"])), len(langs))
        f = x["_f"]
        return (li, not f["hash"], not f["group"], not f["source"], not f["fps"], -f["same"])
    for x in subs:
        x["_f"] = facts(x)
    subs = sorted((x for x in subs if not lang or same_lang(x["lang"], lang)), key=rank)[:30]

    def label(f):
        return ("exact match" if f["hash"] else "same release" if f["group"]
                else "same source" if f["source"] else "")
    out = [{"n": i, "id": x["id"], "lang": x["lang"], "release": x.get("movieReleaseName") or x.get("subtitleFileName"),
            "url": x["url"], "match": label(x["_f"])} for i, x in enumerate(subs, 1)]
    if save:
        write_json("last-subs.json", {"key": key, "subs": out})
    return {"key": key, "identity": ident, "langs": there, "subs": out}


SRT_TIME = re.compile(rb"\s*(\d+:\d\d:\d\d)[,.](\d{1,3})\s*-->\s*(\d+:\d\d:\d\d)[,.](\d{1,3})(.*)")


def tidy_srt(data):
    """An .srt as players want it: numbered from 1, one blank line between subtitles. People
    upload all sorts, and mpv refuses a whole file over a missing first number. On bytes: the
    encoding stays as it is. Without any timing line it isn't an .srt: left alone."""
    subs, before = [], b""
    for line in data.removeprefix(b"\xef\xbb\xbf").replace(b"\r\n", b"\n").replace(b"\r", b"\n").split(b"\n"):
        if m := SRT_TIME.fullmatch(line):
            if subs and before.strip().isdigit():      # right above a time: its number, not text
                subs[-1][1].pop()
            subs.append((b"%s,%s --> %s,%s%s" % (m[1], m[2].ljust(3, b"0"), m[3], m[4].ljust(3, b"0"), m[5]), []))
        elif subs and line.strip():
            subs[-1][1].append(line)
        before = line
    return b"\n".join(b"%d\n%s\n%s\n" % (i, t, b"\n".join(text)) for i, (t, text) in enumerate(subs, 1)) or data


def albanian_letters(data):
    """The subtitle service reads old Albanian files (Windows' western alphabet) as Baltic: ë and
    ç arrive as ė and ē, letters Albanian doesn't have. On UTF-8 bytes."""
    for wrong, right in ("ėë", "ĖË", "ēç", "ĒÇ"):
        data = data.replace(wrong.encode(), right.encode())
    return data


def install_sub(key, sub, player, why="picked"):
    """Download one subtitle next to the item's other subs and switch to it now."""
    if not re.match(r"https://([a-z0-9-]+\.)*strem\.io/", sub["url"]):
        raise ValueError("subtitle url must come from the subtitles addon")
    req = urllib.request.Request(sub["url"], headers={"User-Agent": "tvd/1"})
    with urllib.request.urlopen(req, timeout=20) as r:
        data = tidy_srt(r.read(5 << 20))
    if same_lang(sub["lang"], "sqi"):
        data = albanian_letters(data)
    d = subs_dir(key)
    os.makedirs(d, exist_ok=True)
    path = f"{d}/{clean(sub['lang'])}-{clean(str(sub['id']))}.srt"
    write_durable(path, data, backup=False)
    live = why != "phone" and player.session.get("key") == key and player.session.get("state") != "stopped"
    if live:
        try:
            player.mpv.cmd("sub-add", path, "select", sub.get("release") or sub["lang"], sub["lang"])
        except RuntimeError:
            os.unlink(path)
            raise ValueError("That subtitle file is damaged — pick another one") from None
        player.remember_subs()
    event("subs.added", key=key, lang=sub["lang"], id=sub["id"], live=live, why=why, match=sub.get("match"))
    return {"ok": True, "path": path, "live": live}


def get_sub(key, lang, player, cfg):
    """A subtitle in lang for a film that plays on a phone: the best one online, unless there's one here. The TV isn't touched."""
    with GETTING:
        if any(same_lang(sub_file_lang(f), lang) for f in subs_for(key)):
            return
        found = [x for x in find_subs(key, cfg, lang, save=False, player=player)["subs"] if same_lang(x["lang"], lang)]
        if not found:
            raise FileNotFoundError(f"no {LANG_NAMES.get(lang, lang)} subtitles online for this one")
        install_sub(key, found[0], player, why="phone")
