"""Every route of the phone page and the `tv` command: thin skins over the verbs. Reads first, then actions."""
import json, os, re, threading, time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, unquote, urlparse
from xml.sax.saxutils import escape, quoteattr

from .apps import WEB_APP, web_edit, web_lists, web_now, web_open
from .base import box, DISKS, event, HERE, LIB, live, read_json, STATE, write_json
from .disks import DISK
from .later import new_episodes, new_text, remember, watchlist
from .files import delete_item, eject_drive, free_up, spare
from .library import following_episodes, item_name, library, library_groups, resolve
from .links import ALBUM_V, album_files, albums, relay_fetch, relay_playlist, remember_album, undisguise
from .network import OWN_NAME
from .server import problem, Reply, route
from .sound import audio_outputs, bluetooth_devices, bt_connect, BT, set_output, set_sink_volume, sink_volume, volume_view
from .stream import send_film
from .subs import get_sub, GETTING, install_sub, sub_file_lang, subs_answer, subs_beside, subs_for, track_view
from .system import power
from .text import LANG_NAMES, natural, same_lang, VIDEO_EXT
from .titles import frame_for, lib_id, poster_for

DAY = "max-age=86400"


# ---------------------------------------------------------------- the page

@route("GET", "/")
def page(rq):
    """The remote; on the Pi's own Wi-Fi the page that gives it yours, unless there's none to give."""
    setup = box.hotspot and box.hotspot.stage and not box.hotspot.alone
    if setup:
        box.hotspot.asks("page", host=rq.headers.get("Host"), agent=rq.headers.get("User-Agent"))
    with open(f"{HERE}/{'setup' if setup else 'index'}.html", "rb") as f:
        return Reply(f.read(), "text/html; charset=utf-8")


@route("GET", "/icon.svg")
def icon(rq):
    with open(f"{HERE}/icon.svg", "rb") as f:
        return Reply(f.read(), "image/svg+xml", cache=DAY)


@route("GET", "/manifest.json")
def manifest(rq):
    return Reply({"name": "TV", "short_name": "TV", "start_url": "/", "display": "standalone",
                  "background_color": "#0e0f12", "theme_color": "#0e0f12",
                  "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}]}, "application/manifest+json")


# ---------------------------------------------------------------- what's going on

@route("GET", "/status")
def status(rq):
    return box.player.status()


@route("GET", "/live")
def news(rq):
    """/status as server-sent events: at the start, whenever something in it changes, and every 15 s
    (so both ends know the other is still there)."""
    rq.endless("text/event-stream")
    rq.wfile.write(b"retry: 1000\n\n")
    shown, at, seen = None, 0, live.n
    while True:
        s, looked = _look()
        if looked - at > 15 or _differs(shown, s, looked - at):
            rq.wfile.write(b"data: " + json.dumps(s, ensure_ascii=False).encode() + b"\n\n")
            shown, at = s, looked
        # Progress of downloads has no event: every 2 s at least, all phones at the same moment
        n = live.wait(seen, 2 - time.time() % 2)
        if n != seen:
            time.sleep(0.05)                    # one thing rarely changes alone
            seen = live.n


_looking, _last = threading.Lock(), [None, 0, -1]


def _look():
    """(/status, when): one look serves every phone that wants to know about the same moment."""
    with _looking:
        if _last[2] != live.n or time.time() - _last[1] > 0.5:
            _last[2] = live.n
            _last[:2] = box.player.status(), time.time()
        return _last[0], _last[1]


def _differs(a, b, secs):
    """Is there news between two /status? Not the clock: the page lets a playing film's time run by itself."""
    def face(s):
        on = s["session"].get("key")
        return json.dumps([{k: v for k, v in s["session"].items() if k != "position"}, s["fetches"], s["moves"], s["auto_off"], s["sleep"], s["night"], s["typing"],
                           [(c["key"], c["name"]) if c["key"] == on else c for c in s["continue"]],
                           {k: v for k, v in s["health"].items() if k not in ("tempC", "mem_free_mb")},
                           round(s["disk"]["free"] / 1e9), s["app"], s["app_running"]], default=str)
    was, now_at = a["session"].get("position") or 0, b["session"].get("position") or 0
    expected = was + (secs if a["session"].get("state") == "playing" else 0)
    return abs(now_at - expected) > 1.5 or face(a) != face(b)


@route("GET", "/events")
def events(rq):
    since, name, limit, out = _since(rq.q.get("since")), rq.q.get("event", ""), int(rq.q.get("limit", 500)), []
    try:
        with open(f"{STATE}/events.ndjson", errors="replace") as f:
            lines = f.read().splitlines()
    except FileNotFoundError:
        lines = []
    for line in reversed(lines):
        try:                                    # a line cut short (or zeroed) by a power cut: skip it
            ev = json.loads(line.strip("\0 \n"))
            if (not since or ev["at"] >= since) and ev["event"].startswith(name):
                out.append(ev)
        except (ValueError, KeyError, TypeError):
            continue
        if len(out) >= limit:
            break
    return out[::-1]


def _since(s):
    if s and (m := re.fullmatch(r"(\d+)([mhd])", s)):
        delta = timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[m[2]]: int(m[1])})
        return (datetime.now(timezone.utc) - delta).isoformat(timespec="seconds")
    return s


# ---------------------------------------------------------------- what's here

@route("GET", "/library")
def all_files(rq):
    return [{**i, "mark": box.player.marks.get(i["key"])} for i in library()]


@route("GET", "/shows")
def shows(rq):
    shows, films = library_groups(box.player.marks)
    for sh in shows:
        sh["id"] = lib_id(sh["dir"], sh["episodes"][0]["key"])
    for f in films:
        f["id"] = lib_id(f["key"], f["key"]) if not f.get("fetching") else None
    return {"shows": shows, "films": films, "disks": DISK.view(), "watchlist": watchlist(),
            "new": [{**s, "text": new_text(s)} for s in new_episodes()]}


@route("POST", "/watchlist")
def watchlist_edit(rq):
    """{id, type, name, year, poster, rating}: a title for later; with on: false it goes."""
    return remember(rq.body, rq.body.get("on", True))


@route("GET", "/shelves")
def shelves(rq):
    lib = [i for i in library() if not i.get("fetching")]
    rows = [{"shelf": "Continue watching", "items": box.player.continue_list()}]
    rows += [{"shelf": f, "items": [i for i in lib if i["folder"] == f]} for f in sorted({i["folder"] for i in lib}, key=natural)]
    return [r for r in rows if r["items"]]


@route("GET", "/albums")
def album_list(rq):
    """Newest first, each video with its place."""
    s, marks, out = box.player.session, box.player.marks, []
    on = s.get("key") if s.get("state") in ("playing", "paused") else None
    for url, al in sorted(albums().items(), key=lambda kv: kv[1]["at"], reverse=True):
        if al.get("v") != ALBUM_V and not al.get("refreshing"):      # read by an older album_files: again
            al["refreshing"] = True
            threading.Thread(target=lambda u=url, at=al["at"]: remember_album(u, *album_files(u), at=at), daemon=True).start()
        videos = [{**it, "key": "url:" + it["url"], "mark": marks.get("url:" + it["url"]), "playing": on == "url:" + it["url"]}
                  for it in al["items"]]
        out.append({"url": url, "title": al.get("title") or urlparse(url).netloc, "at": al["at"], "videos": videos,
                    "playing": any(v["playing"] for v in videos)})
    return out


@route("DELETE", "/albums")
def forget_album(rq):
    """Off the list; the videos' places stay."""
    gone = albums().pop(rq.q.get("url", ""), None)
    if gone:
        write_json("albums.json", albums())
    return {"ok": bool(gone)}


@route("GET", "/thumb/{key:rest}")
def picture(rq, key):
    poster = poster_for(key)
    if poster:
        return Reply(b"", code=302, cache=DAY, headers={"Location": poster})
    with open(frame_for(key), "rb") as f:
        return Reply(f.read(), "image/jpeg", cache=DAY)


@route("GET", "/stream/{key:rest}")
def stream(rq, key):
    box.player.sending.append(key)
    try:
        return send_film(rq, resolve(key))
    except FileNotFoundError:
        rec = box.fetcher and box.fetcher.by_key(key)
        if not rec or not rec.get("file"):
            raise
        return send_film(rq, box.fetcher.file_path(rec), rec, wait=rq.q.get("wait") == "1")
    finally:
        box.player.sending.remove(key)


@route("GET", "/open/{key:rest}")
def open_elsewhere(rq, key):
    """A small playlist file with the film's address: the computer that asks opens it in its own player.
    A Mac may give .m3u to its Music app; .xspf belongs to VLC there. Other players know only .m3u."""
    if not (box.fetcher and box.fetcher.by_key(key)):
        resolve(key)
    name, url = " ".join(item_name(key).split()), f"http://{rq.headers.get('Host')}/files/{quote(key[5:])}"
    if "Macintosh" in rq.headers.get("User-Agent", ""):
        ext, ctype, text = "xspf", "application/xspf+xml", (
            '<?xml version="1.0" encoding="UTF-8"?>\n<playlist version="1" xmlns="http://xspf.org/ns/0/"><trackList><track>'
            f"<location>{escape(url)}</location><title>{escape(name)}</title></track></trackList></playlist>\n")
    else:
        ext, ctype, text = "m3u", "audio/x-mpegurl", f"#EXTM3U\n#EXTINF:-1,{name}\n{url}\n"
    return Reply(text.encode(), ctype, cache="no-store",
                 headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name, safe='')}.{ext}"})


def sub_langs():
    return box.catalog.cfg.get("subtitle_langs", ["eng"])


@route("GET", "/files/{path:rest}")
def files(rq, path):
    """The library as folders of files, for players on other devices: a film, and its downloaded subtitles beside it.
    MX Player reads the folder's list, or asks for <film>.srt, and so finds them by itself."""
    folder, _, name = path.rpartition("/")
    if os.path.splitext(name)[1].lower() in VIDEO_EXT:
        rq.q["wait"] = "1"
        return stream(rq, f"file:{path}")
    keys = [i["key"] for i in library()]
    if name and any(os.path.dirname(k[5:]) == path for k in keys):      # a folder without its last /, as MX Player asks for it
        return Reply(b"", code=301, headers={"Location": f"/files/{quote(path)}/"})
    if GETTING.acquire(timeout=10):          # a subtitle that's on its way is worth the wait
        GETTING.release()
    films = [k for k in keys if os.path.dirname(k[5:]) == folder]
    subs = {n: f for key in films for n, _, f in subs_beside(key, sub_langs())}
    if name not in subs and (name or not films):
        raise FileNotFoundError(path)
    event("files", path=path, agent=rq.headers.get("User-Agent"))
    if name:
        with open(subs[name], "rb") as f:
            return Reply(f.read(), "application/x-subrip")
    rows = "".join(f"<li><a href={quoteattr(quote(n))}>{escape(n)}</a></li>\n" for n in sorted([*map(os.path.basename, films), *subs]))
    title = f"Index of /files/{escape(folder)}"
    return Reply(f"<!DOCTYPE html><html><head><title>{title}</title></head><body><h1>{title}</h1><ul>\n{rows}</ul></body></html>\n".encode(),
                 "text/html; charset=utf-8", cache="no-store")


@route("GET", "/subfiles/{key:rest}")
def subtitle_files(rq, key):
    """What a phone can take: the preferred languages first, without a url where there's none here yet (POST gets it)."""
    folder, langs = quote(os.path.dirname(key[5:])), sub_langs()
    here = [{"lang": lang, "code": sub_file_lang(f), "url": f"/files/{folder}/{quote(name)}"} for name, lang, f in subs_beside(key, langs)]
    want = [[x for x in here if same_lang(x["code"], c)] or [{"lang": LANG_NAMES.get(c, c), "code": c, "url": None}] for c in langs]
    first = [x for xs in want for x in xs]
    return first + [x for x in here if x not in first]


@route("POST", "/subfiles/{key:rest}")
def get_subtitle_file(rq, key):
    get_sub(key, rq.body["lang"], box.player, box.catalog.cfg)
    return subtitle_files(rq, key)


@route("POST", "/afar/{key:rest}")
def afar(rq, key):
    """For a player on another machine that plays /stream/<key> (pi/lan.py). {}: what to play, and from where.
    {tracks: the film's subtitle tracks}: which subtitles. {position, duration, final?, at?}: its place."""
    b, p = rq.body, box.player
    if "position" in b:
        return p.place_afar(key, float(b["position"]), float(b.get("duration") or 0), b.get("at"), bool(b.get("final")))
    if "tracks" in b:
        files, pick, want, _, delay, _ = p.pick_subs(key, b["tracks"])
        return {"off": pick == "off", "ff": pick.get("ff") if isinstance(pick, dict) else None, "delay": delay or 0,
                "files": [{"url": f"/subfile/{quote(key, safe='')}?f={quote(os.path.basename(f))}", "title": p.sub_title(f),
                           "lang": sub_file_lang(f), "on": f == want} for f in files]}
    ready = True
    try:
        resolve(key)
    except FileNotFoundError:
        rec = box.fetcher and box.fetcher.by_key(key)
        if not rec:
            raise
        if box.fetcher.records[rec["hash"]].get("paused"):
            box.fetcher.pause(rec["hash"], False, "playing it on the computer")
        ready = bool(box.fetcher.live(rec).get("playable"))
    p.afar = key, time.monotonic()
    event("play.afar", key=key, ready=ready)
    return {"name": item_name(key), "start": p.resume_at(key), "ready": ready, "next": next(iter(following_episodes(key)), None)}


@route("GET", "/subfile/{key:rest}")
def subtitle_file(rq, key):
    path = next((f for f in subs_for(key) if os.path.basename(f) == rq.q.get("f")), None)
    if not path:
        raise FileNotFoundError(rq.q.get("f"))
    with open(path, "rb") as f:
        return Reply(f.read(), "application/x-subrip")


@route("GET", "/relay/{rid:relay}/{kind:piece}/{name}")
def relay(rq, rid, kind, name):
    target = rq.q.get("u") or ""
    data, ctype = relay_fetch(rid, target)
    if kind == "pl" or data.lstrip()[:7] == b"#EXTM3U":
        return Reply(relay_playlist(rid, target, data.decode("utf-8", "replace")).encode(), "application/vnd.apple.mpegurl", cache="no-store")
    if kind in ("seg", "map"):
        data = undisguise(data)
        ctype = "video/mp4" if data[4:8] in (b"ftyp", b"moof", b"styp", b"sidx") else "video/mp2t"
    return Reply(data, ctype or "application/octet-stream", cache="no-store")


# ---------------------------------------------------------------- what there is to find

@route("GET", "/find")
def find(rq):
    return box.catalog.find(rq.q.get("q", ""))


@route("GET", "/discover")
def discover(rq):
    return box.catalog.discover(rq.q.get("genre"))


@route("GET", "/genres")
def genres(rq):
    return box.catalog.genres()


@route("GET", "/title/{tid:rest}")
def title(rq, tid):
    return box.catalog.title(tid, rq.q.get("type"), box.player.marks)


@route("GET", "/sources/{tid:rest}")
def sources(rq, tid):
    return box.catalog.sources(tid, rq.q.get("s"), rq.q.get("e"), pack=rq.q.get("pack") == "1")


# ---------------------------------------------------------------- playing

@route("POST", "/play")
def play(rq):
    b, p = rq.body, box.player
    how = {"why": b.get("why", "request"), "start": b.get("start"), "wake": b.get("wake", True)}
    if b.get("url"):                            # a direct source: straight to mpv, never stored
        return p.play("url:" + b["url"], name=b.get("name"), **how)
    if b.get("path"):
        full = os.path.realpath(b["path"])
        if full.startswith(os.path.realpath(DISKS) + os.sep):
            b["key"] = "file:@" + os.path.relpath(full, DISKS)
        elif full.startswith(os.path.realpath(LIB) + os.sep):
            b["key"] = "file:" + os.path.relpath(full, LIB)
        else:
            raise ValueError("path must be inside the library or on a plugged-in disk")
    return p.play(b["key"], **how) if b.get("key") else p.resume_last("api")


@route("POST", "/ctl")
def control(rq):
    return box.player.ctl(rq.body["cmd"], rq.body.get("value"))


@route("POST", "/mark/{key:rest}")
def mark(rq, key):
    return box.player.set_watched(key, bool(rq.body.get("watched", True)))


@route("DELETE", "/mark/{key:rest}")
def forget(rq, key):
    box.player.forget(key)
    event("mark.forgotten", key=key)
    return {"ok": True, "forgot": key}


@route("GET", "/tracks")
def tracks(rq):
    return track_view(box.player)


@route("GET", "/subs")
def find_subtitles(rq):
    key = rq.q.get("key") or box.player.session.get("key") or box.player.session.get("last")
    if not key:
        raise ValueError("nothing playing; pass key=")
    return subs_answer(key, box.catalog.cfg, box.player, rq.q.get("lang"),
                       {"q": rq.q.get("q"), "season": rq.q.get("s"), "episode": rq.q.get("e")})


@route("POST", "/subs")
def take_subtitle(rq):
    b = rq.body
    if b.get("n") is None:
        return install_sub(b.get("key") or box.player.session.get("key"), b, box.player)
    last = read_json("last-subs.json", {})
    pick = next((x for x in last.get("subs", []) if x["n"] == int(b["n"])), None)
    if not pick:
        raise ValueError(f"no subtitle #{b['n']} in the last list")
    return install_sub(last["key"], pick, box.player)


# ---------------------------------------------------------------- downloads and files

def _downloads():
    if not box.fetcher:
        raise ConnectionError("downloads are still starting" if not box.downloads_ready.is_set() else "downloads did not start: see journalctl -u tvd")
    return box.fetcher


@route("GET", "/fetches")
def fetches(rq):
    return box.fetcher.status() if box.fetcher else []


@route("POST", "/fetch")
def fetch(rq):
    """Grab one explicitly picked source: {n} from last-sources.json, or {source, identity},
    or {magnet}. keep=false is Play (temporary), true is Download."""
    b, dl = rq.body, _downloads()
    why, ident = b.get("why") or "picked", b.get("identity") or {}
    play, keep, wake = bool(b.get("play")), bool(b.get("keep", not b.get("play"))), b.get("wake", True)
    if play and (no := box.player.no_tv()):
        return no
    if b.get("n") is not None:
        last = read_json("last-sources.json", {})
        src = next((x for x in last.get("sources", []) if x.get("n") == int(b["n"])), None)
        if not src:
            raise ValueError(f"no source #{b['n']} in the last list")
        ident, why = last["identity"], f"{why} #{b['n']}"
    elif b.get("magnet") or b.get("hash"):
        src = _magnet(b.get("magnet") or "", b.get("hash") or "", b.get("file_index"))
    else:
        src = b["source"]
    if src.get("kind") != "url":
        return dl.grab(src, ident, why, keep=keep, play=play, wake=wake)
    if keep:
        raise ValueError("direct links are play-only")
    name = ident.get("name")
    if ident.get("season") is not None:
        name = f"{name} S{int(ident['season']):02d}E{int(ident['episode']):02d}"
    return box.player.play("url:" + src["url"], why=why, wake=wake, name=name)


def _magnet(magnet, infohash, file_index):
    m = re.search(r"btih:([0-9a-fA-F]{40})", magnet) or re.fullmatch(r"([0-9a-fA-F]{40})", infohash)
    if not m:
        raise ValueError("need a v1 magnet or a 40-hex infohash")
    dn = re.search(r"[?&]dn=([^&]+)", magnet)
    return {"kind": "torrent", "hash": m[1].lower(), "file_index": file_index,
            "release": unquote(dn[1]).replace("+", " ") if dn else None,
            "trackers": [unquote(t) for t in re.findall(r"[?&]tr=([^&]+)", magnet)]}


def _shared(text, why):
    """Plays what someone pasted, or shared from another app: a magnet in it as it downloads (with the TV off it goes
    to the library), else the first link. `text` of the answer says what happens."""
    if magnet := re.search(r"magnet:\?\S+", text):
        src, keep = _magnet(magnet[0], "", None), bool(box.player.no_tv())
        return {"text": "The TV is off: it downloads into the library" if keep else "It plays on the TV as soon as enough is here",
                **_downloads().grab(src, {}, why, keep=keep, play=not keep)}
    if link := re.search(r"https?://[^\s<>\"]+", text):
        r = box.player.play("url:" + link[0], why=why)
        return {"text": r.get("error") or r.get("queued") or "Playing on the TV", **r}
    raise ValueError("There is no link in that")


@route("POST", "/share")
def share(rq):
    """{text}, from the page. Or the text alone (text/plain), from a phone's share menu: a line for a person comes back."""
    if rq.headers.get_content_type() != "text/plain":
        return _shared(rq.body["text"], rq.body.get("why") or "shared")
    try:
        said = _shared(rq.body["text"], "shared from a phone")["text"]
    except (ValueError, OSError) as e:
        said = str(e)                            # not an error for the app that sends it: it would hide the words
    return Reply((said + "\n").encode(), "text/plain; charset=utf-8")


@route("GET", "/share.json")
def share_setup(rq):
    """For the Android app "HTTP Shortcuts", which imports it: then Pi TV is in the phone's share menu. It sends to the
    address by which the phone asked for this."""
    ids = [f"7e1e5d0a-91aa-4c1e-9d6e-5a3b0c2f7b0{n}" for n in (1, 2, 3)]           # the same each time: again is an update
    return {"version": 92, "compatibilityVersion": 90,
            "variables": [{"id": ids[0], "key": "shared", "type": "constant", "value": "", "isShareText": True}],
            "categories": [{"id": ids[1], "name": "Pi TV", "shortcuts": [
                {"id": ids[2], "name": "Pi TV", "description": "Play a link on the TV", "iconName": "flat_color_tv", "method": "POST",
                 "url": f"http://{rq.headers.get('Host')}/share", "requestBodyType": "custom_text", "contentType": "text/plain",
                 "bodyContent": "{{%s}}" % ids[0], "timeout": 30000,
                 "responseHandling": {"uiType": "toast", "successOutput": "response", "failureOutput": "simple"}}]}]}


@route("POST", "/fetch/{h:hash}/keep")
def keep_fetch(rq, h):
    return _downloads().keep(h)


@route("POST", "/fetch/{h:hash}/pause")
def pause_fetch(rq, h):
    return _downloads().pause(h, bool(rq.body.get("paused", True)), why=rq.body.get("why", "phone"))


@route("POST", "/fetch/{h:hash}/skip")
def skip_episode(rq, h):
    return _downloads().set_skip(h, rq.body["episode"], bool(rq.body.get("skip", True)), why=rq.body.get("why", "phone"))


@route("DELETE", "/fetch/{h}")
def remove_fetch(rq, h):
    return _downloads().remove(h.lower(), delete=rq.q.get("keep_files", "0") != "1", why="request")


@route("DELETE", "/item/{key:rest}")
def remove_item(rq, key):
    return delete_item(box.player, key, why="phone")


@route("GET", "/spare")
def spare_list(rq):
    """What can go without a loss when space runs low."""
    return spare(box.player)


@route("POST", "/spare")
def spare_delete(rq):
    return free_up(box.player, rq.body["keys"], why="phone")


@route("POST", "/move")
def move(rq):
    b = rq.body
    return box.mover.add(b.get("keys") or ([b["key"]] if b.get("key") else []), b["disk"], why=b.get("why") or "phone")


@route("DELETE", "/move/{job}")
def cancel_move(rq, job):
    return box.mover.cancel(job)


@route("POST", "/disk/{name}/eject")
def eject(rq, name):
    return eject_drive(box.player, name)


# ---------------------------------------------------------------- sound

@route("GET", "/audio")
def audio(rq):
    return {"outputs": audio_outputs(), "bluetooth": bluetooth_devices(), "volume": volume_view(sink_volume()), **BT.view()}


@route("POST", "/audio")
def choose_output(rq):
    return set_output(rq.body["output"])


@route("GET", "/audio/volume")
def volume_now(rq):
    return volume_view(sink_volume())


@route("POST", "/audio/volume")
def volume(rq):
    """The device's volume: the TV output, or the speaker itself."""
    b, p = rq.body, box.player
    if b.get("mute"):
        v = sink_volume(mute=True)
    elif b.get("set") is not None:
        v = set_sink_volume(b["set"])
    else:
        v = sink_volume(int(b.get("step", 5)))
    v = volume_view(v)
    if p.session.get("state") in ("playing", "paused"):
        p.say(f"{v['output']} · {'muted' if v['muted'] else str(v['percent']) + '%'}", 1500)
    return {"ok": True, **v}


@route("POST", "/bluetooth/scan")
def bt_scan(rq):
    return BT.scan()


@route("POST", "/bluetooth/pair")
def bt_pair(rq):
    return BT.pair(rq.body["mac"])


@route("POST", "/bluetooth/connect")
def bt_on(rq):
    return bt_connect(rq.body["mac"], True)


@route("POST", "/bluetooth/disconnect")
def bt_off(rq):
    return bt_connect(rq.body["mac"], False)


# ---------------------------------------------------------------- apps, and the box itself

def _apps():
    if not box.apps:
        raise ValueError("only on the Pi")
    return box.apps


@route("GET", "/apps")
def apps(rq):
    a = box.apps
    return {"apps": [{"id": k, "name": x["name"]} for k, x in (a.available() if a else {}).items()],
            "active": a.active if a else None, "running": a.running if a else None}


@route("POST", "/apps/leave")
def leave_app(rq):
    """Back to Pi TV, the app frozen behind it."""
    return _apps().leave(rq.body.get("why") or "phone")


@route("POST", "/apps/{app}")
def open_app(rq, app):
    return _apps().open(app, why=rq.body.get("why") or "phone")


@route("DELETE", "/apps")
def close_app(rq):
    """End it (its memory back); Pi TV if it was on."""
    return _apps().close("phone")


@route("GET", "/web")
def web(rq):
    return {**web_lists(), "now": web_now(), "ready": WEB_APP in (box.apps.available() if box.apps else {})}


@route("POST", "/web")
def web_change(rq):
    return web_edit(rq.body)


@route("POST", "/web/open")
def web_show(rq):
    return web_open(rq.body["url"], why=rq.body.get("why") or "phone")


@route("POST", "/cec/claim")
def claim_remote(rq):
    """A person's "reconnect the remote": may switch the TV to us."""
    if not box.cec.dev:
        raise ConnectionError("no CEC adapter (is the TV on?)")
    box.cec.claim()
    event("cec.claimed", why=rq.body.get("why") or "phone: reconnect remote")
    return {"ok": True}


@route("GET", "/setup")
def setup_view(rq):
    return box.hotspot.view()


@route("POST", "/setup")
def setup(rq):
    """{name, password}: the TV joins that Wi-Fi. {alone: true}: there is none, "/" is the remote from now on; false: set up after all."""
    if "alone" in rq.body:
        box.hotspot.stay(bool(rq.body["alone"]))
    else:
        box.hotspot.join(rq.body["name"], rq.body.get("password") or "")
    return {"ok": True}


@route("POST", "/type")
def type_text(rq):
    """{text, done?}: into the keyboard that's on the TV (/status `typing`)."""
    text, done = str(rq.body["text"])[:500], bool(rq.body.get("done"))
    if box.menu and box.menu.typing():
        box.menu.type(text, done)
    elif box.apps:
        box.apps.type(text, done)
    else:
        raise ValueError("the TV asks for no text now")
    return {"ok": True}


@route("POST", "/sleep")
def sleep_timer(rq):
    """{minutes} or {end: true}: the TV off then; {}: not at all."""
    if not box.sleep:
        raise ValueError("only on the Pi")
    return box.sleep.set(rq.body.get("minutes"), bool(rq.body.get("end")))


@route("POST", "/power")
def power_button(rq):
    action = rq.body.get("action")
    if action == "after-downloads":
        return box.auto_off.set(rq.body.get("on", True))
    answer = power(action)
    box.player.say("Shutting down — press the button on the Pi to turn it back on" if action == "off" else "Restarting…", 8000)
    return answer


@route("GET", "/{path:rest}")
def elsewhere(rq, path):
    """Last of all: a phone on the Pi's own Wi-Fi asks for some page of the internet. It sees that it must "sign in"."""
    if box.hotspot and box.hotspot.stage:
        box.hotspot.asks(path, host=rq.headers.get("Host"))
        return Reply(b"", code=302, cache="no-store", headers={"Location": f"http://{OWN_NAME}/"})
    return problem(404, "no such endpoint")
