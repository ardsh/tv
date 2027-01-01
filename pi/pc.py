#!/usr/bin/env python3
"""Pi TV on this computer, from the Pi's USB stick: the same tvd and page (in a window of its
own), films in an mpv window. What's watched here goes on at its place on the TV, and back.

  python3 pi/pc.py           open it; closing the window saves, and unmounts the stick
  python3 pi/pc.py --install put it in the applications menu, and open it when the stick is plugged in

No stick here, but the Pi is on: the Pi's page, with a switch where films play: on the TV, or here
in mpv, over the network (lan.py). TV_ROOT=<folder>: that folder instead of the stick (nothing is
mounted or unmounted). TV_PI=<address>: the Pi, when it has no usual name.

The stick may be pulled out while it's open. Both windows stay: mpv reads far ahead, so a film
goes on from memory (often to its end), and what was written is on the stick within SYNC
seconds. tvd holds on to the stick in many places (open downloads, caches), so instead of
undoing each, this process starts itself afresh (exec), first into away(), then, once the stick
is back, into the app again; the windows, the lock and the film are handed over (WAIT).

The Pi boots from this stick and goes on from the same state files: nothing that only holds for
a computer may be saved there (see keep_for_the_pi)."""
import ctypes, fcntl, json, os, shutil, signal, socket, subprocess, sys, threading, time, urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.expanduser("~/.local/share/pi-tv")
RUN = f"{os.environ.get('XDG_RUNTIME_DIR', '/tmp')}/pi-tv"
STICK, BOOT = "/dev/disk/by-label/tvroot", "/dev/disk/by-label/TVBOOT"
SYNC = 4                                         # seconds between flushes to the stick
WAIT = "PITV_WAIT"                               # env: {lock, page, mpv, film, volume} handed over a restart
PLACES = f"{DATA}/places.json"                   # places in films not on the stick yet: it was out
PORT = int(os.environ.get("PC_PORT", 7677))      # not tvd's 7676: the laptop's own catalog has it
PI = (os.environ["TV_PI"],) if os.environ.get("TV_PI") else ("http://tv.local/", "http://tv.fritz.box/", "http://tv.lan/")


def out(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True).stdout.strip()


def say(text):
    print(text, flush=True)
    if shutil.which("notify-send"):
        subprocess.run(["notify-send", "-a", "Pi TV", "-i", f"{DATA}/icon.svg", "Pi TV", text])


def mounted(dev):
    return out("findmnt", "-rno", "TARGET", os.path.realpath(dev)).split("\n")[0] if os.path.exists(dev) else ""


def stick():
    """Where the stick's media folder is, mounted if it wasn't; None without a stick."""
    if not os.path.exists(STICK):
        return None
    for _ in range(20):                          # just plugged in: the desktop may be mounting it too
        if mounted(STICK):
            break
        subprocess.run(["udisksctl", "mount", "-b", os.path.realpath(STICK)], capture_output=True)
        time.sleep(0.3)
    root = f"{mounted(STICK)}/media/tv"
    return root if os.path.isdir(f"{root}/state") else None


def flush(root):
    """Everything written so far onto the stick now (a no-op when there's nothing)."""
    try:
        fd = os.open(root, os.O_RDONLY)
        try:
            ctypes.CDLL(None).syncfs(fd)
        finally:
            os.close(fd)
    except OSError:                              # just pulled out
        pass


class Child:
    """A process started before a restart: still our child, so waitpid knows it."""
    def __init__(self, pid):
        self.pid, self.done = pid, False

    def poll(self):
        try:
            self.done = self.done or os.waitpid(self.pid, os.WNOHANG)[0] != 0
        except ChildProcessError:
            self.done = True
        return 0 if self.done else None

    def terminate(self):
        if self.poll() is None:
            os.kill(self.pid, signal.SIGTERM)

    def wait(self, secs):
        end = time.time() + secs
        while self.poll() is None and time.time() < end:
            time.sleep(0.05)


def restart(lock, **handed):
    os.set_inheritable(lock.fileno(), True)
    os.environ.pop("TV_ROOT", None)
    os.environ[WAIT] = json.dumps({"lock": lock.fileno(), **handed})
    os.execv(sys.executable, [sys.executable, os.path.abspath(sys.argv[0])])


def the_pi():
    """Its address, if it answers."""
    for url in PI:
        try:
            urllib.request.urlopen(f"{url.rstrip('/')}/status", timeout=3).close()
            return url
        except OSError:
            continue
    return None


def places():
    try:
        with open(PLACES) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def keep_place(film, at):
    """The place in a film, kept on this computer until the stick can have it."""
    if (film.get("position") or 0) > 0:
        dur = film.get("duration")
        with open(PLACES, "w") as f:
            json.dump({**places(), film["key"]: {"position": round(film["position"], 1), "duration": dur, "updatedAt": at,
                                                 "finished": bool(dur and film["position"] >= dur * 0.95)}}, f)


def places_to(p):
    """Back on the stick: the places kept here, unless a film was watched on the Pi since."""
    for key, mark in places().items():
        have = p.marks.get(key) or {}
        if have.get("updatedAt", "") < mark["updatedAt"]:
            p.marks[key] = {**{k: v for k, v in have.items() if k != "finished"}, **{k: v for k, v in mark.items() if v}}
    p._save_marks()
    if os.path.exists(PLACES):
        os.unlink(PLACES)


def cached(m, duration):
    """Has mpv the whole film in memory?"""
    r = (m.get("demuxer-cache-state") or {}).get("seekable-ranges") or []
    return bool(duration) and any(x["start"] < 1 and x["end"] > duration - 3 for x in r)


def away(back, lock, show):
    """The stick is out: the windows stay and the film goes on from memory, its place kept here."""
    from tvd.base import now
    from tvd.player import Mpv
    page, mpv, film = Child(back["page"]), Child(back["mpv"]), back["film"]
    stop = threading.Event()
    m = Mpv(lambda ev: stop.set() if ev.get("event") == "client-message" and ev.get("args") == ["tv-stop"] else None)
    m.start()
    m.connected.wait(3)
    kept, looked = 0, time.time()
    if film:
        m.cmd("set", "keep-open", "yes")         # what's in memory is over: hold the picture, don't close
    while True:
        time.sleep(0.3)
        if film and mpv.poll() is None:
            film["position"] = m.get("time-pos") or film["position"]
            dry = bool(m.get("eof-reached")) and film["position"] < (film.get("duration") or 0) - 5
            if dry and not film["dry"]:
                m.cmd("show-text", "The USB stick is out — plug it in to go on", 3600 * 1000)
            film.update(dry=dry, paused=bool(m.get("pause")) and not dry)
            if stop.is_set() or time.time() - kept > 3:
                keep_place(film, now())
                kept = time.time()
        if film and (stop.is_set() or mpv.poll() is not None):
            film = None
            if mpv.poll() is None:
                m.cmd("stop")
        stop.clear()
        if page.poll() is not None and not film:
            mpv.terminate()
            return
        if show.is_set():
            show.clear()
            focus()
        if not film and time.time() - looked > 15:
            if the_pi():                         # the stick is in the Pi now
                restart(lock, page=page.pid, mpv=mpv.pid, film=None, volume=m.get("volume", 100))
            looked = time.time()
        if stick():
            if film:
                keep_place(film, now())
                film["whole"] = cached(m, film.get("duration"))
            restart(lock, page=page.pid, mpv=mpv.pid, film=film, volume=m.get("volume", 100))


def over_lan(pi, lock, show, back):
    """The Pi has the stick, and is on: its page here, films from it in mpv on this computer, or on the TV."""
    import lan
    from tvd.base import box
    from tvd.server import serve
    box.mpv_sock = f"{RUN}/mpv.sock"
    sock = socket.create_server(("127.0.0.1", PORT))                 # this computer only
    port = sock.getsockname()[1]
    mpv, page = (Child(back["mpv"]), Child(back["page"])) if back else (player(), window(f"http://127.0.0.1:{port}/"))
    far = lan.far = lan.Far(pi, sys.modules[__name__])
    serve(sock)
    print("the Pi's films here, port", port, flush=True)
    if back and far.mpv.connected.wait(10):
        far.mpv.cmd("set", "keep-open", "no")
        far.mpv.cmd("show-text", "", 1)
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: stop.set())
    while not stop.wait(0.5) and (page.poll() is None or far.film):  # a film still on plays to its end first
        if mpv.poll() is not None:
            mpv = player()
        if show.is_set():
            show.clear()
            if page.poll() is None:
                focus()
            else:
                page = window(f"http://127.0.0.1:{port}/")
        if not far.film and stick():                                 # it's here now
            restart(lock, page=page.pid, mpv=mpv.pid, film=None, volume=far.mpv.get("volume", 100))
    far.stop()
    for proc in (mpv, page):
        if proc.poll() is None:
            proc.terminate()
    os._exit(0)


def window(url):
    """The page as an app window. The process lives as long as the window (its own profile)."""
    chrome = next((c for c in map(shutil.which, ("google-chrome-stable", "chromium", "brave")) if c), None)
    if not chrome:
        sys.exit("needs Chrome or Chromium for its window")
    return subprocess.Popen([chrome, f"--app={url}", f"--user-data-dir={DATA}/chrome", "--class=pi-tv", "--window-size=1000,900",
                             "--no-first-run", "--no-default-browser-check",
                             "--password-store=basic"],     # nothing secret in it: no keyring to unlock
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def focus():
    """The window that's open already, to the front."""
    return bool(shutil.which("wmctrl")) and subprocess.run(["wmctrl", "-xa", "pi-tv"], capture_output=True).returncode == 0


def show_running():
    """Started again while it runs (or the stick is back): that one shows its window (again, if
    only a film was left)."""
    try:
        with open(f"{RUN}/pid") as f:
            pid = int(f.read())
        with open(f"/proc/{pid}/cmdline") as f:
            if os.path.basename(__file__) in f.read():
                return os.kill(pid, signal.SIGUSR1)
    except (OSError, ValueError):
        pass
    focus()                                      # just starting: its window comes by itself


def player():
    """mpv as on the Pi (subtitle look, languages), but in a window, there only while something
    plays, with its usual mouse and keys. Closing it stops the film; mpv itself stays."""
    # Read far ahead: a film is soon in memory whole. A third of what's free, 4 GB at most.
    with open("/proc/meminfo") as f:
        free = next(int(line.split()[1]) for line in f if line.startswith("MemAvailable")) >> 10
    ahead = min(4096, free // 3)
    with open(f"{RUN}/input.conf", "w") as f:
        f.write("CLOSE_WIN script-message tv-stop\nq script-message tv-stop\nMBTN_LEFT cycle pause\n")
    return subprocess.Popen(["mpv", "--no-config", f"--include={HERE}/mpv/mpv.conf", f"--input-ipc-server={RUN}/mpv.sock",
                             f"--input-conf={RUN}/input.conf", "--input-default-bindings=yes", "--force-window=no",
                             "--cache=yes", f"--demuxer-max-bytes={ahead}MiB", f"--demuxer-max-back-bytes={ahead}MiB",
                             "--gpu-context=auto", "--hwdec=auto-safe", "--ao=", "--audio-device=auto", "--autofit-larger=85%x85%",
                             f"--script-opts=ytdl_hook-ytdl_path={shutil.which('yt-dlp') or 'yt-dlp'}"])


def main():
    os.makedirs(DATA, exist_ok=True)
    os.makedirs(RUN, mode=0o700, exist_ok=True)
    os.environ["PATH"] = f"{os.path.expanduser('~/.local/bin')}:{os.environ['PATH']}"      # yt-dlp, from the menu too
    back = json.loads(os.environ.pop(WAIT, "null"))
    lock = os.fdopen(back["lock"], "w") if back else open(f"{RUN}/lock", "w")
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return show_running()                                        # one app, one window
    show = threading.Event()
    signal.signal(signal.SIGUSR1, lambda *_: show.set())
    with open(f"{RUN}/pid", "w") as f:
        f.write(str(os.getpid()))
    own = "TV_ROOT" not in os.environ                                                      # the stick is ours to unmount
    root = os.environ.get("TV_ROOT") or stick()
    sys.dont_write_bytecode = True
    sys.path.insert(0, HERE)
    os.environ.update(TV_ROOT=root or DATA, TV_MPV_SOCK=f"{RUN}/mpv.sock")
    if not root:
        pi = None if back and back["film"] else the_pi()             # a film from the stick goes on from memory first
        if pi:
            return over_lan(pi, lock, show, back)
        return away(back, lock, show) if back else say("Plug in the Pi's USB stick, or turn on the Pi.")
    from tvd import main as tvd
    from tvd.base import box, event, load_config, now, write_json
    from tvd.library import following_episodes
    box.pc, box.port = True, PORT
    sock = socket.create_server(("127.0.0.1", PORT))                 # this computer only
    cfg = {**load_config(), "cec": "none", "port_forwarding": False}
    box.mpv_sock = f"{RUN}/not-yet"                                  # connects once everything below is in place
    tvd.assemble(cfg, tv=False)
    p = box.player
    tv_volume, tv_night, last = p.volume, p.night, p.session.get("key") or p.session.get("last")

    def keep_for_the_pi():
        """On the stick nothing is ever playing here, and the volume is the TV's."""
        write_json("session.json", {"state": "stopped", "last": p.session.get("key") or p.session.get("last"), "volume": tv_volume, "night": tv_night})
    p._save_session, p.night = keep_for_the_pi, False
    p.session, p.volume = {"state": "stopped", "last": last}, back["volume"] if back else 100
    places_to(p)
    film = back and back["film"]
    if film and film["whole"]:                                       # it plays on from memory: tvd follows it again
        p.session = {"state": "paused" if film["paused"] else "playing", "key": film["key"], "name": film["name"], "paused": film["paused"],
                     "position": film["position"], "duration": film["duration"], "queue": following_episodes(film["key"])}
    on_event = p.mpv.on_event

    def from_mpv(ev):
        if ev.get("event") == "client-message" and ev.get("args") == ["tv-stop"]:
            threading.Thread(target=p.ctl, args=("stop",), daemon=True).start()     # not on mpv's reader thread
        else:
            on_event(ev)
    p.mpv.on_event = from_mpv
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
        signal.signal(sig, lambda *_: stop.set())
    tvd.serve(sock)
    threading.Thread(target=tvd.start_downloads, args=(cfg,), daemon=True).start()
    threading.Thread(target=tvd.watch_internet, daemon=True).start()
    event("pc.started", root=root)
    mpv, page = (Child(back["mpv"]), Child(back["page"])) if back else (player(), window(f"http://127.0.0.1:{PORT}/"))
    box.mpv_sock = f"{RUN}/mpv.sock"
    started = flushed = time.time()
    if back and p.mpv.connected.wait(10):
        p.mpv.cmd("set", "keep-open", "no")
        p.mpv.cmd("show-text", "", 1)
        if film and not film["whole"]:                               # the rest is on the stick again
            box.downloads_ready.wait(20)
            p.play(film["key"], why="the stick is back", start=film["position"], wake=False, paused=film["paused"])
    # until the page is closed; a film still on plays to its end (or until it's closed) first
    while not stop.wait(0.5) and (page.poll() is None or p.session.get("state") in ("playing", "paused")):
        if mpv.poll() is not None:
            mpv = player()
        if show.is_set():
            show.clear()
            if page.poll() is None:
                focus()
            else:
                page = window(f"http://127.0.0.1:{PORT}/")
        if own and not os.path.exists(STICK):
            s = p.session
            on = s.get("state") in ("playing", "paused") and {"dry": False, **{k: s.get(k) for k in ("key", "name", "position", "duration", "paused")}}
            if on:
                keep_place(on, now())
            restart(lock, page=page.pid, mpv=mpv.pid, film=on or None, volume=p.volume)
        if own and time.time() - flushed > SYNC:
            flush(root)
            flushed = time.time()
            if flushed - started < 30 and mounted(BOOT):             # the desktop mounts it too: out of harm's way,
                subprocess.run(["udisksctl", "unmount", "-b", os.path.realpath(BOOT)], capture_output=True)    # the Pi starts from it
    if p.session.get("state") in ("playing", "paused"):
        p.ctl("stop")                                                # its place is kept
    left = [r for r in (box.fetcher.status() if box.fetcher else []) if r["state"] == "fetching"]
    p.dirty = True
    tvd.save()
    p._save_session()
    event("pc.stopped")
    for proc in (mpv, page):
        if proc.poll() is None:
            proc.terminate()
    mpv.wait(10)
    later = f" {len(left)} unfinished download{'s' if len(left) > 1 else ''} will go on next time." if left else ""
    if own:
        subprocess.run(["sync", "-f", root])
        os.chdir("/")
        busy = [d for d in (STICK, BOOT) if mounted(d)
                and subprocess.run(["udisksctl", "unmount", "-b", os.path.realpath(d)], stdout=subprocess.DEVNULL).returncode]
        say(("Saved, but something still uses the stick: close it before you unplug." if busy
             else "Saved. You can unplug the stick.") + later)
    os._exit(0)                                                      # tvd's threads are daemons; nothing left to do


def install():
    os.makedirs(DATA, exist_ok=True)
    shutil.copy(f"{HERE}/icon.svg", f"{DATA}/icon.svg")
    path = os.path.expanduser("~/.local/share/applications/pi-tv.desktop")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as f:
        f.write(f"[Desktop Entry]\nType=Application\nName=Pi TV\nComment=The TV's films, from the Pi or its USB stick\n"
                f'Exec=/usr/bin/python3 "{HERE}/pc.py"\nIcon={DATA}/icon.svg\nCategories=AudioVideo;Video;Player;\nStartupWMClass=pi-tv\n')
    unit = os.path.expanduser("~/.config/systemd/user/pi-tv.service")
    os.makedirs(os.path.dirname(unit), exist_ok=True)
    with open(unit, "w") as f:                   # no DISPLAY: the stick was in before anyone logged in
        f.write(f"[Unit]\nDescription=Pi TV, when its USB stick is plugged in\nConditionEnvironment=DISPLAY\n\n"
                f'[Service]\nExecStart=/usr/bin/python3 "{HERE}/pc.py"\n\n'
                f"[Install]\nWantedBy={out('systemd-escape', '-p', '--suffix=device', STICK)}\n")
    subprocess.run(["systemctl", "--user", "daemon-reload"])
    subprocess.run(["systemctl", "--user", "reenable", "pi-tv.service"], check=True)
    print(path, unit, sep="\n")


if __name__ == "__main__":
    install() if sys.argv[1:] == ["--install"] else main()
