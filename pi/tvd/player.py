"""mpv over its socket, and the player: play, remember, pick up where it was."""
import json, os, re, shutil, socket, threading, time
from datetime import datetime, timedelta
from urllib.parse import urlparse

from .base import box, event, live, now, read_json, ROOT, write_json
from .text import fmt_time, LANG_NAMES, same_lang
from .system import health, mem_available_mb
from .links import (
    album_files, album_url_of, file_host, find_link, link_how, LINKS, remember_album, SNIFF_ABORT_MB,
    SNIFF_CAP_MB
)
from .library import following_episodes, item_name, library_groups, locate, playlist, resolve, show_dir
from .subs import find_subs, given_name, here, install_sub, preferred_first, sub_file_lang, subs_for
from .sound import sink_volume


FLUSH_EVERY = 30          # seconds between mark flushes while playing
RESUME_BACKOFF = 5        # resume this many seconds before the mark
FINISHED_FRACTION = 0.95  # stopping past this counts as finished
BOOT = "/proc/sys/kernel/random/boot_id"     # another one after each start of the machine


class Mpv:
    """JSON IPC client. One reader thread; replies matched by request_id."""

    def __init__(self, on_event):
        self.on_event = on_event
        self.sock = None
        self.lock = threading.Lock()
        self.pending = {}
        self.next_id = 1
        self.connected = threading.Event()

    def start(self):
        """Separate from __init__: the owner must hold the reference before the first
        'connected' event fires, or on_connected races into a missing attribute."""
        threading.Thread(target=self._loop, daemon=True, name="mpv").start()

    def _loop(self):
        while True:
            try:
                s = socket.socket(socket.AF_UNIX)
                s.connect(box.mpv_sock)
            except OSError:
                time.sleep(0.2)
                continue
            self.sock = s
            self.connected.set()
            self.on_event({"event": "tvd-connected"})
            buf = b""
            try:
                while True:
                    chunk = s.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        self._dispatch(json.loads(line))
            except (OSError, ValueError):
                pass
            self.connected.clear()
            self.sock = None
            for slot in list(self.pending.values()):
                slot["done"].set()
            self.on_event({"event": "tvd-disconnected"})
            time.sleep(1)

    def _dispatch(self, msg):
        if "request_id" in msg and msg["request_id"] in self.pending:
            slot = self.pending.pop(msg["request_id"])
            slot["reply"] = msg
            slot["done"].set()
        elif "event" in msg:
            self.on_event(msg)

    def cmd(self, *args, timeout=3):
        if not self.connected.is_set():
            raise ConnectionError("mpv is not running")
        with self.lock:
            rid = self.next_id
            self.next_id += 1
            slot = {"done": threading.Event(), "reply": None}
            self.pending[rid] = slot
            self.sock.sendall((json.dumps({"command": list(args), "request_id": rid}) + "\n").encode())
        slot["done"].wait(timeout)
        self.pending.pop(rid, None)
        reply = slot["reply"] or {"error": "timeout"}
        if reply.get("error") != "success":
            raise RuntimeError(f"mpv {args[0]}: {reply.get('error')}")
        return reply.get("data")

    def get(self, prop, default=None):
        try:
            return self.cmd("get_property", prop)
        except (RuntimeError, ConnectionError):
            return default


# Night sound: loud scenes stay as loud, quiet voices come up by about 5 dB (measured on two films, 5.1 mixed to stereo
# as on the TV: the loudness range falls from 11 to 6 LU). It looks at the sound as it comes: no wait after a jump.
# To tune it by ear: threshold (from how quiet on it works) and ratio (how flat), makeup (how loud the whole is).
NIGHT = "@night:lavfi=[aformat=channel_layouts=stereo,acompressor=threshold=0.02:ratio=8:attack=5:release=300:makeup=3,alimiter=limit=0.8:level=0]"


class Player:
    """play + remember. Owns session.json and marks.json."""

    def __init__(self, cec):
        self.cec = cec
        self.lock = threading.RLock()
        self.marks = read_json("marks.json", {})
        self.hidden = read_json("continue-hidden.json", {})   # key -> its updatedAt when taken off Continue
        self.session = read_json("session.json", {"state": "stopped"})
        self.volume = self.session.pop("volume", 100)   # survives mpv restarts
        self.night = self.session.pop("night", False)   # night sound, likewise
        with open(BOOT) as f:
            self.boot = f.read().strip()
        if self.session.pop("boot", None) != self.boot and self.session.get("key"):
            # The Pi was off: a start shows the black screen with its QR code, not the film of last time (OK goes on with it)
            self.session = {"state": "stopped", "last": self.session["key"]}
        self.last_flush = 0
        self.dirty = False
        self.loading = None            # key being loaded; suppresses stale end-file
        self.afar = None               # (key, when it was last heard of): on another machine, from here
        self.sending = []              # the key of every /stream answer that is under way
        self.mpv = Mpv(self.on_mpv)
        self.mpv.start()
        threading.Thread(target=self._ticker, daemon=True, name="ticker").start()

    def say(self, text, ms=2000):
        """A line on the TV, over whatever has the screen. A courtesy: with nothing there to show it, it isn't."""
        if box.apps and box.apps.active:
            return box.apps.toast(text, ms)
        try:
            self.mpv.cmd("show-text", text, ms)
        except (ConnectionError, RuntimeError, OSError):
            pass

    def no_tv(self):
        """With the TV off or unplugged nothing plays on it: nobody would see or hear it, and the place in the film
        would run away. The answer for who asks, or None if the TV is there."""
        if box.screen and not box.screen():
            return {"ok": False, "error": "The TV is off or not connected. Turn it on, then play."}

    # -- verbs

    def play(self, key, why="request", start=None, wake=True, name=None, paused=False):
        if not paused and (no := self.no_tv()):
            event("play.no_tv", key=key, why=why)
            return no
        if box.apps and box.apps.active:              # something to watch: the app steps behind Pi TV
            if why.startswith("recover"):     # ...but not for a reload nobody asked for
                return {"ok": False, "error": f"{box.apps.active} has the screen"}
            box.apps.leave(f"something to play ({why})", film=False)
        f = None
        if box.fetcher and key.startswith("file:"):
            try:
                resolve(key)
            except FileNotFoundError:
                f = box.fetcher.by_key(key)
        if f and box.fetcher.records[f["hash"]].get("paused"):
            box.fetcher.pause(f["hash"], False, f"playing it ({why})")
        if f and not box.fetcher.live(f).get("playable"):
            box.fetcher.autoplay(f["hash"], wake, why, key=key)    # starts by itself at ~5 %
            return {"ok": True, "key": key, "queued": "plays when enough is buffered"}
        if key.startswith("url:") and link_how(key[4:]) is None:
            threading.Thread(target=self._play_page, args=(key, why, start, wake, name, paused), daemon=True).start()
            return {"ok": True, "key": key, "queued": "Finding the video on the page…"}
        path = locate(key)
        if self.session.get("key") not in (None, key) and self.session.get("state") in ("playing", "paused"):
            self._remember_jump()          # switching items is a jump too: 0 brings you back
        if self.session.get("key") == key and self.session.get("state") in ("playing", "paused"):
            if self.session["state"] == "paused":
                self.mpv.cmd("set_property", "pause", False)
            return {"ok": True, "key": key, "noop": True}
        with self.lock:
            self._mark_current(final=True)
            mark = self.marks.get(key, {})
            if start is None:
                start = self.resume_at(key)
            self.loading = key
            name = name or mark.get("name") or item_name(key)
            if key.startswith("url:"):
                self.marks.setdefault(key, {})["name"] = name
            self.session = {"state": "paused" if paused else "playing", "key": key, "name": name,
                            "position": start, "duration": mark.get("duration"),
                            "paused": paused, "queue": following_episodes(key)}
            self._save_session()
        relay = "/relay/" in path
        whole = LINKS.get(key[4:], {}) if key.startswith("url:") and LINKS.get(key[4:], {}).get("how") == "file" else None
        extra = ",ytdl=no" if relay else ""
        if whole:                          # the host wants the page's Referer (%n% quotes a value with commas)
            h = whole.get("headers") or {}
            extra = ",ytdl=no" + "".join(f",{o}=%{len(v.encode())}%{v}" for o, v in
                                         (("referrer", h.get("Referer")), ("user-agent", h.get("User-Agent"))) if v)
        self.mpv.cmd("loadfile", path, "replace", -1, f"start={start:.1f},pause={'yes' if paused else 'no'},aid=auto,sid=auto,sub-delay=0"
                     + extra)
        # ^ every file starts clean: a track or timing picked on the last one must not carry
        #   over (mpv keeps them otherwise); this file's own choice comes back in _attach_subs
        if wake:                       # TV power/input only on behalf of a person (04-agent.md)
            self.cec.wake()
        event("play.started", key=key, at_position=round(start), why=why)
        return {"ok": True, "key": key, "from": round(start)}

    def resume_at(self, key):
        mark = self.marks.get(key, {})
        pos, dur = mark.get("position") or 0, mark.get("duration") or 0
        return max(0, pos - RESUME_BACKOFF) if not mark.get("finished") and pos > 30 and (not dur or pos < dur - 60) else 0

    def ctl(self, cmd, value=None):
        m = self.mpv
        if cmd == "pause":
            v = {"toggle": None, None: None, True: True, False: False, "true": True, "false": False}.get(value, None)
            if not v and self.session.get("paused") and (no := self.no_tv()):
                return no
            if v is None:
                m.cmd("cycle", "pause")
            else:
                m.cmd("set_property", "pause", v)
        elif cmd == "seek":
            self._remember_jump()
            s = str(value)
            if s[:1] in "+-":
                m.cmd("osd-msg-bar", "seek", float(s), "relative")
            else:
                m.cmd("osd-msg-bar", "seek", float(s), "absolute")
        elif cmd == "next":
            q = self.session.get("queue") or []
            if not q:
                return {"ok": False, "error": "queue is empty"}
            return self.play(q[0], why="next")
        elif cmd == "prev":
            key = self.session.get("key")
            if not key:
                return {"ok": False, "error": "nothing playing"}
            eps = playlist(key)
            if key in eps and eps.index(key) > 0:
                return self.play(eps[eps.index(key) - 1], why="prev", start=0)
            m.cmd("osd-msg-bar", "seek", 0, "absolute")
        elif cmd == "stop":
            with self.lock:
                self._mark_current(final=True)
                stopped = self.session.get("key")
                self.session = {"state": "stopped", "last": stopped}
                self._save_session()
            m.cmd("stop")
            if stopped:
                event("play.stopped", key=stopped)
                self._idle_hint()
        elif cmd == "vol":
            s = str(value)
            if s[:1] in "+-":
                m.cmd("osd-msg-bar", "add", "volume", str(float(s)))
            else:
                m.cmd("osd-msg-bar", "set", "volume", str(float(s)))
        elif cmd == "night":               # {value: true / false}, or the other way round
            self.night = not self.night if value in (None, "toggle") else bool(value)
            self._save_session()
            m.cmd("set_property", "af", NIGHT if self.night else "")
            self.say("Night sound: quiet voices louder, loud scenes softer" if self.night else "Night sound off", 3000)
        elif cmd == "subdelay":            # "+0.5" / "-0.5" seconds, or "0" to reset
            v = str(value)
            if v[:1] in "+-":
                m.cmd("add", "sub-delay", str(float(v)))
            else:
                m.cmd("set", "sub-delay", str(float(v)))
            d = float(m.get("sub-delay", 0) or 0)
            word = "" if v[:1] not in "+-" else "earlier" if float(v) < 0 else "later"
            m.cmd("show-text", f"Subtitles {word}   ·   {d:+.1f} s" if word else
                  f"Subtitle timing   ·   {d:+.1f} s", 1500)
        elif cmd == "aud" and value in (None, "next"):
            # Never cycle to "no": with one track, mpv's cycle goes 1 → off and the
            # film plays silent (2026-10-10, remote key 2 pressed twice).
            ids = [t["id"] for t in m.get("track-list", []) or [] if t.get("type") == "audio"]
            if len(ids) < 2:
                m.cmd("show-text", "Only one audio track" if ids else "No audio track", 2000)
                if ids:
                    m.cmd("set", "aid", str(ids[0]))
            else:
                cur = m.get("aid")
                nxt = ids[(ids.index(cur) + 1) % len(ids)] if cur in ids else ids[0]
                m.cmd("osd-msg", "set", "aid", str(nxt))
        elif cmd in ("sub", "aud"):
            prop = "sid" if cmd == "sub" else "aid"
            if value in (None, "next"):
                m.cmd("osd-msg", "cycle", prop)
            else:
                m.cmd("osd-msg", "set", prop, str(value))
        else:
            return {"ok": False, "error": f"unknown cmd {cmd}"}
        if cmd in ("sub", "subdelay"):
            self.remember_subs()
        return {"ok": True}

    # -- subtitles: what a person picked for an item comes back on every play

    def remember_subs(self):
        """Save the subtitle choice (track or off, its language, and timing) into the
        item's mark. sub_at lets the next episode of a show inherit it."""
        key = self.session.get("key")
        if not key or self.loading:
            return
        t = self.mpv.get("current-tracks/sub")
        if not t:
            pick = "off"
        elif t.get("external"):
            pick = {"file": t.get("external-filename"), "lang": t.get("lang")}
        else:
            pick = {"ff": t.get("ff-index"), "lang": t.get("lang"), "title": t.get("title")}
        delay = round(float(self.mpv.get("sub-delay", 0) or 0), 2)
        with self.lock:
            m = self.marks.setdefault(key, {})
            m.update(sub=pick, sub_delay=delay, sub_at=now())
            self.session["sub_delay"] = delay
            self._save_marks()

    def _inherited_subs(self, key):
        """The choice made on the most recent other episode of the same show, if any."""
        show = show_dir(key)
        if not show:
            return None
        best = None
        for k, m in self.marks.items():
            if k != key and m.get("sub") and m.get("sub_at") and show_dir(k) == show:
                if not best or m["sub_at"] > best["sub_at"]:
                    best = m
        return best

    def pick_subs(self, key, tracks):
        """Which subtitle a film starts with, given its own subtitle tracks (as mpv lists them). In order:
        1. this item's own choice (track or off, timing) comes back;
        2. else an episode inherits the show's last choice (language, or off);
        3. else a downloaded one is on, in the first preferred language there is, unless the film has a better one inside;
        4. else, with no track in the preferred language, _attach_subs downloads one.
        Returns (downloaded files, "off" or {"ff": a track of the film} or None, the file, its language, timing, inherited?)."""
        mark = self.marks.get(key) or {}
        pick, delay = mark.get("sub"), mark.get("sub_delay")
        inherited = self._inherited_subs(key) if pick is None else None
        files = sorted(subs_for(key), key=os.path.getmtime)
        langs = box.catalog.cfg.get("subtitle_langs", ["eng"]) if box.catalog else ["eng"]
        want_file, want_lang = None, None
        if isinstance(pick, dict) and not (os.path.exists(here(pick["file"])) if pick.get("file") else
                                           any(t.get("ff-index") == pick.get("ff") for t in tracks)):
            pick, inherited = None, mark               # watched, deleted, and here again without it: the same language
        if isinstance(pick, dict) and pick.get("file"):
            want_file = here(pick["file"])
        elif pick is None and inherited:
            ip = inherited["sub"]
            if ip == "off":
                pick = "off"
            else:
                want_lang = ip.get("lang") or langs[0]
                kind = "file" if ip.get("file") else "ff"
                mine = [f for f in files if same_lang(sub_file_lang(f), want_lang)]
                emb = [t for t in tracks if not t.get("external") and same_lang(t.get("lang"), want_lang)]
                if mine:
                    want_file = mine[-1]
                elif emb:
                    pick = {"ff": emb[0].get("ff-index")}
                if (kind == "file") == bool(want_file):  # a timing shift only fits the same kind of track
                    delay = inherited.get("sub_delay")
        elif pick is None and files:
            best = preferred_first(files, langs)[0]
            inside = any(same_lang(t.get("lang"), langs[0]) for t in tracks if not t.get("external"))
            want_file = best if same_lang(sub_file_lang(best), langs[0]) or not inside else None
        return files, pick, want_file, want_lang, delay, bool(inherited)

    @staticmethod
    def sub_title(path):
        lang = sub_file_lang(path)
        return given_name(path) or f"{LANG_NAMES.get(lang, lang)} (downloaded)"

    def _attach_subs(self, key):
        """On every file load: what pick_subs says; with nothing in the preferred language the best match is downloaded
        and switched on (cfg auto_subs, default on). Then an episode's next one gets its subtitles fetched ahead of time."""
        m = self.mpv
        tracks = [t for t in (m.get("track-list", []) or []) if t.get("type") == "sub"]
        langs = box.catalog.cfg.get("subtitle_langs", ["eng"]) if box.catalog else ["eng"]
        files, pick, want_file, want_lang, delay, inherited = self.pick_subs(key, tracks)
        try:
            for path in files:
                try:
                    m.cmd("sub-add", path, "select" if path == want_file else "auto", self.sub_title(path), sub_file_lang(path))
                except RuntimeError as e:          # a damaged file: the others still come
                    event("subs.unreadable", key=key, file=os.path.basename(path), error=str(e))
            if want_file and want_file not in files and os.path.exists(want_file):
                m.cmd("sub-add", want_file, "select")      # a sidecar next to the file
            if pick == "off":
                m.cmd("set", "sid", "no")
            elif isinstance(pick, dict) and "ff" in pick:
                for t in tracks:
                    if not t.get("external") and t.get("ff-index") == pick["ff"]:
                        m.cmd("set", "sid", str(t["id"]))
            m.cmd("set", "sub-delay", str(delay or 0))
            self.session["sub_delay"] = delay or 0
        except (RuntimeError, ConnectionError):
            return
        has = (pick == "off" or want_file or (isinstance(pick, dict) and "ff" in pick)
               or any(same_lang(t.get("lang"), want_lang or langs[0]) for t in tracks))
        auto = box.catalog and box.catalog.cfg.get("auto_subs", True) and key.startswith("file:")
        if auto and not has:
            self._auto_sub(key, want_lang or langs[0], delay=delay if inherited else None)
        if auto and pick != "off":
            nxt = (self.session.get("queue") or [None])[0] if self.session.get("key") == key else None
            if nxt and not subs_for(nxt):
                cur = self.mpv.get("current-tracks/sub") or {}
                if cur.get("external"):              # this one needed a download: the next one will too
                    self._auto_sub(nxt, cur.get("lang") or want_lang or langs[0], ahead=True)

    def _auto_sub(self, key, lang, delay=None, ahead=False):
        """Download the best subtitle in lang for key, else in the next preferred language
        there is one in; switch it on if key is playing."""
        name = LANG_NAMES.get(lang, lang)
        try:
            for code in [lang] + [c for c in box.catalog.cfg.get("subtitle_langs", []) if not same_lang(c, lang)]:
                r = find_subs(key, box.catalog.cfg, code, save=False, player=self)
                if r["subs"]:
                    name = LANG_NAMES.get(code, code)
                    break
            else:
                raise FileNotFoundError(f"no {name} subtitles online")
            best = r["subs"][0]
            res = install_sub(key, best, self, why="ahead" if ahead else "auto")
            if res.get("live"):
                if delay:
                    self.mpv.cmd("set", "sub-delay", str(delay))
                    self.remember_subs()
                self.say(f"{name} subtitles on" + (f" · {best['match']}" if best.get("match") else ""), 3000)
        except Exception as e:  # noqa: BLE001 — best-effort, logged; the menu can still search
            event("subs.auto_failed", key=key, lang=lang, ahead=ahead, error=str(e))
            if not ahead and self.session.get("key") == key:
                self.say(f"No {name} subtitles found", 2500)

    # -- "back to where I was": the remote's 0 key

    def _remember_jump(self):
        """Note where we are before a jump. A burst of seeks (held arrows, several
        taps) is one jump: the spot before the first one is what 0 returns to."""
        s = self.session
        if not s.get("key") or s.get("state") not in ("playing", "paused"):
            return
        j = getattr(self, "jump", None)
        if j and j["key"] == s["key"] and time.time() - j["at"] < 15:
            j["at"] = time.time()
            return
        self.jump = {"key": s["key"], "name": s.get("name"), "position": s.get("position") or 0, "at": time.time()}

    def back(self):
        """Return to the spot before the last jump; pressing again swaps back."""
        j = getattr(self, "jump", None)
        if not j:
            return "Nothing to go back to"
        here = {"key": self.session.get("key"), "name": self.session.get("name"),
                "position": self.session.get("position") or 0, "at": 0}
        if j["key"] == here["key"]:
            self.mpv.cmd("seek", j["position"], "absolute")
        else:
            self.play(j["key"], why="back to where I was", start=j["position"], wake=False)
        self.jump = here if here["key"] else None
        event("play.back", key=j["key"], position=round(j["position"]))
        return f"Back to {fmt_time(j['position'])}" + ("" if j["key"] == here["key"] else f" · {j['name']}")

    def info_text(self):
        s = self.session
        pos, dur = s.get("position") or 0, s.get("duration") or 0
        lines = [s.get("name") or "", f"{fmt_time(pos)} / {fmt_time(dur)}" + ("  ·  paused" if s.get("paused") else "")]
        if dur:
            ends = datetime.now() + timedelta(seconds=dur - pos)
            lines.append(f"ends at {ends:%H:%M}")
        try:
            dev, pct, muted = sink_volume()
            lines.append(f"sound: {dev} · {'muted' if muted else f'{pct}%'}")
        except Exception:  # noqa: BLE001
            pass
        if show_dir(s.get("key") or ""):
            q = s.get("queue") or []
            lines += ["", f"next: {item_name(q[0])}" if q else "last episode here",
                      "5 → Episodes for another  ·  ▲ ▼ volume"]
        elif playlist(s.get("key") or ""):          # a folder playing as a playlist
            q = s.get("queue") or []
            lines += ["", f"next in this folder: {item_name(q[0])}" if q else "last one in this folder",
                      "5 → This folder for another  ·  ▲ ▼ volume"]
        if box.sleep and box.sleep.text():
            lines.append(f"the TV goes off {box.sleep.text()}")
        lines.append("5 menu  ·  7 Browse  ·  8 Search  ·  9 YouTube")
        return "\n".join(lines)

    def _idle_hint(self, ms=20000):
        """The black screen at the start, or after something ends: say what the remote can do from here."""
        def show():
            time.sleep(1.5)
            if self.session.get("state") in ("playing", "paused") or not box.menu or box.menu.is_open:
                return
            self.say("▲ ▼ menu    ▶ Browse    ◀ Search    1–8 Continue watching    9 YouTube    OK resume", ms)
        threading.Thread(target=show, daemon=True, name="idle-hint").start()

    def _play_page(self, key, why, start, wake, name, paused):
        url = key[4:]
        host = urlparse(url).netloc
        site, one_file = file_host(url)
        if site and not one_file:              # an album: its videos, as a playlist
            self.say(f"Opening the album on {host}…", 20000)
            try:
                items, title = album_files(url)
            except (OSError, ValueError) as e:
                items, err = [], f"couldn't open it: {e}"
            else:
                err = "no videos in it" if not items else None
            if err:
                self.link_error = {"url": url, "error": err, "at": now()}
                event("link.failed", page=url, error=err)
                self.say(f"Album on {host}: {err}", 6000)
                return
            remember_album(url, items, title)
            event("link.album", page=url, videos=len(items), title=title)
            first = "url:" + items[0]["url"]
            r = self.play(first, why=f"{why} (album, {len(items)} videos)", wake=wake, name=items[0]["name"])
            if not r.get("queued"):
                self.say(f"Album · {len(items)} videos\n{items[0]['name']}", 3000)
            return
        def make_room():                       # only for the browser: the rest is a few small requests
            if mem_available_mb() < SNIFF_CAP_MB + SNIFF_ABORT_MB and self.session.get("state") in ("playing", "paused"):
                self.ctl("stop")               # it's being replaced anyway, and the browser needs mpv's memory
                time.sleep(1.5)
        # What's on keeps playing while the next one is looked up (2026-10-23); it's replaced
        # once the new address answers, so the switch is mpv opening it (a second or two).
        on = self.session.get("state") in ("playing", "paused")
        self.say(f"Getting {item_name(key, host)}…" if on else f"Finding the video on {host}…", 3000 if on else 60000)
        self.link_busy = url
        try:
            find_link(url, make_room)
        except Exception as e:  # noqa: BLE001 — say it on the TV and in /status
            self.link_error = {"url": url, "error": str(e), "at": now()}
            event("link.failed", page=url, error=str(e))
            self.say(f"Couldn't find a video on {host}\n{e}", 6000)
            after = following_episodes(key)
            if why == "auto-next" and after:   # one album video gone: on to the next
                time.sleep(4)
                threading.Thread(target=self.play, args=(after[0], "auto-next", None, False), daemon=True).start()
            return
        finally:
            self.link_busy = None
        self.link_error = None
        self.say("", 1)
        self.play(key, why=why, start=start, wake=wake, name=name or item_name(key, host), paused=paused)

    def resume_last(self, why):
        """Couch shortcut: OK/Play with nothing on resumes Continue Watching #1."""
        cont = self.continue_list()
        if cont:
            return self.play(cont[0]["key"], why=why)
        return {"ok": False, "error": "nothing to continue"}

    def forget(self, key):
        with self.lock:
            self.marks.pop(key, None)
            self._save_marks()

    # -- remember

    def _mark_current(self, flush=False, final=False):
        """Copy session position into marks; write if asked, final, or due.

        final = the item is being left (stop/replace): only then may it become finished.
        """
        s = self.session
        key = s.get("key")
        if not key or s.get("state") not in ("playing", "paused"):
            return
        self._place(key, s.get("position") or 0, s.get("duration") or 0, now(), flush, final)

    # A film from here that plays on another machine (pi/lan.py): its place is kept as for one on the TV

    def place_afar(self, key, pos, dur, at=None, final=False):
        with self.lock:
            if at and (self.marks.get(key) or {}).get("updatedAt", "") > at:
                return {"ok": True, "older": True}           # watched further since, on the TV or elsewhere
            self.afar = None if final or at else (key, time.monotonic())
            self._place(key, pos, dur, at or now(), final=final or bool(at))
        live.changed()
        return {"ok": True}

    def playing_afar(self):
        """The key of a film that another machine plays from here now."""
        if self.afar and time.monotonic() - self.afar[1] < 60:
            return self.afar[0]
        return next((k for k in list(self.sending) if k != self.session.get("key")), None)      # not the TV's own mpv

    def _place(self, key, pos, dur, at, flush=False, final=False):
        m = self.marks.setdefault(key, {})
        m.update(position=round(pos, 1), duration=round(dur, 1) if dur else None, updatedAt=at)
        if final and dur and pos >= dur * FINISHED_FRACTION:
            m["finished"] = True
        elif dur and pos < dur * FINISHED_FRACTION:
            m.pop("finished", None)    # re-watching an old favourite
        self.dirty = True
        if flush or final or time.time() - self.last_flush >= FLUSH_EVERY:
            self._save_marks()

    def _save_marks(self):
        write_json("marks.json", self.marks)
        self.last_flush = time.time()
        self.dirty = False

    def _save_session(self):
        write_json("session.json", {**self.session, "volume": self.volume, "night": self.night, "boot": self.boot})
        live.changed()

    def on_connected(self):
        """Own thread (not the reader): subscribe, then recover if mpv is fresh."""
        with self.lock:                # before observing: a fresh mpv reports pause=false at once
            was = dict(self.session)
        try:
            self.mpv.cmd("set_property", "volume", self.volume)
            self.mpv.cmd("set_property", "af", NIGHT if self.night else "")
            for i, prop in enumerate(("time-pos", "pause", "duration", "volume", "media-title"), 1):
                self.mpv.cmd("observe_property", i, prop)
        except (RuntimeError, ConnectionError):
            pass
        # F3: a fresh (idle) mpv while the session says we were watching -> pick up at the mark
        if was.get("state") in ("playing", "paused") and self.mpv.get("idle-active"):
            key, paused = was["key"], was.get("state") == "paused"
            with self.lock:
                self.session = {"state": "stopped"}
            self._recover(key, paused)

    def on_mpv(self, ev):
        """Runs on the mpv reader thread: update state only, never call mpv here."""
        name = ev.get("event")
        if name == "tvd-connected":
            threading.Thread(target=self.on_connected, daemon=True).start()
            return
        with self.lock:
            s = self.session
            if name == "property-change":
                prop, val = ev.get("name"), ev.get("data")
                if prop == "volume" and val is not None and round(val) != round(self.volume):
                    self.volume = round(val)
                    self._save_session()
                if not s.get("key") or self.loading:
                    return
                if prop == "time-pos" and val is not None:
                    s["position"] = val
                    self._mark_current()
                elif prop == "duration" and val:
                    s["duration"] = val
                elif prop == "media-title" and val and s["key"].startswith("url:") and not val.startswith("http"):
                    s["name"] = val            # a link learns its real title once yt-dlp resolves it
                    self.marks.setdefault(s["key"], {})["name"] = val
                    self._save_session()
                elif prop == "pause" and val is not None:
                    s["paused"] = val
                    s["state"] = "paused" if val else "playing"
                    self._mark_current(flush=True)
                    self._save_session()
            elif name == "file-loaded":
                self.loading = None
                if s.get("key"):
                    threading.Thread(target=self._attach_subs, args=(s["key"],), daemon=True).start()
            elif name == "playback-restart":       # a seek settled; time-pos already updated
                if s.get("key") and not self.loading:
                    self._mark_current(flush=True)
                    live.changed()
            elif name == "end-file":
                if self.loading:                   # end of the *previous* file during a replace
                    if ev.get("reason") == "error":
                        event("play.error", key=self.loading, error=ev.get("file_error"))
                        if self.loading.startswith("url:"):
                            LINKS.pop(self.loading[4:], None)   # an expired stream address: look again next time
                        self.loading = None
                        self.session = {"state": "stopped", "last": s.get("key")}
                        self._save_session()
                    return
                key = s.get("key") or ""
                if key.startswith("url:") and LINKS.get(key[4:], {}).get("how") == "file" and (
                        ev.get("reason") == "error" or (ev.get("reason") == "eof" and (s.get("duration") or 0)
                                                        and (s.get("position") or 0) < s["duration"] - 120)):
                    # a file host's address gave out mid-film (its token expired: a long pause, a
                    # seek after 30 min): a fresh one, from where we were; once a minute at most
                    LINKS.pop(key[4:], None)
                    self._mark_current(final=True)
                    if time.time() - getattr(self, "relinked_at", 0) > 60:
                        self.relinked_at = time.time()
                        event("link.renew", key=key, position=round(s.get("position") or 0))
                        threading.Thread(target=self.play, args=(key, "the link expired: a fresh one", None, False), daemon=True).start()
                        return
                if ev.get("reason") == "eof" and s.get("key"):
                    key = s["key"]
                    pos, dur = s.get("position") or 0, s.get("duration") or 0
                    if dur and pos < dur - 120:        # the stream gave out, the film didn't
                        self._mark_current(final=True)
                        self.session = {"state": "stopped", "last": key}
                        self._save_session()
                        event("play.cut_short", key=key, position=round(pos), duration=round(dur))
                        if box.fetcher and box.fetcher.by_key(key):
                            threading.Thread(target=self._retry, args=(key,), daemon=True).start()
                        return
                    self.marks.setdefault(key, {}).update(
                        position=s.get("duration") or s.get("position") or 0,
                        duration=s.get("duration"), finished=True, updatedAt=now())
                    self._save_marks()
                    event("play.finished", key=key)
                    queue = s.get("queue") or []
                    self.session = {"state": "stopped", "last": key}
                    self._save_session()
                    if box.sleep and box.sleep.at_end():
                        pass
                    elif queue:
                        threading.Thread(target=self.play, args=(queue[0], "auto-next", None, False), daemon=True).start()
                    else:
                        self._idle_hint()

    def _retry(self, key):
        time.sleep(5)
        if self.session.get("state") == "stopped" and self.session.get("last") == key:
            self._recover(key)

    def _recover(self, key, paused=False):
        try:
            locate(key)
        except (ValueError, FileNotFoundError):
            box.downloads_ready.wait(20)           # a film still coming: downloads start after the menu
        try:
            self.play(key, why="recover after mpv restart", wake=False, paused=paused)
        except Exception as e:  # noqa: BLE001 — recovery is best-effort and logged
            event("play.recover_failed", key=key, error=str(e))

    def _ticker(self):
        while True:
            time.sleep(FLUSH_EVERY)
            with self.lock:
                if self.dirty:
                    self._save_marks()
                if self.session.get("state") in ("playing", "paused"):
                    self._save_session()

    # -- views

    def continue_list(self):
        items = []
        for key, m in self.marks.items():
            if m.get("finished") or (m.get("position") or 0) < 30:
                continue
            if key.startswith("url:") and file_host(key[4:])[0]:
                continue               # bunkr / filester: passing files, not history (2026-10-23); their album page keeps the place
            try:
                locate(key)
            except (ValueError, FileNotFoundError):
                continue
            items.append({"key": key, "name": m.get("name") or item_name(key), "position": m.get("position"),
                          "duration": m.get("duration"), "updatedAt": m.get("updatedAt")})
        have = {i["key"] for i in items}
        try:
            shows, _ = library_groups(self.marks)
        except OSError:
            shows = []
        for sh in shows:               # finished an episode: the show stays, with its next one
            n = sh["next"]
            if n and n["kind"] == "next" and n["key"] not in have:
                items.append({"key": n["key"], "name": item_name(n["key"]), "position": 0, "duration": None,
                              "updatedAt": sh["updatedAt"], "next": True})
        items = [i for i in items if (i["updatedAt"] or "") > self.hidden.get(i["key"], "")]
        items.sort(key=lambda i: i["updatedAt"] or "", reverse=True)
        return items[:12]

    def hide_continue(self, key):
        """Off the Continue Watching list (remote ■, 2026-10-23). The place in it is kept,
        and it's back once it's watched again (a newer updatedAt) or the show moves on."""
        c = next((c for c in self.continue_list() if c["key"] == key), None)
        if not c:
            return
        with self.lock:
            self.hidden[key] = c["updatedAt"] or now()
            write_json("continue-hidden.json", self.hidden)
        event("continue.hidden", key=key)

    def set_watched(self, key, watched):
        with self.lock:
            m = self.marks.setdefault(key, {})
            if watched:
                m.update(finished=True, position=m.get("duration") or m.get("position") or 0, updatedAt=now())
            else:
                m.update(finished=False, position=0, updatedAt=now())
            self._save_marks()
        event("mark.watched" if watched else "mark.unwatched", key=key)
        return {"ok": True, "key": key, "finished": bool(watched)}

    def status(self):
        s = dict(self.session)
        if (s.get("key") or "").startswith("url:") and album_url_of(s["key"][4:]):
            s["album"] = album_url_of(s["key"][4:])     # the phone's player links to its list
        if s.get("queue"):
            s["next_name"] = item_name(s["queue"][0])
        if getattr(self, "link_busy", None):
            s["link_busy"] = self.link_busy
        if getattr(self, "link_error", None):
            s["link_error"] = self.link_error
        for k in ("position", "duration"):
            if s.get(k) is not None:
                s[k] = round(s[k], 1)
        du = shutil.disk_usage(ROOT)
        return {
            "session": s,
            "fetches": box.fetcher.status() if box.fetcher else [],
            "continue": self.continue_list(),
            "disk": {"free": du.free, "total": du.total, "coming": box.fetcher.coming() if box.fetcher else 0},
            "auto_off": box.auto_off.view() if box.auto_off else {"armed": False},
            "sleep": box.sleep.view() if box.sleep else {"armed": False},
            "moves": box.mover.view() if box.mover else [],
            "health": health(self.mpv.connected.is_set() or bool(box.apps and box.apps.active), self.cec),
            "night": self.night,
            "typing": box.menu and box.menu.typing() or box.apps and box.apps.typing(),
            "pc": box.pc,
            "alone": bool(box.hotspot and box.hotspot.stage and box.hotspot.alone),     # no Wi-Fi here: on ours
            "app": box.apps.active if box.apps else None,
            "app_running": box.apps.running if box.apps else None,
        }
