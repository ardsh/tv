"""The machine: memory, consoles, switching it off, its health."""
import glob, math, os, subprocess, threading, time

from .base import box, event, live, sudo
from .network import NET


def mem_available_mb():
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("MemAvailable:"):
                return int(line.split()[1]) // 1024
    return 0


def swap_free_mb():
    with open("/proc/meminfo") as f:
        for line in f:
            if line.startswith("SwapFree:"):
                return int(line.split()[1]) // 1024
    return 0


def mem_stall():
    """% of the last 10 s that every task waited on memory (PSI "full avg10")."""
    try:
        with open("/proc/pressure/memory") as f:
            for line in f:
                if line.startswith("full"):
                    return float(line.split()[1].split("=")[1])
    except (OSError, ValueError, IndexError):
        pass
    return 0.0


def health(mpv_ok, cec):
    def read(path, default=None):
        try:
            with open(path) as f:
                return f.read().strip()
        except OSError:
            return default
    temp = read("/sys/class/thermal/thermal_zone0/temp")
    mem = {l.split(":")[0]: int(l.split()[1]) for l in (read("/proc/meminfo", "") or "").splitlines() if l}
    thr = read("/sys/devices/platform/soc/soc:firmware/get_throttled")
    if thr is None:                    # Pi 5 on this kernel: only the under-voltage alarm is exposed
        for h in os.listdir("/sys/class/hwmon") if os.path.isdir("/sys/class/hwmon") else []:
            if read(f"/sys/class/hwmon/{h}/name") == "rpi_volt":
                thr = read(f"/sys/class/hwmon/{h}/in0_lcrit_alarm")
    return {"mpv": mpv_ok, "cec": cec.ok, "cec_active": bool(cec.active), "internet": NET["ok"], "tempC": round(int(temp) / 1000) if temp else None,
            "throttled": (int(thr, 16) != 0) if thr else None,
            "mem_free_mb": mem.get("MemAvailable", 0) // 1024}


def power(action):
    """Shut the box down or restart it. systemd stops tvd first, and tvd's SIGTERM
    handler saves marks and fastresume. Turning it back on: the Pi 5's power button."""
    if box.pc:
        raise ValueError("only on the Pi")
    verb = {"off": "poweroff", "reboot": "reboot"}.get(action)
    if not verb:
        raise ValueError("action must be off or reboot")
    event("power." + action)
    threading.Timer(1.5, lambda: subprocess.run(["sudo", "-n", "systemctl", verb])).start()
    return {"ok": True, "action": action}


class AutoOff:
    """'Shut down once the downloads finish', armed from the phone. Waits while
    anything is still downloading (a paused download isn't) and while something plays (never cuts a film
    off), then warns on the TV for a minute; any remote key or the phone cancels."""
    GRACE = 60
    PAUSE_GIVEUP = 20 * 60

    def __init__(self):
        self.armed = False
        self.deadline = 0              # countdown running until this time (0 = not counting)
        self.paused_since = 0
        threading.Thread(target=self._loop, daemon=True, name="auto-off").start()

    def set(self, on):
        self.armed, self.deadline = bool(on), 0
        event("power.after_downloads", on=self.armed)
        return {"ok": True, **self.view()}

    def cancel(self, why):
        """A remote key during the countdown: stay on, and disarm."""
        if not self.deadline:
            return False
        self.armed, self.deadline = False, 0
        event("power.after_downloads", on=False, why=why)
        box.player.say("Staying on", 2500)
        return True

    def waiting_for(self):
        fetching = [f for f in (box.fetcher.status() if box.fetcher else []) if f.get("state") == "fetching" and not f["paused"]]
        if fetching:
            return f"{len(fetching)} download{'s' if len(fetching) > 1 else ''}"
        st = box.player.session.get("state") if box.player else None
        if st == "paused":             # a pause is still watching, unless it was left for good
            self.paused_since = self.paused_since or time.time()
            if time.time() - self.paused_since < self.PAUSE_GIVEUP:
                return "the paused film (or 20 min of pause)"
        else:
            self.paused_since = 0
        if st == "playing":
            return "what's playing to finish"
        if box.player and box.player.playing_afar():
            return "the film on the computer to finish"
        return None

    def view(self):
        if not self.armed:
            return {"armed": False}
        return {"armed": True, "waiting": self.waiting_for(),
                "countdown": max(0, round(self.deadline - time.time())) if self.deadline else None}

    def _loop(self):
        while True:
            time.sleep(5)
            if not self.armed:
                continue
            try:
                busy = self.waiting_for()
            except Exception:  # noqa: BLE001 — a hiccup in status isn't a reason to shut down
                continue
            if busy:
                if self.deadline:      # something started again: back to waiting
                    self.deadline = 0
                continue
            if not self.deadline:
                self.deadline = time.time() + self.GRACE
                event("power.after_downloads_countdown")
                box.player.say("Downloads finished — shutting down in 60 s\nPress any key on the remote to stay on", self.GRACE * 1000)
            elif time.time() >= self.deadline:
                self.armed, self.deadline = False, 0
                power("off")


PCM = "/proc/asound/card*/pcm*p/sub*/status"


def sounding():
    """Does anything play sound on the TV (Spotify does, under a black screen)?"""
    for f in glob.glob(PCM):
        with open(f) as s:
            if "RUNNING" in s.read():
                return True
    return False


class Sleep:
    """The sleep timer: after some minutes, or when what's on ends, the film stops at its place and the TV goes to
    standby. The Pi stays on. The same with a screen that is black, or paused, and that nobody touches for
    idle_standby_minutes. In the last minute the sound fades away, and any key on the remote means: not yet."""
    LAST, MORE, FADE = 60, 30 * 60, -30          # seconds, seconds, dB

    def __init__(self, cfg):
        self.idle = 60 * cfg.get("idle_standby_minutes", 0)
        self.until, self.why = 0, None           # when, and "timer" or "idle"
        self.end = False                         # when what's on ends
        self.quiet = time.time()                 # since when nothing is on and nobody does anything
        self.warned = False
        threading.Thread(target=self._loop, daemon=True, name="sleep").start()

    def set(self, minutes=None, end=False):
        """In so many minutes, or at the end of what's on, or (neither) not at all."""
        if end and box.player.session.get("state") not in ("playing", "paused"):
            return {"ok": False, "error": "nothing is on"}
        self._count(time.time() + 60 * float(minutes) if minutes else 0, "timer")
        self.end = bool(end)
        event("sleep.set", minutes=minutes, end=self.end)
        return {"ok": True, **self.view()}

    def view(self):
        left = self.until - time.time() if self.until else None
        return {"armed": bool(self.end or self.until), "end": self.end, "minutes": left and max(1, math.ceil(left / 60)),
                "last": bool(left and left <= self.LAST)}

    def text(self):
        v = self.view()
        return "at the end" if v["end"] else f"in {v['minutes']} min" if v["armed"] else ""

    def key(self):
        """A key on the remote. In the last minute it only means "not yet": True, and it does nothing else."""
        self.quiet = time.time()
        if not (self.warned and self.until):
            return False
        timer = self.why == "timer"
        self._count(time.time() + self.MORE if timer else 0, "timer")
        box.player.say(f"{self.MORE // 60} minutes more" if timer else "Staying on", 2500)
        event("sleep.not_yet")
        return True

    def at_end(self):
        """What's on has ended. True if the timer waited for that: then nothing follows."""
        if not self.end:
            return False
        self.end = False
        threading.Thread(target=self._off, args=("end",), daemon=True).start()
        return True

    def _count(self, until, why):
        self.until, self.why, self.end = until, why, False
        if self.warned:
            self.warned = False
            self._gain(0)
        live.changed()

    def _gain(self, db):
        try:
            box.player.mpv.cmd("set_property", "volume-gain", round(db, 1))       # not "volume": that one is remembered
        except (ConnectionError, RuntimeError, OSError):
            pass                                 # mpv isn't there (an app is)

    def _off(self, why):
        p = box.player
        if box.apps and box.apps.active:
            box.apps.leave("sleep timer", film=False)
        if p.session.get("state") == "playing":
            p.ctl("stop")
        told = box.cec.standby()
        event("sleep.off", why=why, tv=told)
        self._count(0, None)
        self.quiet = time.time()

    def _look(self):
        t, on = time.time(), box.player.session.get("state")
        if on == "playing" or (box.menu and box.menu.is_open) or (box.apps and box.apps.active) or (box.hotspot and box.hotspot.stage) \
                or not box.cec.active:
            self.quiet = t
        if self.end and on not in ("playing", "paused"):
            self.set()                           # stopped by hand
        if self.why == "idle" and self.until and self.quiet == t:
            self._count(0, None)                 # something goes on again
        if self.idle and not self.until and t - self.quiet > self.idle - self.LAST:
            if sounding() or box.player.no_tv():
                self.quiet = t                   # music, or the TV is off already
            else:
                self._count(t + self.LAST, "idle")
        left = self.until - t
        if self.until and left <= 0:
            self._off(self.why)
        elif self.until and left <= self.LAST:
            if not self.warned:
                self.warned = True
                live.changed()
                box.player.say("The TV goes off in a minute\n" + (f"Any key: {self.MORE // 60} minutes more" if self.why == "timer" else "Any key: it stays on"), 6000)
            if on == "playing":
                self._gain(self.FADE * (1 - left / self.LAST))

    def _loop(self):
        while True:
            time.sleep(1)
            try:
                self._look()
            except Exception as e:  # noqa: BLE001 — the next look may do better
                event("sleep.error", error=f"{type(e).__name__}: {e}")
                time.sleep(30)


def vt_active():
    try:
        return int(open("/sys/class/tty/tty0/active").read().strip()[3:])
    except (OSError, ValueError):
        return None


def chvt(n):
    if vt_active() != n:
        sudo("chvt", str(n))
