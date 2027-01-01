"""Films from the Pi in mpv on this computer (pc.py, when the stick isn't here but the Pi answers).

The window shows the Pi's own page, through this computer (127.0.0.1): all it asks goes on to the Pi, but for /here,
which plays a film in mpv here. mpv reads it from the Pi's /stream; what comes next, the place and the subtitles are
the Pi's business (its /afar/<key>), so the TV goes on where this left off, and back."""
import http.client, json, os, queue, threading, time, urllib.error, urllib.request
from urllib.parse import quote, urlsplit

from tvd.base import HERE, now
from tvd.player import Mpv
from tvd.server import problem, Reply, route

SAVE = 10                                        # seconds between saves of the place
far = None                                       # the one Far of this process


class Far:
    def __init__(self, pi, pc):
        """pc: the pc.py that runs us, for the places kept on this computer and for a word to the desktop."""
        self.pi, self.pc = pi.rstrip("/"), pc
        self.film, self.missed, self.wanted = None, True, None        # what's on; places not told yet; what was asked for last
        self.events = queue.Queue()
        self.mpv = Mpv(self.events.put)
        self.mpv.start()
        threading.Thread(target=self._work, daemon=True, name="far").start()

    def _ask(self, key, body, timeout=10):
        rq = urllib.request.Request(f"{self.pi}/afar/{quote(key, safe='')}", json.dumps(body).encode(), {"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(rq, timeout=timeout) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            raise ValueError(json.load(e).get("error")) from None

    # -- from the page

    def play(self, key, start=None):
        self.mpv.connected.wait(10)              # just opened: mpv may still be starting
        it = self._ask(key, {})
        self.wanted = key
        if it["ready"]:
            self._load(key, it, start)
            return {"ok": True, "name": it["name"]}
        threading.Thread(target=self._when_ready, args=(key, start), daemon=True).start()
        return {"ok": True, "name": it["name"], "queued": "It plays here as soon as enough is downloaded"}

    def link(self, url, name=None):
        """A link (YouTube, …): mpv and yt-dlp here, without the Pi."""
        self.mpv.connected.wait(10)
        self.wanted = url
        self._save(final=True)
        self.film = None
        self.mpv.cmd("set_property", "force-media-title", name or "")
        self.mpv.cmd("loadfile", url, "replace", -1, "start=0,pause=no,aid=auto,sid=auto,sub-delay=0")
        return {"ok": True, "name": name or url}

    def stop(self):
        self.wanted = None
        self._save(final=True)
        self.film = None
        if self.mpv.connected.is_set():
            self.mpv.cmd("stop")

    # -- by itself

    def _when_ready(self, key, start):
        while self.wanted == key:
            time.sleep(2)
            try:
                it = self._ask(key, {})
            except (OSError, ValueError):
                continue
            if it["ready"] and self.wanted == key:
                return self._load(key, it, start)

    def _load(self, key, it, start):
        self._save(final=True)
        start = it["start"] if start is None else start
        self.film = {"key": key, "name": it["name"], "next": it["next"], "position": start, "duration": None, "paused": False, "saved": time.time()}
        self.mpv.cmd("set_property", "force-media-title", it["name"])
        self.mpv.cmd("loadfile", f"{self.pi}/stream/{quote(key, safe='')}?wait=1", "replace", -1,
                     f"start={start:.1f},pause=no,aid=auto,sid=auto,sub-delay=0")

    def _work(self):
        while True:
            try:
                ev = self.events.get(timeout=1)
            except queue.Empty:
                ev = {}
            try:
                self._on(ev)
                if self.film:
                    self.film.update(position=self.mpv.get("time-pos") or self.film["position"], duration=self.mpv.get("duration") or self.film["duration"],
                                     paused=bool(self.mpv.get("pause")))
                    if time.time() - self.film["saved"] > SAVE:
                        self._save()
                elif self.missed and self.pc.places():
                    self._tell_kept()
            except Exception as e:  # noqa: BLE001 — one bad answer must not end the watching
                print(f"lan: {type(e).__name__}: {e}", flush=True)
                time.sleep(1)

    def _on(self, ev):
        name, film = ev.get("event"), self.film
        if name == "client-message" and ev.get("args") == ["tv-stop"]:
            self.stop()
        elif name == "file-loaded" and film:
            self._subs(film["key"])
        elif name == "end-file" and ev.get("reason") == "error" and film:
            self._save(final=True)
            self.film = None
            self.pc.say(f"{film['name']} can't be played: the Pi doesn't answer, or the file is damaged.")
        elif name == "end-file" and ev.get("reason") == "eof" and film:
            whole = film["duration"] and film["position"] > film["duration"] - 120
            if whole:
                film["position"] = film["duration"]
            self._save(final=True)
            self.film = None
            if not whole:
                self.pc.say("The Pi doesn't answer any more. The place in the film is kept.")
            elif film["next"]:
                self.play(film["next"])

    def _subs(self, key):
        m, tracks = self.mpv, [t for t in self.mpv.get("track-list", []) if t.get("type") == "sub"]
        want = self._ask(key, {"tracks": [{k: t.get(k) for k in ("id", "lang", "external", "ff-index")} for t in tracks]})
        for f in want["files"]:
            try:
                m.cmd("sub-add", self.pi + f["url"], "select" if f["on"] else "auto", f["title"], f["lang"], timeout=10)
            except RuntimeError:                 # a damaged one: the others still come
                pass
        if want["off"]:
            m.cmd("set", "sid", "no")
        for t in tracks:
            if want["ff"] is not None and t.get("ff-index") == want["ff"]:
                m.cmd("set", "sid", str(t["id"]))
        m.cmd("set", "sub-delay", str(want["delay"]))

    def _save(self, final=False):
        film = self.film
        if not film or not film["duration"]:
            return
        film["saved"] = time.time()
        try:
            self._ask(film["key"], {"position": film["position"], "duration": film["duration"], "final": final}, timeout=4)
            if self.missed:
                self._tell_kept()
        except (OSError, ValueError):            # the Pi is off: kept here until it's back
            self.pc.keep_place(film, now())
            self.missed = True

    def _tell_kept(self):
        for key, m in self.pc.places().items():
            try:
                self._ask(key, {"position": m["position"], "duration": m.get("duration"), "at": m["updatedAt"]}, timeout=4)
            except ValueError:                   # it isn't there any more
                pass
        if os.path.exists(self.pc.PLACES):
            os.unlink(self.pc.PLACES)
        self.missed = False


@route("POST", "/here")
def here(rq):
    if not _ours(rq):
        return problem(403, "only for the window on this computer")
    b = rq.body
    return far.link(b["url"], b.get("name")) if b.get("url") else far.play(b["key"], b.get("start"))


def _ours(rq):
    """The window's own address: another website's name may lead here too."""
    return rq.headers.get("Host", "").split(":")[0] == "127.0.0.1"


def forward(rq, path=""):
    """Everything else is the Pi's."""
    if not _ours(rq):
        return problem(403, "only for the window on this computer")
    to = urlsplit(far.pi)
    c = http.client.HTTPConnection(to.hostname, to.port or 80, timeout=40)      # /live says something every 15 s
    try:
        c.request(rq.command, rq.path, json.dumps(rq.body) if rq.command not in ("GET", "HEAD") else None,
                  {k: rq.headers[k] for k in ("Accept-Encoding", "If-None-Match", "Range", "Content-Type") if rq.headers.get(k)})
        r = c.getresponse()
    except OSError:
        if rq.command == "GET" and not path:     # the page itself: it says "offline", and looks again
            with open(f"{HERE}/index.html", "rb") as f:
                return Reply(f.read(), "text/html; charset=utf-8")
        return problem(503, "the Pi doesn't answer")
    try:
        rq.close_connection = True
        rq.start(r.status, {k: v for k, v in r.getheaders() if k in ("Content-Type", "Content-Length", "Content-Encoding", "Content-Range",
                                                                     "Accept-Ranges", "Cache-Control", "ETag", "Location", "Vary")}
                 | {"Connection": "close"})
        while rq.command != "HEAD" and (chunk := r.read1(65536)):
            rq.wfile.write(chunk)
    finally:
        c.close()


for method in ("GET", "POST", "DELETE"):
    route(method, "/")(forward)
    route(method, "/{path:rest}")(forward)
