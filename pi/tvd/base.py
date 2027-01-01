"""What everything else stands on: where things are, state files that survive a power cut, the log, the settings,
and `box`, where the running parts find each other. Imports nothing of ours."""
import json, os, subprocess, threading, time
from datetime import datetime, timezone


ROOT = os.environ.get("TV_ROOT", "/media/tv")
LIB = f"{ROOT}/library"
DISKS = f"{ROOT}/disks"                # plug-in disks, mounted read-only by disk-mount (udev)
FETCH = f"{ROOT}/fetch"
SUBS = f"{ROOT}/subs"
THUMBS = f"{ROOT}/thumbs"
STATE = f"{ROOT}/state"
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))     # /opt/tv: the page, sniff.js, disk-mount


class Box:
    """The running parts, for each other. main.assemble() fills it in; a part that isn't there is None."""
    catalog = None                 # Catalog
    fetcher = None                 # Fetcher; None without libtorrent, and for a moment at the start
    player = None                  # Player
    cec = None                     # Cec
    menu = None                    # TvMenu
    apps = None                    # Apps
    auto_off = None                # AutoOff
    sleep = None                   # Sleep; None on a computer
    mover = None                   # Mover
    hotspot = None                 # Hotspot
    screen = None                  # screen.tv_screen: the TV that's connected now; None on a computer, which has its own
    downloads_ready = threading.Event()      # the fetcher is there (or never will be)
    pc = False                     # on a computer, from the stick (pc.py): no remote, power, Wi-Fi switching
    port = 7676
    mpv_sock = os.environ.get("TV_MPV_SOCK", "/run/tv/mpv.sock")


class Live:
    """"Something changed": whoever shows the state waits here instead of asking again and again."""

    def __init__(self):
        self.n, self.cond = 0, threading.Condition()

    def changed(self):
        with self.cond:
            self.n += 1
            self.cond.notify_all()

    def wait(self, seen, timeout):
        """Until there's news since `seen`, or the timeout. Returns where the count is now."""
        with self.cond:
            self.cond.wait_for(lambda: self.n != seen, timeout)
            return self.n


box, live = Box(), Live()


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# Crash-proof (2026-10-22: the power went a minute after a save, and marks.json and
# idents.json came back as 11 KB / 52 KB of zeros: the rename had reached the stick, the
# data hadn't; tvd then died on them at every start and the remote was dead). Now every
# save is on the stick before it replaces the old file (fsync the file, then the folder),
# the previous version stays as .bak, and a file that can't be read is set aside in
# state/broken/ while the newest readable copy is used, so a bad file can't stop tvd.

def _fsync_dir(d):
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_durable(path, data, backup=True):
    """Write bytes so that after any crash or power cut the file is the old version or
    the new one, never a mix or zeros. backup: keep the previous version as .bak."""
    tmp = f"{path}.tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    if backup and os.path.exists(path):
        os.replace(path, f"{path}.bak")      # a crash between these two: .tmp and .bak are both whole
    os.replace(tmp, path)
    _fsync_dir(os.path.dirname(path) or ".")


def write_json(name, data):
    """Pretty, owned by tvd alone, crash-proof (write_durable)."""
    write_durable(f"{STATE}/{name}", (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode())


def read_json(name, default):
    """The newest readable copy: the file, else a whole .tmp (a crash mid-save), else .bak.
    A copy that won't parse is moved to state/broken/ and logged, never fatal."""
    path = f"{STATE}/{name}"
    for cand in (path, f"{path}.tmp", f"{path}.bak"):
        try:
            with open(cand, "rb") as f:
                raw = f.read()
            return json.loads(raw.decode("utf-8"))
        except FileNotFoundError:
            continue
        except (ValueError, UnicodeDecodeError):
            if cand.endswith(".tmp"):
                continue                         # an unfinished save: just not this one
            try:
                os.makedirs(f"{STATE}/broken", exist_ok=True)
                os.replace(cand, f"{STATE}/broken/{os.path.basename(cand)}.{int(time.time())}")
            except OSError:
                pass
            event("state.unreadable", file=os.path.basename(cand), size=len(raw), zeros=not raw.strip(b"\0"))
    return default


_log_lock = threading.Lock()


def event(name, **fields):
    line = json.dumps({"at": now(), "event": name, **fields}, ensure_ascii=False)
    with _log_lock, open(f"{STATE}/events.ndjson", "a") as f:
        f.write(line + "\n")
    live.changed()


DEFAULT_CONFIG = {
    "hwdec": True,                       # measured in first-light 2a, 2026-10-08
    "bind": ["127.0.0.1", "wlan0", "eth0", "zt*"],
    "cec": "auto",                       # or "/dev/cec1"
    "idle_standby_minutes": 60,          # black or paused, and nobody there: the TV to standby; 0 = never
    "upload_kbps": 10,                   # upload cap (kB/s): a little back to the swarm, no more
    "connections": 200,                  # peers at once, over all downloads
    "seed_ratio": 0,                     # stop seeding (keep the file) after this; 0 = as soon as it's done
    "stream_keep_hours": 6,              # a Play-only fetch is deleted this long after it's finished
    # Apps (2026-10-26): run in cage while open, mpv steps aside. VacuumTube = YouTube's TV app
    # with an ad blocker; pinned (v2.0.0, tested here: 1080p60, ~400 MB), updated on purpose.
    # Videos capped at 720p (the TV's own; less memory — 2026-10-26 a 1080p next-video load hung
    # the Pi): its app.asar is patched, see pi/CLAUDE.md "apps" (a scale factor drew a quarter screen).
    # Web (2026-10-27): WebApp (pi/webapp) on its home page — search, bookmarks, recent sites.
    "apps": {"youtube": {"name": "YouTube", "memory_mb": 700,
                         "cmd": ["/home/alarm/apps/vacuumtube-2.0.0/vacuumtube", "--ozone-platform=wayland"]},
             "web": {"name": "Web", "memory_mb": 700, "web": "webapp://home/",
                     "cmd": ["/home/alarm/apps/webapp/vacuumtube", "--ozone-platform=wayland", "--name=web"]}},
    "subtitle_langs": ["eng", "sqi"],    # OpenSubtitles 3-letter codes, preferred first
    "addons": {
        "catalog": "https://v3-cinemeta.strem.io",   # titles, meta, search
        # every catalog in these manifests becomes a Find row (like the laptop app)
        "catalogs": ["https://v3-cinemeta.strem.io/manifest.json",
                     "https://7a82163c306e-stremio-netflix-catalog-addon.baby-beamup.club/manifest.json"],
        "subtitles": "https://opensubtitles-v3.strem.io",   # keyless; the REST API needs a key
        # 4K stays in (down-ranked, not hidden); add a debrid key here for direct HTTPS links
        "streams": ["https://torrentio.strem.fun/qualityfilter=unknown,cam,scr,threed,480p"],
    },
}


def load_config():
    cfg = dict(DEFAULT_CONFIG)
    for k, v in read_json("config.json", {}).items():   # nested dicts gain new default keys
        cfg[k] = {**DEFAULT_CONFIG[k], **v} if isinstance(DEFAULT_CONFIG.get(k), dict) and isinstance(v, dict) else v
    write_json("config.json", cfg)       # materialize defaults so `cat` shows them
    return cfg


def run(*cmd, timeout=15):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r.stdout


def sudo(*args, stdin=None):
    """As root. A secret goes in by stdin: the command line ends up in the system's log."""
    return subprocess.run(["sudo", "-n", *args], input=stdin, capture_output=True, text=True, timeout=30)
