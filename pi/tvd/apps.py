"""YouTube and Web on the same screen: cage on console 2, mpv steps aside."""
import fcntl, hashlib, json, os, re, socket, struct, subprocess, threading, time
import urllib.request
from urllib.parse import urlparse

from .base import box, event, live, sudo
from .system import chvt, mem_available_mb, mem_stall, swap_free_mb, vt_active
from .keys import APP_KEYS, EV_KEY, EV_SYN, EVENT, UI_DEV_CREATE, UI_DEV_DESTROY, UI_SET_EVBIT, UI_SET_KEYBIT


APP_UNIT, APP_CDP_PORT = "tv-app", 9222
APP_ABORT_MB = 100                     # the board's free memory: below this the app is closed
# A background app: closed below this, or after this long. It may use (compressed) swap, and the
# kernel moves the frozen app's cold pages there when RAM is needed (150 MB closed YouTube every
# time a film reloaded beside it, 2026-10-26). Not pushed out on purpose (memory.reclaim): still
# running when it was thawed, it swapped YouTube out as fast as it woke up and the screen hung.
APP_BG_MIN_MB, APP_BG_IDLE = 100, 30 * 60
APP_SWAP_MB = 700                      # of ~970 MB zram (zram-tv.conf; mpv is stopped meanwhile)
APP_SWAP_MIN_MB = 40                   # swap all but full *and* RAM short: killed (both at 0 when the Pi
APP_SWAP_RAM_MB = 200                  # hung; swap alone ran low with 297 MB free, 2026-10-27: no danger)
# The board stalling for memory (/proc/pressure/memory "full", % of the last 10 s that nothing
# could run): above this the app is killed. 2026-10-26: YouTube loading the next video took the
# whole Pi with it — no remote, no ssh — and only the power button got it back.
APP_PSI_FULL = 25
TV_VT, APP_VT = 1, 2
APP_MARK = "/run/tv/app"               # which app is open: a restarted tvd takes it back over


class VKeyboard:
    """A keyboard made of /dev/uinput (group input, 91-tv-uinput.rules)."""

    def __init__(self, codes, name="Pi TV remote"):
        self.fd = os.open("/dev/uinput", os.O_WRONLY | os.O_NONBLOCK)
        fcntl.ioctl(self.fd, UI_SET_EVBIT, EV_KEY)
        for c in codes:
            fcntl.ioctl(self.fd, UI_SET_KEYBIT, c)
        # struct uinput_user_dev: name, input_id (usb bus), ff_effects_max, 4 x 64 absolute axes
        os.write(self.fd, struct.pack("80sHHHHI", name.encode(), 0x03, 0x7476, 0x0001, 1, 0) + bytes(4 * 64 * 4))
        fcntl.ioctl(self.fd, UI_DEV_CREATE)

    def tap(self, code):
        for v in (1, 0):
            os.write(self.fd, EVENT.pack(0, 0, EV_KEY, code, v) + EVENT.pack(0, 0, EV_SYN, 0, 0))
            time.sleep(0.02)

    def close(self):
        try:
            fcntl.ioctl(self.fd, UI_DEV_DESTROY)
        finally:
            os.close(self.fd)


def cdp_eval(expr, port=APP_CDP_PORT, timeout=1.5):
    """One Runtime.evaluate in the app's page over its DevTools port (loopback only), or
    None. A minimal WebSocket client: one masked text frame out, frames in until ours."""
    s = None
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=timeout) as r:
            page = next(t for t in json.load(r) if t.get("type") == "page")
        u = urlparse(page["webSocketDebuggerUrl"])
        s = socket.create_connection((u.hostname, u.port), timeout=timeout)
        key = hashlib.sha1(os.urandom(16)).hexdigest()[:22] + "=="
        s.sendall(f"GET {u.path} HTTP/1.1\r\nHost: {u.netloc}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                  f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n\r\n".encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = s.recv(4096)
            if not chunk:
                return None
            buf += chunk
        head, buf = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n", 1)[0]:
            return None
        msg = json.dumps({"id": 1, "method": "Runtime.evaluate",
                          "params": {"expression": expr, "returnByValue": True, "userGesture": True}}).encode()
        mask = os.urandom(4)
        size = bytes([0x80 | len(msg)]) if len(msg) < 126 else bytes([0x80 | 126]) + struct.pack(">H", len(msg))
        s.sendall(b"\x81" + size + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(msg)))

        def need(n):
            nonlocal buf
            while len(buf) < n:
                chunk = s.recv(65536)
                if not chunk:
                    raise OSError("closed")
                buf += chunk
        while True:
            need(2)
            n, off = buf[1] & 0x7F, 2
            if n == 126:
                need(4)
                n, off = struct.unpack(">H", buf[2:4])[0], 4
            elif n == 127:
                need(10)
                n, off = struct.unpack(">Q", buf[2:10])[0], 10
            need(off + n)
            payload, buf = buf[off:off + n], buf[off + n:]
            m = json.loads(payload)
            if m.get("id") == 1:
                return ((m.get("result") or {}).get("result") or {}).get("value")
    except (OSError, ValueError, StopIteration, KeyError):
        return None
    finally:
        if s:
            s.close()


# Web's bookmarks and recent sites from the phone (2026-11-21, asked: on the TV only ★/☆ could
# change them, and recent sites couldn't be removed at all). The same files WebApp's home page
# reads (webapp/main.js; it re-reads them on every /data, and the page polls), in its profile.
WEB_APP = "web"


def web_dir():
    cmd = ((box.apps.cfg if box.apps else {}).get(WEB_APP) or {}).get("cmd") or []
    name = next((x.split("=", 1)[1] for x in cmd if x.startswith("--name=")), "web")
    return os.path.expanduser(f"~/.config/webapp-{name}")


def web_lists():
    def rd(n, dflt):
        try:
            with open(os.path.join(web_dir(), n)) as f:
                v = json.load(f)
            return v if isinstance(v, list) else dflt
        except (OSError, ValueError):
            return dflt
    return {"bookmarks": rd("bookmarks.json", [{"url": "https://www.google.com/", "title": "Google"}]),
            "recent": rd("recent.json", [])}


def web_url(url):
    url = (url or "").strip()
    if url and not re.match(r"^[a-z][a-z0-9+.-]*://", url, re.I):
        url = "https://" + url
    u = urlparse(url)
    if u.scheme not in ("http", "https") or not u.hostname or "." not in u.hostname:
        raise ValueError("That isn't a web address")
    return url


def web_edit(b):
    """{op: add|remove|move|forget|clear, url, title, dir}: add also renames one that's there."""
    d, op = web_lists(), b.get("op")
    bm, rec = d["bookmarks"], d["recent"]
    url = b.get("url") or ""
    if op == "add":
        url = web_url(url)
        title = (b.get("title") or "").strip() or urlparse(url).hostname.removeprefix("www.")
        old = next((x for x in bm if x.get("url") == url), None)
        if old:
            old["title"] = title
        else:
            bm.append({"url": url, "title": title})
    elif op == "remove":
        bm = [x for x in bm if x.get("url") != url]
    elif op == "move":
        i = next((i for i, x in enumerate(bm) if x.get("url") == url), None)
        j = None if i is None else i + (1 if b.get("dir") == 1 else -1)
        if i is not None and 0 <= j < len(bm):
            bm[i], bm[j] = bm[j], bm[i]
    elif op == "forget":
        rec = [x for x in rec if x.get("url") != url]
    elif op == "clear":
        rec = []
    else:
        raise ValueError(f"unknown op {op!r}")
    os.makedirs(web_dir(), exist_ok=True)
    for n, v in (("bookmarks.json", bm), ("recent.json", rec)):
        tmp = os.path.join(web_dir(), f".{n}.tmp")
        with open(tmp, "w") as f:
            json.dump(v, f, indent=1)
        os.replace(tmp, os.path.join(web_dir(), n))
    event("web.edited", op=op, why="phone")      # no address: what's visited stays off the log
    return {"ok": True, "bookmarks": bm, "recent": rec}


def web_now():
    """The page Web shows on the TV, if it's on screen (a frozen app answers nothing)."""
    if not box.apps or box.apps.active != WEB_APP:
        return None
    r = cdp_eval("JSON.stringify({url: location.href, title: document.title})")
    try:
        r = json.loads(r)
    except (TypeError, ValueError):
        return None
    return r if r.get("url", "").startswith("http") else None


def web_open(url, why="phone"):
    """Web on the TV at this address: opened (or brought back) first, then sent there."""
    url = web_url(url)
    if WEB_APP not in (box.apps.available() if box.apps else {}):
        raise FileNotFoundError("Web isn't set up on this Pi")

    def go():
        try:
            box.apps.open(WEB_APP, why)
            for _ in range(60):                       # a fresh start: wait for its first page
                if box.apps.active != WEB_APP:
                    return
                if (cdp_eval("location.href") or "about:blank") != "about:blank":
                    cdp_eval(f"location.href = {json.dumps(url)}; 1")
                    return event("web.opened", why=why)
                time.sleep(0.5)
            event("web.open_failed", why=why, error="no page")
        except Exception as e:  # noqa: BLE001 — the phone already has its answer
            event("web.open_failed", why=why, error=str(e)[:200])
    threading.Thread(target=go, daemon=True, name="web-open").start()
    return {"ok": True}


class Apps:
    def __init__(self, cfg, player, cec, menu):
        self.cfg, self.player, self.cec, self.menu = cfg.get("apps") or {}, player, cec, menu
        self.running = None              # the app whose unit is up (on screen or behind Pi TV)
        self.active = None               # the app on screen: the remote's keys are its own
        self.film, self.left_at, self.why, self.last = None, 0.0, None, None
        self.busy, self.gen = 0.0, 0     # a switch under way since; kill() ends what was under way
        self.asks, self.looks = None, 0  # what its page wants typed; counts the looks
        self.mpv_off = False             # we stopped mpv for the app: started again on the way back
        self.lock = threading.RLock()
        # One keyboard from tvd's start on, never replugged: cage misses a keyboard plugged in
        # while its console is away, so one made per visit typed into nothing (2026-10-26)
        try:
            self.kb = VKeyboard(set(APP_KEYS.values()))
        except OSError as e:
            self.kb = None
            event("app.keyboard_failed", error=str(e))
        if self._state() not in ("inactive", "failed", ""):     # tvd restarted (a deploy): adopt it
            try:
                app_id = open(APP_MARK).read().strip()
            except OSError:
                app_id = None
            if app_id in self.available():
                self.running, self.left_at = app_id, time.time()
                if vt_active() == APP_VT:              # on screen: cage picks up the new keyboard
                    self._front(app_id)
                    event("app.adopted", app=app_id)
                    threading.Thread(target=self._watch, args=(app_id,), daemon=True, name="app").start()
                else:                                  # behind Pi TV it wouldn't: end it, reopening is quick
                    self.running = None
                    sudo("systemctl", "stop", APP_UNIT)
                    event("app.closed", app=app_id, why="tvd restarted with the app behind Pi TV")
            else:
                sudo("systemctl", "stop", APP_UNIT)
                chvt(TV_VT)

    def available(self):
        return {k: a for k, a in self.cfg.items() if a.get("cmd") and os.path.exists(a["cmd"][0])}

    def _state(self):
        return subprocess.run(["systemctl", "show", "-p", "ActiveState", "--value", APP_UNIT],
                              capture_output=True, text=True).stdout.strip()

    def open(self, app_id, why="remote menu"):
        self.busy, gen = time.time(), self.gen
        try:
            return self._open(app_id, why, gen)
        finally:
            if gen == self.gen:
                self.busy = 0.0

    def _open(self, app_id, why, gen):
        a = self.available().get(app_id)
        if not a:
            raise FileNotFoundError(f"no app {app_id}")
        if self.running and self.running != app_id:
            self.close(f"opening {app_id}", wait=True)           # one app at a time (memory)
        with self.lock:
            if self.active == app_id:
                return {"ok": True, "already": app_id}
            if self.menu:
                self.menu.close()
            self._unload_film()
            self.last = app_id
            if self.running == app_id:                          # behind Pi TV: just switch to it
                self.player.say(f"Opening {a['name']}…", 2000)        # every switch says where it goes (asked)
                time.sleep(0.7)
                t0 = time.time()
                self._front(app_id, gen)
                event("app.front", app=app_id, why=why, ms=round((time.time() - t0) * 1000))
                return {"ok": True, "app": app_id}
            self.player.say(f"Opening {a['name']}…   9 comes back", 2500)
            time.sleep(1)
            self.running = app_id
            try:
                self._front(app_id, gen)                        # seatd gives cage the console that's showing
                home = os.path.expanduser("~")
                r = sudo("systemd-run", f"--unit={APP_UNIT}", "--collect", "--quiet",
                         f"--uid={os.getuid()}", f"--gid={os.getgid()}",
                         "-p", "SupplementaryGroups=video render input audio seat",
                         "-p", f"MemoryMax={int(a.get('memory_mb', 700))}M", "-p", f"MemorySwapMax={APP_SWAP_MB}M",
                         "-p", "LimitCORE=0",           # a crash dump took 33 s and 178 MB (2026-10-29)
                         # above this it's slowed and swapped out itself, before it can push tvd out
                         "-p", f"MemoryHigh={int(a.get('memory_mb', 700)) - 150}M",
                         "-E", f"XDG_RUNTIME_DIR=/run/user/{os.getuid()}", "-E", "LIBSEAT_BACKEND=seatd",
                         "-E", f"HOME={home}", "--", "cage", "--", *a["cmd"],
                         f"--remote-debugging-port={APP_CDP_PORT}")
                if r.returncode:
                    raise RuntimeError(f"couldn't start {a['name']}: {(r.stderr or '').strip()[-200:]}")
                if gen != self.gen:                     # 5 pressed while it was starting
                    sudo("systemctl", "kill", "-s", "KILL", APP_UNIT)
            except Exception:
                self.running = None
                self._to_tv()
                raise
            with open(APP_MARK, "w") as f:
                f.write(app_id)
        event("app.opened", app=app_id, why=why)
        threading.Thread(target=self._watch, args=(app_id,), daemon=True, name="app").start()
        return {"ok": True, "app": app_id}

    def switch(self, why="remote 9"):
        """9: to the app (the open one, else the last used, else the first) and back."""
        if self.active:
            return self.leave(why)
        app_id = self.running or self.last or next(iter(self.available()), None)
        if not app_id:
            return self.player.say("No apps here yet", 2000)
        threading.Thread(target=self.open, args=(app_id, why), daemon=True).start()

    def _unload_film(self):
        """A film playing or paused goes out of memory, its place kept, until Pi TV is back."""
        p = self.player
        s = p.session
        if s.get("state") in ("playing", "paused") and s.get("key"):
            self.film = (s["key"], s.get("position") or 0)
            try:
                p.ctl("stop")
            except Exception:  # noqa: BLE001 — mpv busy or gone: the mark has the place anyway
                pass

    def _front(self, app_id, gen=None):
        sudo("systemctl", "thaw", APP_UNIT)     # a no-op unless it was left behind Pi TV
        if gen is not None and gen != self.gen:
            raise RuntimeError("killed while opening")   # 5 pressed meanwhile: stay on Pi TV
        self.cec.grab(True)                     # the app must not read the remote itself
        self._mpv_stop()                        # gone *before* the switch: a quitting mpv touching the
        chvt(APP_VT)                            # screen as the app took it (2026-10-29: YouTube
        self.active = app_id                    # crashed, SIGTRAP, as both happened at once)

    def _mpv_stop(self):
        """mpv out of memory while an app has the screen (2026-10-29: idle, it still held ~225 MB
        of RAM and ~275 MB of swap from earlier films, and the apps were killed for want of swap).
        Its film was unloaded at its place already; it's started fresh on the way back."""
        if self.player.session.get("state") in ("playing", "paused"):
            return
        if sudo("systemctl", "stop", "mpv").returncode == 0:
            self.mpv_off = True
            event("app.mpv_stopped")

    def _mpv_start(self):
        """mpv back on console 1 (it must be the one showing: mpv takes the screen as it starts),
        and connected before anything is played on it (~1 s)."""
        self.mpv_off = False                    # asked of systemd, not the flag: a tvd restarted
        if subprocess.run(["systemctl", "is-active", "-q", "mpv"]).returncode == 0:   # meanwhile forgot it
            return
        sudo("systemctl", "start", "mpv")
        if not self.player.mpv.connected.wait(10):
            event("app.mpv_slow", seconds=10)

    def _to_tv(self):
        """The screen back to Pi TV: console 1, the remote back to tvd, a film where it was."""
        self.active = None
        self.cec.grab(False)
        chvt(TV_VT)
        self._mpv_start()
        film, self.film = self.film, None
        if film:
            threading.Thread(target=self._refilm, args=film, daemon=True).start()
        elif self.menu:
            threading.Timer(0.5, self.menu.open).start()

    def _refilm(self, key, pos):
        try:
            self.player.play(key, why="back from an app", start=pos, wake=False, paused=True)
        except Exception as e:  # noqa: BLE001 — it's on Continue watching either way
            event("app.refilm_failed", key=key, error=str(e))

    def leave(self, why="remote", film=True):
        """Back to Pi TV; the app stays behind it, its video paused."""
        self.busy, gen = time.time(), self.gen
        try:
            return self._leave(why, film)
        finally:
            if gen == self.gen:
                self.busy = 0.0

    def _leave(self, why, film):
        with self.lock:
            app_id = self.active
            if not app_id:
                return {"ok": True, "noop": True}
            if not film:
                self.film = None
            t0 = self.left_at = time.time()
            answer = []
            pause = threading.Thread(target=lambda: answer.append(cdp_eval(
                "document.querySelectorAll('video').forEach(v => v.pause()), 1", timeout=1)), daemon=True)
            pause.start()                       # alongside the switch; done before the freeze
            self.toast("Opening MPV…", 2000)
            time.sleep(0.7)
            self._to_tv()
            pause.join(2)
            if answer != [1]:                   # its page didn't answer: hung, not worth keeping
                threading.Thread(target=self.kill, args=("it wasn't responding",),
                                 daemon=True).start()
                event("app.left", app=app_id, why=why, hung=True)
                return {"ok": True}
            # Frozen behind Pi TV: no sound, no CPU, no network, whatever its page does (2026-10-26:
            # a video that started after the pause played on under a film). After the console
            # switch: cage has to let go of the screen first, and a frozen one can't.
            r = sudo("systemctl", "freeze", APP_UNIT)
            if r.returncode:                    # can't be frozen: it can't stay behind either
                event("app.freeze_failed", app=app_id, error=(r.stderr or "").strip()[-200:])
                threading.Thread(target=self.close, args=("couldn't be frozen behind Pi TV",), daemon=True).start()

        event("app.left", app=app_id, why=why, ms=round((time.time() - t0) * 1000))
        return {"ok": True}

    def close(self, why="request", wait=False):
        """The app ends (memory back); Pi TV if it was on screen."""
        if not self.running:
            return {"ok": True, "noop": True}
        self.why = why
        sudo("systemctl", "thaw", APP_UNIT)    # a frozen one never sees the stop signal
        sudo("systemctl", "stop", APP_UNIT)    # _watch sees it go and cleans up
        if wait:
            for _ in range(80):
                if not self.running:
                    break
                time.sleep(0.25)
        return {"ok": True}

    def kill(self, why, say=None):
        """The way out of a hung app: ended at once (SIGKILL, frozen or not), Pi TV on screen.
        No lock: whatever hung may be holding it."""
        app_id = self.running
        self.gen += 1                           # an open() still under way won't switch back to it
        self.busy, self.why = 0.0, why
        r = sudo("systemctl", "kill", "-s", "KILL", APP_UNIT)
        if self.active or vt_active() == APP_VT:
            self._to_tv()
        name = (self.cfg.get(app_id) or {}).get("name", "The app")
        if say:
            self.player.say(f"{name} closed — {say}", 3500)
        event("app.killed", app=app_id, why=why, error=(r.stderr or "").strip()[-200:] or None)
        return {"ok": True}

    def _watch(self, app_id):
        time.sleep(2)
        why = "it exited"
        while self._state() in ("active", "activating", "reloading"):
            free, swap, stall = mem_available_mb(), swap_free_mb(), mem_stall()
            if (stall >= APP_PSI_FULL or (swap < APP_SWAP_MIN_MB and free < APP_SWAP_RAM_MB)
                    or free < (APP_ABORT_MB if self.active else APP_BG_MIN_MB)):
                self.kill(f"the Pi ran out of memory ({free} MB free, {swap} MB swap, stalled {stall:.0f}%)",
                          say=self.active and "the Pi ran out of memory")
                break
            if not self.active and time.time() - self.left_at > APP_BG_IDLE:
                why = "unused for 30 min"
                sudo("systemctl", "thaw", APP_UNIT)
                sudo("systemctl", "stop", APP_UNIT)
                break
            time.sleep(1)
        for _ in range(40):                     # gone, not "deactivating": it still holds the screen
            if self._state() in ("inactive", "failed", ""):
                break
            time.sleep(0.25)
        with self.lock:
            if self.running != app_id:
                return
            on_screen = self.active == app_id
            self.running = None
            try:
                os.unlink(APP_MARK)
            except FileNotFoundError:
                pass
            if on_screen:
                self._to_tv()
        event("app.closed", app=app_id, why=self.why or why, on_screen=on_screen)
        self.why = None

    # Typing in the Web app, from a phone: both its keyboards (keyboard.js on a website, home/index.html) offer window.__tvText

    def typing(self):
        return self.asks if self.active else None

    def look_typing(self):
        """Does the page have its keyboard open? Asked after a key, as only a key opens or closes it."""
        self.looks = mine = self.looks + 1

        def look():
            for wait in (0.7, 1.5):                 # a slow page opens it later
                time.sleep(wait)
                if mine != self.looks:
                    return                          # another key since
                self._asks(cdp_eval("window.__tvText ? window.__tvText.get() : null") if self.active else None)
        threading.Thread(target=look, daemon=True).start()

    def _asks(self, now):
        if now != self.asks:
            self.asks = now
            live.changed()

    def type(self, text, done=False):
        if not self.active or not cdp_eval(f"!!window.__tvText && window.__tvText.set({json.dumps(text)}, {json.dumps(done)})"):
            self._asks(None)
            raise ValueError("the TV asks for no text now")
        self._asks(None if done else cdp_eval("window.__tvText.get()"))

    def toast(self, text, ms=2000):
        """tvd's OSD while an app is on screen (mpv is behind it): a box drawn in the app's page."""
        js = ("(()=>{let d=document.getElementById('tvd-toast');if(!d){d=document.createElement('div');"
              "d.id='tvd-toast';d.style.cssText='position:fixed;top:48px;right:48px;z-index:2147483647;"
              "background:rgba(0,0,0,.8);color:#fff;font:600 34px sans-serif;padding:18px 30px;"
              "border-radius:14px;white-space:pre-line;pointer-events:none';document.body.appendChild(d)}"
              f"d.textContent={json.dumps(text)};d.style.display='block';clearTimeout(window.__tvdToast);"
              f"window.__tvdToast=setTimeout(()=>d.style.display='none',{int(ms)})}})()")
        threading.Thread(target=cdp_eval, args=(js,), daemon=True).start()

    def at_home(self):
        """The app's own start page (YouTube TV: '#/', which is also its account screen),
        where Back has nowhere left to go."""
        return cdp_eval("location.hash") in ("#/", "")

    def _web(self, name):
        """A website (config "web": its home page, in pi/webapp): pages have no TV keys of their
        own, so ▶/⏸ ⏪/⏩ (and OK on its player) act on its biggest video, which plays full screen, and Back steps
        out of full screen, then back a page, and from its home page back to Pi TV."""
        home = self.cfg[self.active]["web"].rstrip("/")
        js = ("(()=>{const vs=[...document.querySelectorAll('video')].filter(v=>v.offsetWidth>=400)"   # not tile previews
              ".sort((a,b)=>b.offsetWidth*b.offsetHeight-a.offsetWidth*a.offsetHeight);"
              "const v=vs.find(v=>!v.paused)||vs[0];"
              "const fs=document.fullscreenElement;const k=%s;const a=document.activeElement;"
              "if(window.__tvKbKey&&window.__tvKbKey(%s))return 'ok';"   # an open keyboard takes media keys
              "if(k==='back'){if(window.__tvBack&&window.__tvBack())return 'fs';"   # the page's own Back first
              "if(fs){document.exitFullscreen();return 'fs'}"
              f"if(location.href.replace(/\\/$/,'')==={json.dumps(home)})return 'home';history.back();return 'back'}}"
              "if(k==='fs'&&fs){document.exitFullscreen();return 'ok'}"
              "if(!v)return 'none';"
              "if(k==='fs'){v.requestFullscreen();if(v.paused)v.play();return 'ok'}"
              "if(k==='toggle'||(k==='ok'&&(fs||(a!==document.body&&(a.contains(v)||v.contains(a)))))){if(v.paused){v.play();if(!fs)v.requestFullscreen()}else v.pause();return 'ok'}"
              "if(typeof k==='number'&&(fs||k%%30===0)){v.currentTime=Math.max(0,v.currentTime+k);return 'ok'}"
              "return 'none'})()")
        k = {"play": "'toggle'", "pause": "'toggle'", "ok": "'ok'", "back": "'back'", "blue": "'fs'", "stop": "'stop'",
             "left": "-10", "right": "10", "rewind": "-30", "fastforward": "30"}[name]
        r = cdp_eval(js % (k, json.dumps(name)))
        if r == "none" and name == "blue":
            self.toast("No video on this page")
        if r == "home":
            self.leave("Back on its home page")
        elif r in ("none", None) and name in ("ok", "left", "right") and self.kb:   # None: page slow to answer
            self.kb.tap(APP_KEYS[name])         # not a full-screen video: the page's own focus moves

    def key(self, name, held_again):
        """A remote key while an app is on screen: True if it was the app's."""
        if name in ("5", "9") and not held_again and self.busy and time.time() - self.busy > 1.5:
            threading.Thread(target=self.kill, args=(f"{name} pressed while it hung", "it was stuck"), daemon=True).start()
            return True                             # the emergency exit: a switch that's stuck
        if not self.active:
            return name in ("5", "9")               # mid-switch: no second switch on top
        web = self.cfg.get(self.active, {}).get("web")
        if web:
            self.look_typing()
        if name == "blue" and web and not held_again:   # D on a website: its video full screen (asked 2026-10-27)
            threading.Thread(target=self._web, args=(name,), daemon=True).start()
            return True
        if name in ("red", "green", "yellow", "blue"):
            return False                            # volume, mute, speaker: tvd's in an app too (asked)
        if held_again and name not in ("up", "down", "left", "right", "rewind"):
            return True                             # a held OK/Back must not press twice (⏪ held: deletes on)
        if name in ("5", "9"):                      # 5 the way back, 9 the switch (both ways)
            threading.Thread(target=self.leave, args=(f"remote {name}",), daemon=True).start()
        elif web and name in ("play", "pause", "ok", "back", "left", "right",
                                                                       "rewind", "fastforward", "stop"):
            threading.Thread(target=self._web, args=(name,), daemon=True).start()
        elif name == "back" and self.at_home():
            threading.Thread(target=self.leave, args=("Back on its home screen",), daemon=True).start()
        elif name in APP_KEYS and self.kb:
            self.kb.tap(APP_KEYS[name])
        return True
