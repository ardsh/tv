"""The TV's own remote, over HDMI-CEC: its keys, and staying the source it talks to."""
import fcntl, os, re, struct, subprocess, threading, time

from .base import box, event
from .network import NET
from .system import power
from .library import item_name, playlist, show_dir
from .sound import sink_volume, toggle_output
from .menu import cont_right
from .keys import EV_KEY, EVENT, EVIOCGRAB, KEYS


# linux/cec.h: struct cec_msg and the three ioctls the follower needs
CEC_MSG = struct.Struct("=QQIIII16s7Bx")
CEC_TRANSMIT = (3 << 30) | (CEC_MSG.size << 16) | (0x61 << 8) | 5
CEC_RECEIVE = (3 << 30) | (CEC_MSG.size << 16) | (0x61 << 8) | 6
CEC_S_MODE = (1 << 30) | (4 << 16) | (0x61 << 8) | 9
CEC_MODE_INITIATOR, CEC_MODE_FOLLOWER = 0x01, 0x10
OP = {"feature_abort": 0x00, "image_view_on": 0x04, "standby": 0x36, "give_deck_status": 0x1A, "deck_status": 0x1B,
      "routing_change": 0x80, "routing_information": 0x81, "active_source": 0x82, "request_active_source": 0x85,
      "set_stream_path": 0x86, "menu_request": 0x8D, "menu_status": 0x8E, "give_power_status": 0x8F,
      "report_power_status": 0x90, "vendor_command_with_id": 0xA0, "inactive_source": 0x9D}


class Cec:
    """Sole owner of the CEC adapter. Keys arrive via evdev (rc-cec); everything else
    the TV asks is answered by our own follower on /dev/cec*.

    Samsung only forwards remote keys to the device it believes is the active
    source, and answers "Not Available" otherwise. Two rules keep that belief true
    (2026-10-09, the remote "stopped working" after deploys):
      - never re-register the adapter when it is already set up (a re-register makes
        the TV drop us as active source), and
      - answer SET_STREAM_PATH / ROUTING_* / REQUEST_ACTIVE_SOURCE / MENU_REQUEST /
        GIVE_DEVICE_POWER_STATUS like a real playback device."""

    def __init__(self, cfg):
        self.ok = False
        self.dev, self.idx = self._find_adapter(cfg.get("cec", "auto"))
        self.phys = None
        self.la = 4
        self.active = False            # does the TV show us? (tracked from CEC routing)
        self.fd = None
        self.hold = {}                 # key -> (first_press_time, last_seek_time)
        self.power_ask = 0             # when "Shut down?" went up (0 = not showing)
        self.last_logged = {}          # code -> last time it was logged
        self.menu_at = 0               # when the Continue list went up (a number picks from it)
        if self.dev:
            threading.Thread(target=self._run, daemon=True, name="cec").start()
        elif cfg.get("cec", "auto") == "auto":
            threading.Thread(target=self._wait_for_tv, daemon=True, name="cec-wait").start()

    def _wait_for_tv(self):
        """tvd started while the TV was off (its HDMI port reads disconnected, so no
        adapter is found): keep looking, and start the remote once the TV is on —
        else the remote stays dead until the next restart (2026-10-10)."""
        while not self.dev:
            time.sleep(5)
            dev, idx = self._find_adapter("auto")
            if dev:
                self.dev, self.idx = dev, idx
                event("cec.found_late", dev=dev)
                threading.Thread(target=self._run, daemon=True, name="cec").start()

    @staticmethod
    def _find_adapter(choice):
        if choice == "none":
            return None, None
        if choice != "auto":
            return choice, int(re.sub(r"\D", "", choice) or 0)
        for i in range(2):             # cec<i> sits on connector HDMI-A-<i+1>
            for card in ("card0", "card1"):
                st = f"/sys/class/drm/{card}-HDMI-A-{i + 1}/status"
                if os.path.exists(st):
                    with open(st) as f:
                        if f.read().strip() == "connected":
                            return f"/dev/cec{i}", i
        return None, None

    def _cec_ctl(self, *args):
        return subprocess.run(["cec-ctl", "-d", self.dev, *args], capture_output=True, text=True, timeout=10)

    def _run(self):
        out = self._cec_ctl().stdout
        fresh = "'Pi TV'" not in out or re.search(r"Logical Address Mask\s*:\s*0x0000", out)
        if fresh:                      # only at boot: re-registering costs us the active source
            out = self._cec_ctl("--playback", "--osd-name", "Pi TV").stdout
        m = re.search(r"Physical Address\s*:\s*([\d.]+)", out)
        self.phys = m[1] if m else None
        m = re.search(r"Logical Address\s*:\s*(\d+)", out)
        self.la = int(m[1]) if m else 4
        event("cec.ready", phys=self.phys, la=self.la, registered=bool(fresh))
        threading.Thread(target=self._follow, daemon=True, name="cec-follow").start()
        while True:
            evdev = self._find_input()
            if not evdev:
                self.ok = False
                time.sleep(5)
                continue
            try:
                with open(evdev, "rb", buffering=0) as f:
                    self.ok, self.input = True, f
                    if box.apps and box.apps.active:        # reopened under an open app: still the app's
                        self.grab(True)
                    while True:
                        data = f.read(EVENT.size)
                        _, _, etype, code, value = EVENT.unpack(data)
                        if etype == EV_KEY and value in (1, 2):
                            try:
                                self._key(code, repeat=value == 2)
                            except Exception as e:  # noqa: BLE001 — one bad key must not kill the remote
                                event("remote.error", code=code, error=f"{type(e).__name__}: {e}")
            except OSError as e:
                self.ok = False
                event("cec.error", error=str(e))
                time.sleep(5)

    def grab(self, on):
        """Only tvd reads the remote (an app's compositor would read it too: cage picks up
        every keyboard, and YouTube got arrows straight from the TV but not OK)."""
        f = getattr(self, "input", None)
        try:
            if f and not f.closed:
                fcntl.ioctl(f.fileno(), EVIOCGRAB, 1 if on else 0)
        except OSError as e:
            event("cec.grab_failed", on=on, error=str(e))

    def _find_input(self):
        try:
            blocks = open("/proc/bus/input/devices").read().split("\n\n")
        except OSError:
            return None
        for b in blocks:
            if f'Name="vc4-hdmi-{self.idx}"' in b:
                m = re.search(r"Handlers=.*?(event\d+)", b)
                if m:
                    return f"/dev/input/{m[1]}"
        return None

    def _key(self, code, repeat):
        name = KEYS.get(code)
        held_again = repeat or self.seen_recently(code)  # the TV re-sends a held key as fresh presses
        if not held_again:
            event("remote.key", code=code, key=name)   # the census that maps every button
        if not self.active:            # keys only come to the active source: we are on screen
            self.active = True
            event("cec.on_screen", active=True, via="key")
        if name is None:
            return
        p = box.player
        if p is None:
            return
        t = time.time()
        if not held_again and (box.auto_off and box.auto_off.cancel(f"remote {name}") or box.sleep and box.sleep.key()):
            return                     # the key only meant "stay on"
        if box.apps and (box.apps.active or box.apps.busy) and box.apps.key(name, held_again):
            return                     # an app has the screen: the key was typed into it
        playing = p.session.get("state") in ("playing", "paused")
        if self._power_key(name, t, held_again):
            return
        menu = box.menu
        if menu and menu.is_open:
            if name in ("up", "down", "left", "right", "rewind") or not held_again:   # arrows held scroll, ⏪ held deletes
                if menu.key(name):
                    return
            elif name == "ok":
                menu.key("ok_held")                 # a hold: the row's options (if it has any)
                return
            elif name == "back" or name.isdigit():
                return                              # a held Back must not press twice
        elif menu and not held_again and not playing and name in ("up", "down"):
            return menu.open()                      # blank screen: up/down did nothing before
        elif menu and playing and name == "ok":
            first, last = self.hold.get("menu", (t, 0))
            if t - last > 0.6:
                first = t
            self.hold["menu"] = (first, t)
            if held_again and t - first >= 1.8:
                self.hold["menu"] = (t + 3600, t)   # once per hold
                return menu.open()
        try:
            if name in ("green", "yellow") or (playing and name in ("up", "down")):   # volume, held = keeps going
                last = self.hold.get(name, (0, 0))[1]  # ▲▼ while playing (2026-10-26, asked: was prev/next episode)
                if t - last < 0.25:
                    return
                self.hold[name] = (t, t)
                dev, pct, muted = sink_volume(5 if name in ("yellow", "up") else -5)
                box.player.say(f"{dev} · {'muted' if muted else f'{pct}%'}")
                return
            if name in ("left", "right", "rewind", "fastforward"):
                if not playing:                     # a blank screen: ▶ Browse, ◀ Search (2026-10-23)
                    if menu and not held_again and name in ("left", "right"):
                        menu.open_to(menu.browse_page if name == "right" else menu.search_keyboard)
                    return
                if name in ("rewind", "fastforward"):
                    return self._big_seek(p, name, t, held_again)
                first, last = self.hold.get(name, (t, 0))
                if not repeat and t - last > 0.6:
                    first = t                       # a fresh press, not a held one
                if t - last < 0.25:                 # coalesce to <= 4 seeks/s
                    self.hold[name] = (first, last)
                    return
                held = t - first
                step = 10 if held < 2 else 30 if held < 5 else 60
                sign = "-" if name == "left" else "+"
                p.ctl("seek", f"{sign}{step}")
                self.hold[name] = (first, t)
                return
            if held_again:
                return                              # holding OK must not toggle pause 12 times
            if name in ("ok", "playpause", "play", "pause"):   # both media keys toggle (asked for 2026-10-09)
                p.ctl("pause", "toggle") if playing else p.resume_last("remote")
            elif name in ("stop", "back") and playing:
                p.ctl("stop")
            elif name in ("next", "prev") and playing:
                fwd = name == "next"
                was = p.session.get("key")
                r = p.ctl("next" if fwd else "prev") or {}
                key = p.session.get("key")
                ep = bool(show_dir(was or ""))
                if key != was:                      # say what's on now: a switch shouldn't be a surprise
                    box.player.say(f"{'Next' if fwd else 'Previous'} {'episode' if ep else 'in this folder'}\n{item_name(key)}", 3000)
                elif playlist(was or ""):
                    box.player.say(("That was the last episode here" if ep else "That was the last one in this folder") if fwd
                              else "Back to the start — this is the first one", 2500)
                elif not r.get("ok", True):
                    box.player.say("Nothing after this", 2000)
            elif name in ("volup", "voldown"):
                p.ctl("vol", "+5" if name == "volup" else "-5")
            elif name == "red":
                dev, pct, muted = sink_volume(mute=True)
                box.player.say(f"{dev} · {'muted' if muted else f'{pct}%'}")
            elif name == "blue":
                box.player.say(f"Sound: {toggle_output()}")
            elif name.isdigit():
                self._digit(p, int(name), playing)
        except Exception as e:  # noqa: BLE001 — a bad key must never kill the remote thread
            event("remote.error", key=name, error=str(e))

    BIG_FIRST, BIG_MAX, BIG_CHAIN = 60, 600, 2.5

    def _big_seek(self, p, name, t, held_again):
        """⏪/⏩ (2026-10-23): the arrows stay fine-grained; these cover ground. One press is
        1 min; each press within 2.5 s of the last doubles it (2, 4, 8, max 10 min); holding
        keeps going in 10 min steps about twice a second. Turning around starts at 1 min."""
        sign, step, last = self.hold.get("big", ("", 0, 0))
        want = "-" if name == "rewind" else "+"
        if held_again:
            if t - last < 0.45:
                return                              # a held key repeats fast: ~2 jumps a second
            step = self.BIG_MAX
        elif sign == want and t - last < self.BIG_CHAIN:
            step = min(step * 2, self.BIG_MAX)
        else:
            step = self.BIG_FIRST
        self.hold["big"] = (want, step, t)
        p.ctl("seek", f"{want}{step}")
        box.player.say(f"{'⏪' if want == '-' else '⏩'} {'−' if want == '-' else '+'}{step // 60} min", 1200)

    def _power_key(self, name, t, held_again):
        """Hold Back (or Stop) 3 s: "Shut down?" on screen, OK = yes, any other key = no
        (2026-10-10). A short press keeps its job. True if the key was used here."""
        first, last = self.hold.get("power", (t, 0))
        if name in ("back", "stop"):
            if t - last > 0.6:
                first = t                           # a fresh press starts a new hold
            self.hold["power"] = (first, t)
            if t - first >= 3 and not self.power_ask:
                self.power_ask = t
                box.player.say("Shut down the TV box?\n\nOK = shut down     any other key = cancel", 15000)
                return True
            if self.power_ask and t - last < 0.6:
                return True                         # still holding from the prompt
        if not self.power_ask:
            return False
        if held_again:
            return True
        asked, self.power_ask = self.power_ask, 0
        if t - asked > 15:
            return False                            # the prompt timed out: a normal key
        if name == "ok":
            box.player.say("Shutting down — press the button on the Pi to turn it back on", 8000)
            power("off")
        else:
            box.player.say("Cancelled", 1500)
        return True

    def _digit(self, p, n, playing):
        """Numbers never move you anywhere you can't come back from (2026-10-10).
        Playing: 0 back to where I was, 1 subtitles, 2 audio language, 3 info,
        4/6 subtitle timing, 5 the menu. Blank screen: 5 the menu, any other number shows
        Continue Watching; a number pressed while that list is up plays that item."""
        if playing:
            if n == 0:
                box.player.say(p.back(), 2500)
            elif n == 1:
                p.ctl("sub", "next")
            elif n == 2:
                p.ctl("aud", "next")
            elif n == 3:
                box.player.say(p.info_text(), 5000)
            elif n in (4, 6):
                p.ctl("subdelay", "-0.5" if n == 4 else "+0.5")
            elif n == 5 and box.menu:            # the menu while playing: Subtitles is on top (2026-10-10)
                box.menu.open()
            elif n in (7, 8) and box.menu:      # shortcuts (2026-10-23): Browse, Search
                box.menu.open_to({7: box.menu.browse_page, 8: box.menu.search_keyboard}[n])
            elif n == 9 and box.apps:                # 9 switches to the app and back (2026-10-26; was Library)
                box.apps.switch()
            return
        listed = time.time() - self.menu_at < 10    # the Continue list is on screen
        if n == 9 and box.apps and box.apps.available() and not listed:
            return box.apps.switch()
        if n == 5 and box.menu and not listed:  # 5 is the menu, blank screen or not (2026-10-23)
            return box.menu.open()
        cont = p.continue_list()[:9]
        if not cont:
            return box.player.say("Nothing to continue — find something on the phone"
                             + (f"\n\nPhone remote: {NET['addr']}" if NET.get("addr") else ""), 6000)
        if time.time() - self.menu_at < 10 and 1 <= n <= len(cont):
            self.menu_at = 0                  # the list is on screen: this number picks
            p.play(cont[n - 1]["key"], why=f"remote: Continue Watching #{n}")
            return
        self.menu_at = time.time()            # blank screen: any number just shows the list
        rows = [f"{i}   {c['name']}   {cont_right(c)}" for i, c in enumerate(cont, 1)]
        addr = f"\n\nPhone remote: {NET['addr']}" if NET.get("addr") else ""
        box.player.say("Continue watching — press a number\n\n" + "\n".join(rows) + addr, 10000)

    def seen_recently(self, code):
        """True if this key was also pressed < 0.6 s ago, i.e. it is being held."""
        t, last = time.time(), self.last_logged.get(code, 0)
        self.last_logged[code] = t
        return t - last < 0.6

    # -- follower: answer the TV like a real playback device

    def _pa(self):
        a, b, c, d = (int(x) for x in (self.phys or "1.0.0.0").split("."))
        return bytes([(a << 4) | b, (c << 4) | d])

    def _send(self, to, op, payload=b""):
        if self.fd is None:
            return
        data = bytes([(self.la << 4) | to, op]) + payload
        msg = CEC_MSG.pack(0, 0, len(data), 0, 0, 0, data.ljust(16, b"\0"), 0, 0, 0, 0, 0, 0, 0)
        try:
            fcntl.ioctl(self.fd, CEC_TRANSMIT, bytearray(msg))
        except OSError as e:
            event("cec.tx_failed", op=hex(op), error=str(e))

    def claim(self):
        """We are what's on screen: say so (no power-on, no input switch by itself)."""
        self.active = True
        self._send(15, OP["active_source"], self._pa())

    def _follow(self):
        try:
            self.fd = os.open(self.dev, os.O_RDWR)
            fcntl.ioctl(self.fd, CEC_S_MODE, struct.pack("I", CEC_MODE_INITIATOR | CEC_MODE_FOLLOWER))
        except OSError as e:
            self.fd = None
            return event("cec.error", error=f"follower: {e}")
        mine = self._pa()
        time.sleep(1)                  # let main() hand us the player
        p = box.player
        if p and p.session.get("state") == "playing":
            self.claim()               # a film is running on us: the TV is almost surely here
        while True:
            buf = bytearray(CEC_MSG.size)
            try:
                fcntl.ioctl(self.fd, CEC_RECEIVE, buf)
            except OSError as e:
                if e.errno in (11, 4):     # EAGAIN / EINTR
                    continue
                event("cec.error", error=f"receive: {e}")
                time.sleep(2)
                continue
            f = CEC_MSG.unpack(buf)
            n, data = f[2], f[6]
            if n < 2:
                continue
            src, op, arg = data[0] >> 4, data[1], data[2:n]
            if op not in (0x44, 0x45):     # key presses are logged as remote.key
                # Every other message the TV (or another device) sends, to learn what this
                # TV says when it's turned on at our input (2026-10-13: keys stopped for
                # 3 days after another device claimed the screen; only re-selecting the
                # source brought them back).
                event("cec.rx", src=src, dst=data[0] & 0x0F, op=hex(op), arg=bytes(arg).hex())
            was = self.active
            try:
                if op in (OP["set_stream_path"], OP["routing_information"]) and len(arg) >= 2:
                    if arg[:2] == mine:
                        self.claim()
                    else:
                        self.active = False
                elif op == OP["routing_change"] and len(arg) >= 4:
                    if arg[2:4] == mine:
                        self.claim()
                    else:
                        self.active = False
                elif op == OP["active_source"] and arg[:2] != mine:
                    self.active = False
                elif op == OP["request_active_source"] and self.active:
                    self.claim()
                elif op == OP["menu_request"]:
                    self._send(src, OP["menu_status"], b"\x00")             # activated: keys please
                elif op == OP["give_power_status"]:
                    self._send(src, OP["report_power_status"], b"\x00")     # on
                elif op == OP["give_deck_status"]:
                    playing = box.player and box.player.session.get("state") == "playing"
                    self._send(src, OP["deck_status"], b"\x11" if playing else b"\x1a")  # play / stop
                elif op == OP["vendor_command_with_id"] and (data[0] & 0x0F) != 0x0F:
                    self._send(src, OP["feature_abort"], bytes([op, 0]))
            except Exception as e:  # noqa: BLE001
                event("cec.error", error=f"follow {hex(op)}: {e}")
            if self.active != was:
                event("cec.on_screen", active=self.active, via=hex(op), src=src, arg=bytes(arg).hex())

    def wake(self):
        """Outbound: TV on, switch to our input. Only on behalf of a person."""
        if not self.dev:
            return
        self._send(0, OP["image_view_on"])
        self.claim()

    def standby(self):
        """Outbound: the TV off. Only if it shows us: on another input someone may be watching. True if it was told."""
        if not self.dev or not self.active:
            return False
        self._send(0, OP["standby"])

        def obeyed():                  # not every TV does: the log says so
            time.sleep(20)
            event("cec.standby", tv_gone=not (box.screen and box.screen()))
        threading.Thread(target=obeyed, daemon=True).start()
        return True
