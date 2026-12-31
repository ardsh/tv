#!/usr/bin/env python3
"""tvd — the TV daemon. One file, stdlib only.

Verbs: find, fetch, play, remember (docs/pi/01-domain.md).

  mpv      persistent player, separate unit, driven over /run/tv/mpv.sock
  catalog  Cinemeta for titles, Stremio stream addons (Torrentio) for sources
  fetch    in-process libtorrent: sequential, chosen file only, fastresume
  state    plain JSON under /media/tv/state (see docs/pi/01-domain.md)
  remote   TV remote via HDMI-CEC -> kernel rc-cec -> evdev, read raw
  api      HTTP on enumerated interfaces, port 7676 (docs/pi/03-interfaces.md)

Everything tvd knows is in GET /status or a file under state/.
"""
import collections, fcntl, hashlib, html, json, math, os, re, shutil, signal, socket, string, struct, subprocess, sys, threading, time
import urllib.error, urllib.parse, urllib.request
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlparse

try:
    import libtorrent as lt          # ships inside Arch's libtorrent-rasterbar
except ImportError:                  # the box still plays its library without it
    lt = None

ROOT = os.environ.get("TV_ROOT", "/media/tv")
LIB = f"{ROOT}/library"
DISKS = f"{ROOT}/disks"                # plug-in disks, mounted read-only by disk-mount (udev)
FETCH = f"{ROOT}/fetch"
SUBS = f"{ROOT}/subs"
THUMBS = f"{ROOT}/thumbs"
STATE = f"{ROOT}/state"
DRM = "/sys/class/drm"
MPV_SOCK = os.environ.get("TV_MPV_SOCK", "/run/tv/mpv.sock")
HERE = os.path.dirname(os.path.abspath(__file__))
PORT = 7676
PC = False                             # run by pc.py on a computer: the page hides what only the Pi has
VIDEO_EXT = {".mkv", ".mp4", ".avi", ".m4v", ".mov", ".webm", ".ts", ".wmv"}
EPISODE_RE = re.compile(r"[Ss](\d{1,2})[ ._-]?[Ee](\d{1,3})")
FLUSH_EVERY = 30          # seconds between mark flushes while playing
RESUME_BACKOFF = 5        # resume this many seconds before the mark
FINISHED_FRACTION = 0.95  # stopping past this counts as finished
PLAYABLE_FRACTION = 0.05  # a fetch plays once this much of its start is contiguous...
PLAYABLE_CAP = 200 << 20  # ...or this many bytes, whichever is smaller
RESUME_SAVE_EVERY = 300   # seconds between fastresume writes per active torrent
AHEAD_LOW, AHEAD_OK = 10 * 60, 20 * 60   # seconds in hand of what's being watched: under the first the other
HELD_RATE = 16 << 10                     # downloads wait (at this speed: their peers stay), from the second they go on
STREAM_STALL = 300        # a waiting /stream gives up after this long without data


def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# ---------------------------------------------------------------- state files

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


DEFAULT_CONFIG = {
    "hwdec": True,                       # measured in first-light 2a, 2026-10-08
    "bind": ["127.0.0.1", "wlan0", "eth0", "zt*"],
    "cec": "auto",                       # or "/dev/cec1"
    "idle_standby_minutes": 0,           # 0 = never put the TV to standby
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


# ---------------------------------------------------------------- library

def natural(s):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def pretty_name(path):
    """'Enola.Holmes.3.2026.1080p.WEBRip...mkv' -> 'Enola Holmes 3 (2026)'."""
    stem = os.path.splitext(os.path.basename(path))[0]
    words = re.split(r"[ ._]+", stem)
    out, year = [], None
    for w in words:
        if re.fullmatch(r"(19|20)\d\d", w) and out:
            year = w
            break
        if re.fullmatch(r"(?i)\d{3,4}p|[Ss]\d+[Ee]\d+.*|web(rip|-?dl)?|bluray|hdtv|x26[45]|hevc", w):
            ep = EPISODE_RE.search(w)
            if ep:
                out.append(f"S{int(ep[1]):02d}E{int(ep[2]):02d}")
            break
        out.append(w)
    name = " ".join(out) or stem
    return f"{name} ({year})" if year else name


# Plug-in disks: each mounted filesystem under disks/ is a library of its own while it's
# there. Keys are file:@<disk>/<path on the disk>, so marks and subtitles find their way
# back when the disk does. Read-only, so it's scanned once per plug-in (in the background:
# a big disk takes a while) and never written to.
DISK_SKIP_DIRS = {"System Volume Information", "lost+found", "proc", "sys", "dev", "usr", "lib", "lib64",
                  "bin", "sbin", "etc", "var", "run", "snap", "node_modules", "AppData", "Windows",
                  "Program Files", "Program Files (x86)", "ventoy", "intermediates", "site-packages", "__pycache__"}
DISK_MIN_SIZE = 20 << 20               # clips, samples and thumbnails aren't something to put on


class Disks:
    def __init__(self):
        self.lock = threading.Lock()
        self.scans = {}                # disk name -> {"dev", "items", "scanning", "model", ...}
        self.abort = set()             # disks whose scan must stop now (Eject)

    def mounted(self):
        try:
            names = sorted(os.listdir(DISKS))
        except FileNotFoundError:
            return {}
        out = {}
        for n in names:
            mp = os.path.join(DISKS, n)
            if os.path.ismount(mp):
                out[n] = os.stat(mp).st_dev
        return out

    def poll(self):
        """Notice disks coming and going; scan a new one in the background."""
        now_m = self.mounted()
        with self.lock:
            for n in list(self.scans):
                if now_m.get(n) != self.scans[n]["dev"]:
                    self.scans.pop(n)
                    self.abort.discard(n)
                    event("disk.removed", disk=n)
            new = [n for n in now_m if n not in self.scans]
            for n in new:
                self.scans[n] = {"dev": now_m[n], "items": [], "scanning": True, "model": disk_model(now_m[n]),
                                 "drive": disk_drive(now_m[n])}
        for n in new:
            threading.Thread(target=self._scan, args=(n, now_m[n]), daemon=True, name=f"disk-{n}").start()

    def _scan(self, name, dev):
        base = os.path.join(DISKS, name)
        items, t0 = [], time.monotonic()
        try:
            for d, dirs, files in os.walk(base):
                if name in self.abort:
                    raise InterruptedError("ejecting")       # let go of the drive at once
                dirs[:] = sorted(x for x in dirs if not x.startswith((".", "$")) and x not in DISK_SKIP_DIRS)
                for fn in files:
                    if fn.startswith(".") or os.path.splitext(fn)[1].lower() not in VIDEO_EXT:
                        continue                   # '._film.mkv' is macOS metadata, not a film
                    full = os.path.join(d, fn)
                    try:
                        size = os.path.getsize(full)
                    except OSError:
                        continue
                    if size < DISK_MIN_SIZE:
                        continue
                    rel = f"@{name}/" + os.path.relpath(full, base)
                    items.append({"key": f"file:{rel}", "name": pretty_name(fn), "folder": os.path.dirname(rel),
                                  "size": size, "disk": name})
        except InterruptedError:
            pass
        except OSError as e:                       # pulled out mid-scan
            event("disk.scan_failed", disk=name, error=str(e))
        try:
            st = os.statvfs(base)
            space = {"total": st.f_blocks * st.f_frsize, "free": st.f_bavail * st.f_frsize}
        except OSError:
            space = {}
        with self.lock:
            sc = self.scans.get(name)
            if sc and sc["dev"] == dev:
                sc.update(items=items, scanning=False, **space)
        event("disk.added", disk=name, videos=len(items), seconds=round(time.monotonic() - t0, 1))

    def items(self):
        with self.lock:
            return [i for sc in self.scans.values() for i in sc["items"]]

    def view(self):
        with self.lock:
            return [{"name": n, "model": sc["model"], "scanning": sc["scanning"], "videos": len(sc["items"]),
                     "total": sc.get("total"), "free": sc.get("free"), "drive": sc.get("drive"),
                     "same_drive": sorted(m for m, o in self.scans.items() if o.get("drive") and o.get("drive") == sc.get("drive"))}
                    for n, sc in sorted(self.scans.items())]

    def let_go(self, names, wait=15):
        """Stop scanning these disks and wait until no scan holds them (before an unmount)."""
        with self.lock:
            self.abort.update(names)
        t0 = time.time()
        while time.time() - t0 < wait:
            with self.lock:
                if not any(self.scans.get(n, {}).get("scanning") for n in names):
                    return True
            time.sleep(0.2)
        return False

    def free(self, name):
        try:
            st = os.statvfs(os.path.join(DISKS, name))
            return st.f_bavail * st.f_frsize
        except OSError:
            return 0

    def changed(self, name, add=None, remove=None):
        """A file was written to or deleted from a disk: keep its list and free space current."""
        with self.lock:
            sc = self.scans.get(name)
            if not sc:
                return
            if remove:
                sc["items"] = [i for i in sc["items"] if i["key"] != remove]
            if add:
                sc["items"] = [i for i in sc["items"] if i["key"] != add["key"]] + [add]
            sc["free"] = self.free(name)

    def item_for(self, name, full):
        rel = f"@{name}/" + os.path.relpath(full, os.path.join(DISKS, name))
        return {"key": f"file:{rel}", "name": pretty_name(full), "folder": os.path.dirname(rel),
                "size": os.path.getsize(full), "disk": name}

    def loop(self):
        while True:
            try:
                self.poll()
            except Exception as e:
                event("disk.poll_failed", error=str(e))
            time.sleep(3)


def disk_model(dev):
    """'Samsung PSSD T7' for the disk a mounted filesystem (st_dev) sits on, '' if unknown."""
    try:
        part = os.path.realpath(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}")
        bits = []
        for f in ("vendor", "model"):
            with open(os.path.join(os.path.dirname(part), "device", f)) as fh:
                bits.append(fh.read().strip())
        return " ".join(b for b in bits if b and b.upper() != "ATA")
    except OSError:
        return ""


def disk_drive(dev):
    """'sdb' for a filesystem (st_dev) on /dev/sdb2: the physical drive, for Eject."""
    try:
        part = os.path.realpath(f"/sys/dev/block/{os.major(dev)}:{os.minor(dev)}")
        parent = os.path.basename(os.path.dirname(part))
        return parent if parent != "block" else os.path.basename(part)
    except OSError:
        return None


DISK = Disks()


def disk_of(key):
    """'T7' for 'file:@T7/Films/x.mkv', None for the Pi's own library."""
    return key[6:].split("/", 1)[0] if key.startswith("file:@") else None


def library():
    """Every video under library/, keyed file:<relative path>, then every plugged-in
    disk's (file:@<disk>/<path>)."""
    items = []
    for d, _, files in os.walk(LIB):
        for fn in files:
            if os.path.splitext(fn)[1].lower() in VIDEO_EXT:
                full = os.path.join(d, fn)
                rel = os.path.relpath(full, LIB)
                items.append({"key": f"file:{rel}", "name": pretty_name(fn),
                              "folder": os.path.dirname(rel) or ".",
                              "size": os.path.getsize(full)})
    have = {i["key"] for i in items}
    for v in (FETCHER.views() if FETCHER else []):
        key = f"file:{v['dest']}"
        if key not in have and v.get("keep") and v.get("state") == "fetching":
            items.append({"key": key, "name": pretty_name(v["dest"]),
                          "folder": os.path.dirname(v["dest"]) or ".", "size": v.get("size") or 0,
                          "fetching": v["hash"]})
    items += DISK.items()
    items.sort(key=lambda i: natural(i["key"]))
    return items


def resolve(key):
    """Item key -> absolute path, confined to the library (rule 6)."""
    if not key.startswith("file:"):
        raise ValueError(f"unknown key scheme: {key}")
    rel, base = key[5:], LIB
    if rel.startswith("@"):                    # a plug-in disk: only while it's mounted
        name, _, rel = rel[1:].partition("/")
        base = os.path.join(DISKS, name)
        if "/" in name or name in ("", ".", "..") or not os.path.ismount(base):
            raise FileNotFoundError(key)
    path = os.path.realpath(os.path.join(base, rel))
    if not path.startswith(os.path.realpath(base) + os.sep) or not os.path.isfile(path):
        raise FileNotFoundError(key)
    return path


# ---------------------------------------------------------------- links: a page with a video in it
# A pasted link that isn't a video file and that yt-dlp can't read (2026-10-21: a streaming
# site's /watch page) is opened in headless Chromium (sniff.js) until it asks for its video
# stream; mpv then plays that through /relay/, which sends the page's Referer/Origin and
# peels off the fake image header some hosts wrap video pieces in. Nothing is decrypted:
# DRM-protected video just isn't found.
MEDIA_URL_RE = re.compile(r"(?i)\.(m3u8|mpd|mp4|m4v|mkv|webm|mov|ts|mp3|m4a)(\?|#|$)")
YTDL_HOSTS_RE = re.compile(r"(?i)^https?://([^/]*\.)?(youtube\.com|youtu\.be|twitch\.tv|vimeo\.com|dailymotion\.com|"
                           r"soundcloud\.com|archive\.org|reddit\.com|x\.com|twitter\.com|instagram\.com|tiktok\.com)/")
LINKS = {}                              # page url -> {"how": "direct"|"relay", "rid", "media", "at"}
RELAYS = {}                             # relay id -> {"headers": {...}, "page": url}
LINK_TTL = 3 * 3600                     # stream addresses expire: look again after this


def link_how(url):
    """What mpv should open for a pasted link, if already known (None = has to be found)."""
    if MEDIA_URL_RE.search(urlparse(url).path) or YTDL_HOSTS_RE.match(url):
        return url
    k = LINKS.get(url)
    if not k or time.time() - k["at"] > k.get("ttl", LINK_TTL):
        return None
    if k["how"] == "file":                # a whole file: mpv itself, with the page's Referer (it can seek)
        return k["media"]
    return url if k["how"] == "direct" else f"http://127.0.0.1:{PORT}/relay/{k['rid']}/pl/0.m3u8?u={quote(k['media'], safe='')}"


def find_link(url, before_browser=None):
    """Work out how to play a page (slow: seconds to a minute). yt-dlp first (a file-sharing
    site's page: the address in the page instead); else the browser."""
    site, _ = file_host(url)
    if site:
        try:
            found = page_media(url)
        except (OSError, ValueError, KeyError):
            found = None
        if found:
            LINKS[url] = {"how": "file", **found, "at": time.time()}
            event("link.found", page=url, media=found["media"][:200], host=urlparse(found["media"]).netloc, via="page")
            return
    try:
        if site:
            raise OSError("yt-dlp doesn't know it")
        r = subprocess.run([shutil.which("yt-dlp") or "/usr/local/bin/yt-dlp", "--simulate", "--quiet", "--no-warnings", "--no-playlist",
                            "--socket-timeout", "10", url], capture_output=True, text=True, timeout=40)
        if r.returncode == 0:
            LINKS[url] = {"how": "direct", "at": time.time()}
            return
    except (OSError, subprocess.TimeoutExpired):
        pass
    if before_browser:
        before_browser()
    if mem_available_mb() < SNIFF_MIN_MB:
        raise LookupError("not enough free memory for the browser right now — stop what's playing and try again")
    env = {**os.environ, "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{os.getuid()}/bus",
           "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}
    # Its own scope with a hard cap and no swap (2026-10-21: an uncapped run filled RAM and
    # zram and took the box down); sniff.js keeps Chromium inside it. tvd also watches the
    # whole board's free memory and stops the scope before the board itself runs short.
    unit = f"tv-sniff-{os.getpid()}-{int(time.time())}"
    cmd = ["systemd-run", "--user", "--scope", "--quiet", f"--unit={unit}", "--collect",
           "-p", f"MemoryMax={SNIFF_CAP_MB}M", "-p", "MemorySwapMax=0", "-p", "CPUWeight=20",
           "/usr/local/bin/deno", "run", "-A", "--quiet", os.path.join(HERE, "sniff.js"), url, "45"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    t0, killed = time.time(), None
    while proc.poll() is None:
        time.sleep(0.5)
        low = mem_available_mb() < SNIFF_ABORT_MB
        if low or time.time() - t0 > 100:
            killed = "the board ran low on memory" if low else "the page took too long"
            subprocess.run(["systemctl", "--user", "kill", "-s", "KILL", f"{unit}.scope"], env=env, capture_output=True, timeout=10)
            proc.kill()
            break
    out, err = proc.communicate(timeout=10)
    shutil.rmtree(f"{STATE}/sniff", ignore_errors=True)     # its scratch, also after a kill
    if killed:
        event("link.aborted", page=url, why=killed, mem_mb=mem_available_mb())
        raise LookupError(f"stopped looking: {killed}")
    lines = [ln for ln in out.splitlines() if ln.startswith("{")]
    found = json.loads(lines[-1]) if lines else {"error": (err or "the browser failed").strip()[-200:]}
    if found.get("error"):
        raise LookupError(found["error"])
    if not re.search(r"(?i)\.(m3u8|mpd)(\?|#|$)", found["media"]):    # a whole file: the relay holds pieces, not films
        LINKS[url] = {"how": "file", "media": found["media"], "headers": found.get("headers") or {}, "at": time.time(),
                      **({"ttl": 3600} if site else {})}    # file hosts sign their addresses for a while (bunkr: ~2 h)
        event("link.found", page=url, media=found["media"][:200], host=urlparse(found["media"]).netloc)
        return
    rid = hashlib.sha1(f"{url}{time.time()}{os.urandom(8)}".encode()).hexdigest()[:20]
    RELAYS[rid] = {"headers": found.get("headers") or {}, "page": url}
    LINKS[url] = {"how": "relay", "rid": rid, "media": found["media"], "at": time.time()}
    event("link.found", page=url, media=found["media"][:200], host=urlparse(found["media"]).netloc)


# A streaming site's page needs ~450-550 MB in Chromium (measured 2026-10-21): the browser gets
# a hard cap (no swap), needs this much free to start, and is killed if the board runs low.
SNIFF_CAP_MB, SNIFF_MIN_MB, SNIFF_ABORT_MB = 480, 380, 150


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


def relay_fetch(rid, url):
    """GET url as the page did (its Referer/Origin/User-Agent). -> (bytes, content type)."""
    rel = RELAYS.get(rid)
    if not rel or not re.match(r"https?://", url):
        raise FileNotFoundError("unknown relay")
    hdrs = {"User-Agent": "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36",
            **rel["headers"]}
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read(64 << 20), r.headers.get("Content-Type") or ""


def relay_playlist(rid, base, text):
    """Point every address in an HLS playlist back through the relay."""
    fmp4 = "#EXT-X-MAP" in text
    out, n, nxt_is_pl = [], 0, False

    def via(uri, kind):
        nonlocal n
        n += 1
        absu = urllib.parse.urljoin(base, uri.strip())
        ext = {"pl": "m3u8", "seg": "m4s" if fmp4 else "ts", "key": "key", "map": "mp4"}[kind]
        return f"/relay/{rid}/{kind}/{n}.{ext}?u={quote(absu, safe='')}"
    for line in text.splitlines():
        if line.startswith("#"):
            nxt_is_pl = nxt_is_pl or line.startswith("#EXT-X-STREAM-INF")
            kind = "key" if line.startswith(("#EXT-X-KEY", "#EXT-X-SESSION-KEY")) else "map" if line.startswith("#EXT-X-MAP") \
                else "pl" if line.startswith(("#EXT-X-MEDIA", "#EXT-X-I-FRAME-STREAM-INF")) else None
            if kind:
                line = re.sub(r'URI="([^"]+)"', lambda m: f'URI="{via(m[1], kind)}"', line)
            out.append(line)
        elif line.strip():
            out.append(via(line, "pl" if nxt_is_pl or ".m3u8" in line else "seg"))
            nxt_is_pl = False
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def undisguise(data):
    """Video pieces some hosts dress up as images: a tiny PNG/JPEG/GIF header glued in front
    of the real MPEG-TS (or fMP4). Cut everything before the video starts."""
    if data[:1] == b"\x47" or data[4:8] in (b"ftyp", b"moof", b"styp", b"sidx"):
        return data
    head = data[: 1 << 16]
    for off in range(len(head)):
        if head[off] == 0x47 and all(off + 188 * k < len(data) and data[off + 188 * k] == 0x47 for k in range(1, 6)):
            return data[off:]
    for box in (b"ftyp", b"styp", b"moof"):
        i = head.find(box)
        if i >= 4:
            return data[i - 4:]
    return data


# File-sharing sites (2026-10-23: bunkr, filester): a file's page names one file, an album's
# page lists file pages. An album plays as a playlist of its videos (ALBUMS, kept in
# state/albums.json so a resumed one still knows what's next); a file's address is read
# from its page when it's there (cheap), else the browser finds it like any page's video.
FILE_HOSTS = {   # name: (host, a file page's path, a link to one in a page)
    # NAME_BEFORE: the site writes a file's name and picture before its link (bunkr: the
    # link closes each item's box, 2026-10-23 — after it comes the next file's name)
    "bunkr": (re.compile(r"(?i)^https?://([^/]*\.)?bunkr+[a-z0-9-]*\.[a-z]{2,}/"), re.compile(r"^/(f|v)/[^/]+/?$"),
              re.compile(r'href="((?:https?://[^"/]+)?/(?:f|v)/[\w.-]+)"')),     # not the page script's '/f/' + file.slug
    # filester (.me, .gg): /d/<slug> a file, /f/<id> a folder — read by filester_folder (2026-11-21)
    "filester": (re.compile(r"(?i)^https?://([^/]*\.)?filester\.[a-z]{2,}/"), re.compile(r"^/d/[^/]+/?$"),
                 re.compile(r"""(?:href="|location\.href=')((?:https?://[^"'/]+)?/d/[\w.-]+)""")),
}
NAME_BEFORE = {"bunkr"}
VIDEO_EXTS = ("mp4", "mkv", "webm", "mov", "m4v", "avi", "ts", "wmv", "flv", "mpg", "mpeg", "3gp")
NAME_RE = re.compile(r">\s*([^<>]{1,200}?\.([A-Za-z0-9]{2,4}))\s*<")
BROWSER_UA = "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36"
ALBUMS = None                           # album page -> {"at", "items": [{"url", "name", "thumb"}], "title", "v"}
ALBUM_V = 3                             # how album_files reads a page; an album saved by an older one is read again


def file_host(url):
    """(site, is a single file's page) for a file-sharing site's link, else (None, False)."""
    if MEDIA_URL_RE.search(urlparse(url).path):
        return None, False                  # the video file itself, not a page
    for site, (host, file_path, _) in FILE_HOSTS.items():
        if host.match(url):
            return site, bool(file_path.match(urlparse(url).path))
    return None, False


BUNKR_MIRROR = "bunkr.cr"                # same paths on every bunkr domain; bunkrr.su's certificate
                                         # chain is incomplete (2026-10-23), which browsers repair and Python doesn't


def fetch_page(url):
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA, "Accept": "text/html,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read(4 << 20).decode("utf-8", "replace"), r.geturl()
    except urllib.error.URLError as e:
        u = urlparse(url)
        if file_host(url)[0] != "bunkr" or u.netloc == BUNKR_MIRROR or "CERTIFICATE" not in str(e):
            raise
        return fetch_page(u._replace(netloc=BUNKR_MIRROR).geturl())


def filester_folder(url):
    """A filester folder (/f/<id>; 2026-11-21 its links had become this, and "no videos in it"):
    each file is a <div class="file-item" data-type="videos" data-name="…" onclick="…'/d/<slug>'">
    with a /t/ thumbnail — no links. Long folders come in pages: its own "Load all" button
    (data-total) fetches ?page=2…N, and so do we (at most 40)."""
    page, final = fetch_page(url)
    m = re.search(r'id="loadAllPagesBtn"[^>]*?data-total="(\d+)"', page) or re.search(r'data-total="(\d+)"[^>]*?id="loadAllPagesBtn"', page)
    pages = [page] + [fetch_page(f"{final.split('?')[0]}?page={n}")[0] for n in range(2, min(int(m[1]) if m else 1, 40) + 1)]
    out, seen = [], set()
    for p in pages:
        for chunk in p.split('<div class="file-item"')[1:]:
            d = re.search(r"location\.href='(/d/[\w.-]+)'", chunk)
            if not d:
                continue
            u = urllib.parse.urljoin(final, d[1])
            name = re.search(r'data-name="([^"]*)"', chunk)
            name = html.unescape(name[1]).strip() if name else d[1].rsplit("/", 1)[-1]
            kind = re.search(r'data-type="([^"]*)"', chunk)
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if u in seen or (kind[1] != "videos" if kind else ext and ext not in VIDEO_EXTS):
                continue
            seen.add(u)
            img = re.search(r'<img\b[^>]*?\ssrc="([^"]+)"', chunk)
            out.append({"url": u, "name": name, "thumb": urllib.parse.urljoin(final, html.unescape(img[1])) if img else None})
    t = re.search(r'<meta\b[^>]*property="og:title"[^>]*content="([^"]+)"', page) or re.search(r"<title>([^<]+)</title>", page)
    title = re.sub(r"\s*[|·–-]\s*Filester\b.*$", "", html.unescape(t[1]).strip(), flags=re.I) if t else ""
    return out, title or urlparse(final).path.rstrip("/").rsplit("/", 1)[-1]


def album_files(url):
    """The videos an album page lists, in its order: [{"url", "name", "thumb"}], and the album's
    title. A file whose name says it's a picture or an archive is left out; one without a name is kept."""
    site, _ = file_host(url)
    if site == "filester":
        return filester_folder(url)
    page, final = fetch_page(url)
    links = list(FILE_HOSTS[site][2].finditer(page))
    out, seen = [], set()
    for i, m in enumerate(links):
        u = urllib.parse.urljoin(final, html.unescape(m[1]))
        if u in seen:
            continue
        seen.add(u)
        if site in NAME_BEFORE:                 # from the last link (or 3000 chars) up to this one; the nearest wins
            chunk = page[max(links[i - 1].end() if i else 0, m.start() - 3000): m.start()]
            n = ([None] + list(NAME_RE.finditer(chunk)))[-1]
            img = ([None] + list(re.finditer(r'<img\b[^>]*?\ssrc="(https?://[^"]+)"', chunk)))[-1]
        else:
            chunk = page[m.end(): links[i + 1].start() if i + 1 < len(links) else m.end() + 3000]
            n = NAME_RE.search(chunk)
            img = re.search(r'<img\b[^>]*?\ssrc="(https?://[^"]+)"', chunk)
        if n and n[2].lower() not in VIDEO_EXTS:
            continue
        out.append({"url": u, "name": html.unescape(n[1]).strip() if n else urlparse(u).path.rstrip("/").rsplit("/", 1)[-1],
                    "thumb": html.unescape(img[1]) if img else None})
    t = re.search(r'<meta\b[^>]*property="og:title"[^>]*content="([^"]+)"', page) or re.search(r"<title>([^<]+)</title>", page)
    title = re.sub(r"\s*[|·–-]\s*(Bunkr|Filester)\b.*$", "", html.unescape(t[1]).strip(), flags=re.I) if t else ""
    return out, title or urlparse(final).path.rstrip("/").rsplit("/", 1)[-1]


def albums():
    global ALBUMS
    if ALBUMS is None:
        ALBUMS = read_json("albums.json", {})
    return ALBUMS


def remember_album(url, items, title=None, at=None):
    a = albums()
    a[url] = {"at": at or now(), "items": items, "title": title or (a.get(url) or {}).get("title"), "v": ALBUM_V}
    for old in sorted(a, key=lambda k: a[k]["at"])[:-30]:      # the last 30 albums
        a.pop(old)
    write_json("albums.json", a)


def album_url_of(url):
    """The album page a file page was played from (the newest that lists it), else None."""
    for page, al in sorted(albums().items(), key=lambda kv: kv[1]["at"], reverse=True):
        if any(it["url"] == url for it in al["items"]):
            return page
    return None


def album_of(url):
    """The album (its items) a file page was played from, else []."""
    page = album_url_of(url)
    return albums()[page]["items"] if page else []


def filester_media(url):
    """filester's own player asks POST /v2/api/public/view {file_slug} for a 30-minute token,
    then plays <server>/v2/<file>?token=… (file_dl.js, 2026-10-23); so do we."""
    u = urlparse(url)
    slug = u.path.rstrip("/").rsplit("/", 1)[-1]
    req = urllib.request.Request(f"{u.scheme}://{u.netloc}/v2/api/public/view", data=json.dumps({"file_slug": slug}).encode(),
                                 headers={"User-Agent": BROWSER_UA, "Content-Type": "application/json", "Referer": url})
    with urllib.request.urlopen(req, timeout=20) as r:
        d = json.load(r)
    if not d.get("token") or not d.get("file"):
        return None
    base = d.get("server") or "https://cn1.filester.me"
    return {"media": f"{base}/v2/{d['file']}?token={quote(d['token'], safe='')}",
            "headers": {"Referer": url, "User-Agent": BROWSER_UA}, "ttl": max(60, (d.get("expires_in") or 1800) - 120)}


def bunkr_media(url):
    """bunkr's file page names its video (`var jsCDN = "…/storage/media/<uuid>.mp4"`) and the
    signing service (`var signUrl`); its own player asks signUrl?path=<path> for {token, ex}
    and adds both to the address (2026-10-23). Two small requests: no browser (~260 MB, 14 s)."""
    page, final = fetch_page(url)
    v = {k: json.loads(f'"{m}"') for k, m in re.findall(r'var\s+(jsCDN|signUrl|jsType)\s*=\s*"((?:[^"\\]|\\.)*)"', page)}
    if not v.get("jsCDN") or not v.get("jsType", "video/").startswith("video/"):
        return None
    media = urlparse(v["jsCDN"])
    hdrs = {"User-Agent": BROWSER_UA, "Referer": final}
    if v.get("signUrl"):
        req = urllib.request.Request(f"{v['signUrl']}?path={quote(unquote(media.path), safe='')}", headers=hdrs)
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.load(r)
        q = urllib.parse.parse_qs(media.query)
        q.update(token=[str(d["token"])], ex=[str(d["ex"])])
        media = media._replace(query=urllib.parse.urlencode(q, doseq=True))
        ttl = max(60, min(3600, int(d["ex"]) - int(time.time()) - 300))
    else:
        ttl = 3600
    return {"media": media.geturl(), "headers": {"Referer": final, "User-Agent": BROWSER_UA}, "ttl": ttl}


def page_media(url):
    """A file page's video address, if the page itself says it (a <video>/<source>, og:video,
    or a link to a video file), checked by asking the host for its first byte."""
    site = file_host(url)[0]
    if site == "filester":
        return filester_media(url)
    if site == "bunkr":
        found = bunkr_media(url)
        if found:
            return found
    page, final = fetch_page(url)
    found = re.findall(r'<(?:video|source)\b[^>]*?\ssrc="([^"]+)"', page)
    for tag in re.findall(r"<meta\b[^>]*>", page):
        if re.search(r'(?:property|name)="og:video(?::url|:secure_url)?"', tag):
            found += re.findall(r'content="([^"]+)"', tag)
    found += [m[0] for m in re.finditer(r'["\'](https?://[^"\'\s<>]+?\.(?:%s)(?:\?[^"\'\s<>]*)?)["\']' % "|".join(VIDEO_EXTS), page)]
    for u in dict.fromkeys(urllib.parse.urljoin(final, html.unescape(x)) for x in found):
        if not u.startswith("http"):
            continue
        req = urllib.request.Request(u, headers={"User-Agent": BROWSER_UA, "Referer": final, "Range": "bytes=0-0"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                ctype = r.headers.get("Content-Type") or ""
                if ctype.startswith("video/") or (ctype.startswith(("application/octet-stream", "binary/"))
                                                  and urlparse(r.geturl()).path.lower().endswith(VIDEO_EXTS)):
                    return {"media": r.geturl(), "headers": {"Referer": final, "User-Agent": BROWSER_UA}}
        except (OSError, ValueError):
            continue
    return None


def locate(key):
    """Item key -> what mpv opens. A library file, else a live fetch (through our
    own /stream, which waits for pieces instead of handing mpv zeros), else a URL."""
    if key.startswith("url:"):
        return link_how(key[4:]) or key[4:]
    try:
        return resolve(key)
    except FileNotFoundError:
        if FETCHER and FETCHER.by_key(key):
            return f"http://127.0.0.1:{PORT}/stream/{quote(key, safe='')}?wait=1"
        raise


def item_name(key, fallback=None):
    if key.startswith("url:"):
        return next((it["name"] for it in album_of(key[4:]) if it["url"] == key[4:]), None) or fallback or key[4:]
    return pretty_name(key[5:])


def show_episodes(key):
    """Every episode of key's show we hold, in (season, episode) order — the show as
    show_dir groups it, so a disk's episodes in different folders are still one run.
    [] for anything that isn't an episode."""
    d = show_dir(key) if key.startswith("file:") else None
    if not d:
        return []
    eps = []
    for i in library():
        if show_dir(i["key"]) == d:
            ep = EPISODE_RE.search(os.path.basename(i["key"]))
            eps.append(((int(ep[1]), int(ep[2])), natural(i["key"]), i["key"]))
    return [k for *_, k in sorted(eps)]


FILM_FOLDERS = {"Movies"}               # where Downloads put films: unrelated, so never a playlist


def playlist(key):
    """What key plays in the middle of: its show's episodes in order, else (2026-10-21)
    every video in its folder by path, a folder of lessons or clips being a playlist.
    [] for a film on its own, or one in the Pi's own films folder."""
    if key.startswith("url:"):              # a file from an album: the album's videos (2026-10-23)
        items = ["url:" + it["url"] for it in album_of(key[4:])]
        return items if len(items) > 1 else []
    eps = show_episodes(key)
    if eps or not key.startswith("file:"):
        return eps
    folder = os.path.dirname(key[5:])
    if not folder or folder in FILM_FOLDERS:
        return []
    keys = sorted((i["key"] for i in library() if not i.get("fetching")
                   and os.path.dirname(i["key"][5:]) == folder and not show_dir(i["key"])), key=natural)
    return keys if len(keys) > 1 else []


def following_episodes(key):
    """Queue = what comes after key in its playlist (show or folder)."""
    eps = playlist(key)
    return eps[eps.index(key) + 1:] if key in eps else []


# ---------------------------------------------------------------- mpv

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
                s.connect(MPV_SOCK)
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


# ---------------------------------------------------------------- the player

class Player:
    """play + remember. Owns session.json and marks.json."""

    def __init__(self, cec):
        self.cec = cec
        self.lock = threading.RLock()
        self.marks = read_json("marks.json", {})
        self.hidden = read_json("continue-hidden.json", {})   # key -> its updatedAt when taken off Continue
        self.session = read_json("session.json", {"state": "stopped"})
        self.volume = self.session.pop("volume", 100)   # survives mpv restarts
        self.last_flush = 0
        self.dirty = False
        self.loading = None            # key being loaded; suppresses stale end-file
        self.mpv = Mpv(self.on_mpv)
        self.mpv.start()
        threading.Thread(target=self._ticker, daemon=True, name="ticker").start()

    # -- verbs

    def play(self, key, why="request", start=None, wake=True, name=None, paused=False):
        if APPS and APPS.active:              # something to watch: the app steps behind Pi TV
            if why.startswith("recover"):     # ...but not for a reload nobody asked for
                return {"ok": False, "error": f"{APPS.active} has the screen"}
            APPS.leave(f"something to play ({why})", film=False)
        f = None
        if FETCHER and key.startswith("file:"):
            try:
                resolve(key)
            except FileNotFoundError:
                f = FETCHER.by_key(key)
        if f and FETCHER.records[f["hash"]].get("paused"):
            FETCHER.pause(f["hash"], False, f"playing it ({why})")
        if f and not FETCHER.live(f).get("playable"):
            FETCHER.autoplay(f["hash"], wake, why, key=key)    # starts by itself at ~5 %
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
                start = 0
                pos, dur = mark.get("position", 0), mark.get("duration") or 0
                if not mark.get("finished") and pos > 30 and (not dur or pos < dur - 60):
                    start = max(0, pos - RESUME_BACKOFF)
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

    def ctl(self, cmd, value=None):
        m = self.mpv
        if cmd == "pause":
            v = {"toggle": None, None: None, True: True, False: False, "true": True, "false": False}.get(value, None)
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

    def _attach_subs(self, key):
        """On every file load. In order:
        1. this item's own choice (track or off, timing) comes back;
        2. else an episode inherits the show's last choice (language, or off);
        3. else the newest downloaded subtitle is on;
        4. else, with no track in the preferred language, the best match is
           downloaded and switched on (cfg auto_subs, default on).
        Then an episode's next one gets its subtitles fetched ahead of time."""
        m = self.mpv
        mark = self.marks.get(key) or {}
        pick, delay = mark.get("sub"), mark.get("sub_delay")
        inherited = self._inherited_subs(key) if pick is None else None
        files = sorted(subs_for(key), key=os.path.getmtime)
        tracks = [t for t in (m.get("track-list", []) or []) if t.get("type") == "sub"]
        langs = CATALOG.cfg.get("subtitle_langs", ["eng"]) if CATALOG else ["eng"]
        want_file, want_lang = None, None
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
            want_file = files[-1]
        try:
            for path in files:
                lang = sub_file_lang(path)
                name = os.path.splitext(os.path.basename(path))[0][len(lang) + 1:]   # an id, or a name a person gave it
                try:
                    m.cmd("sub-add", path, "select" if path == want_file else "auto",
                          name if re.search("[a-z]", name) else f"{LANG_NAMES.get(lang, lang)} (downloaded)", lang)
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
        auto = CATALOG and CATALOG.cfg.get("auto_subs", True) and key.startswith("file:")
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
            for code in [lang] + [c for c in CATALOG.cfg.get("subtitle_langs", []) if not same_lang(c, lang)]:
                r = find_subs(key, CATALOG.cfg, code, save=False, player=self)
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
                self.mpv.cmd("show-text", f"{name} subtitles on" + (f" · {best['match']}" if best.get("match") else ""), 3000)
        except Exception as e:  # noqa: BLE001 — best-effort, logged; the menu can still search
            event("subs.auto_failed", key=key, lang=lang, ahead=ahead, error=str(e))
            if not ahead and self.session.get("key") == key:
                self.mpv.cmd("show-text", f"No {name} subtitles found", 2500)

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
        lines.append("5 menu  ·  7 Browse  ·  8 Search  ·  9 YouTube")
        return "\n".join(lines)

    def _idle_hint(self, ms=20000):
        """The black screen at the start, or after something ends: say what the remote can do from here."""
        def show():
            time.sleep(1.5)
            cec = getattr(self, "cec", None)
            if self.session.get("state") in ("playing", "paused") or not cec or (cec.menu and cec.menu.is_open):
                return
            cec._osd("▲ ▼ menu    ▶ Browse    ◀ Search    1–8 Continue watching    9 YouTube    OK resume", ms)
        threading.Thread(target=show, daemon=True, name="idle-hint").start()

    def _play_page(self, key, why, start, wake, name, paused):
        url = key[4:]
        host = urlparse(url).netloc
        site, one_file = file_host(url)
        if site and not one_file:              # an album: its videos, as a playlist
            try:
                self.mpv.cmd("show-text", f"Opening the album on {host}…", 20000)
            except Exception:  # noqa: BLE001
                pass
            try:
                items, title = album_files(url)
            except (OSError, ValueError) as e:
                items, err = [], f"couldn't open it: {e}"
            else:
                err = "no videos in it" if not items else None
            if err:
                self.link_error = {"url": url, "error": err, "at": now()}
                event("link.failed", page=url, error=err)
                try:
                    self.mpv.cmd("show-text", f"Album on {host}: {err}", 6000)
                except Exception:  # noqa: BLE001
                    pass
                return
            remember_album(url, items, title)
            event("link.album", page=url, videos=len(items), title=title)
            first = "url:" + items[0]["url"]
            r = self.play(first, why=f"{why} (album, {len(items)} videos)", wake=wake, name=items[0]["name"])
            if not r.get("queued"):
                self.cec._osd(f"Album · {len(items)} videos\n{items[0]['name']}", 3000)
            return
        def make_room():                       # only for the browser: the rest is a few small requests
            if mem_available_mb() < SNIFF_CAP_MB + SNIFF_ABORT_MB and self.session.get("state") in ("playing", "paused"):
                self.ctl("stop")               # it's being replaced anyway, and the browser needs mpv's memory
                time.sleep(1.5)
        # What's on keeps playing while the next one is looked up (2026-10-23); it's replaced
        # once the new address answers, so the switch is mpv opening it (a second or two).
        on = self.session.get("state") in ("playing", "paused")
        try:
            self.mpv.cmd("show-text", f"Getting {item_name(key, host)}…" if on else f"Finding the video on {host}…",
                         3000 if on else 60000)
        except Exception:  # noqa: BLE001
            pass
        self.link_busy = url
        try:
            find_link(url, make_room)
        except Exception as e:  # noqa: BLE001 — say it on the TV and in /status
            self.link_error = {"url": url, "error": str(e), "at": now()}
            event("link.failed", page=url, error=str(e))
            try:
                self.mpv.cmd("show-text", f"Couldn't find a video on {host}\n{e}", 6000)
            except Exception:  # noqa: BLE001
                pass
            after = following_episodes(key)
            if why == "auto-next" and after:   # one album video gone: on to the next
                time.sleep(4)
                threading.Thread(target=self.play, args=(after[0], "auto-next", None, False), daemon=True).start()
            return
        finally:
            self.link_busy = None
        self.link_error = None
        try:
            self.mpv.cmd("show-text", "", 1)
        except Exception:  # noqa: BLE001
            pass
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
        pos, dur = s.get("position") or 0, s.get("duration") or 0
        m = self.marks.setdefault(key, {})
        m.update(position=round(pos, 1), duration=round(dur, 1) if dur else None, updatedAt=now())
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
        write_json("session.json", {**self.session, "volume": self.volume})

    def on_connected(self):
        """Own thread (not the reader): subscribe, then recover if mpv is fresh."""
        with self.lock:                # before observing: a fresh mpv reports pause=false at once
            was = dict(self.session)
        try:
            self.mpv.cmd("set_property", "volume", self.volume)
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
                        if FETCHER and FETCHER.by_key(key):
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
                    if queue:
                        threading.Thread(target=self.play, args=(queue[0], "auto-next", None, False), daemon=True).start()
                    else:
                        self._idle_hint()

    def _retry(self, key):
        time.sleep(5)
        if self.session.get("state") == "stopped" and self.session.get("last") == key:
            self._recover(key)

    def _recover(self, key, paused=False):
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
            "fetches": FETCHER.status() if FETCHER else [],
            "continue": self.continue_list(),
            "disk": {"free": du.free, "total": du.total},
            "auto_off": AUTO_OFF.view() if AUTO_OFF else {"armed": False},
            "moves": MOVER.view() if MOVER else [],
            "health": health(self.mpv.connected.is_set() or bool(APPS and APPS.active), self.cec),
            "pc": PC,
            "app": APPS.active if APPS else None,
            "app_running": APPS.running if APPS else None,
        }


NET = {"ok": None}


def online():
    for host in ("1.1.1.1", "9.9.9.9"):              # two operators: one being down isn't "offline"
        try:
            socket.create_connection((host, 443), timeout=4).close()
            return True
        except OSError:
            pass
    return False


def iwctl(*args, timeout=20):
    try:
        out = run("sudo", "-n", "iwctl", *args, timeout=timeout)
    except subprocess.TimeoutExpired:
        return ""
    out = re.sub(r"\x1b\[[0-9;]*90m\*+", "", out)      # grey stars are the bars a signal *lacks*
    return re.sub(r"\x1b\[[0-9;]*m", "", out)


def wifi_networks():
    """Networks in range, with which are saved (known) and which we're on. Names come
    from iwd itself, never from this file."""
    known = set()
    for line in iwctl("known-networks", "list").splitlines():
        m = re.match(r"^\s*(.+?)\s{2,}(psk|open|8021x|wep)\b", line)
        if m:
            known.add(m[1].strip())
    seen = []
    for line in iwctl("station", "wlan0", "get-networks").splitlines():
        m = re.match(r"^\s*(>)?\s*(.+?)\s{2,}(psk|open|8021x|wep)\s+(\*+)", line)
        if m:
            name = m[2].strip()
            seen.append({"name": name, "current": bool(m[1]), "known": name in known, "signal": len(m[4])})
    return seen


def wifi_failover():
    """The Wi-Fi we're on has no internet: try the other saved networks in range,
    strongest first, and stay on the first that has it. None do: back where we were."""
    nets = wifi_networks()
    cur = next((n["name"] for n in nets if n["current"]), None)
    others = sorted((n for n in nets if n["known"] and not n["current"]), key=lambda n: -n["signal"])
    for n in others:
        iwctl("station", "wlan0", "connect", n["name"], timeout=30)
        for _ in range(10):                          # association + iwd's DHCP
            time.sleep(3)
            if online():
                event("net.switched", was=cur, now=n["name"], why="no internet for 2 minutes")
                return True
    if cur and others:
        iwctl("station", "wlan0", "connect", cur, timeout=30)
    event("net.no_internet_anywhere", current=cur, tried=[n["name"] for n in others])
    return False


def wifi_name():
    for line in iwctl("station", "wlan0", "show").splitlines():
        m = re.match(r"\s*Connected network\s+(.+?)\s*$", line)
        if m:
            return m[1]
    return None


def announce_address(player, listen):
    """The phone page's address on the TV when it changes: on the phone's hotspot
    there is no tv.lan, so the number on screen is the way in (2026-10-10)."""
    lan = [a for a in listen if not a.startswith("127.")]
    NET["addr"] = f"http://{lan[0]}:{PORT}" if lan else None
    if not lan or read_json("net.json", {}).get("addr") == NET["addr"]:
        return                                       # same as last time: a restart, not a move
    wifi = wifi_name()
    for _ in range(10):                              # at boot mpv may not be listening yet
        playing = player.session.get("state") in ("playing", "paused")
        try:
            player.mpv.cmd("show-text", f"Phone remote: {NET['addr']}" + (f"\nWi-Fi: {wifi}" if wifi else ""),
                           5000 if playing else 20000)
            break
        except Exception:  # noqa: BLE001
            time.sleep(3)
    write_json("net.json", {"addr": NET["addr"], "wifi": wifi, "at": now()})


def watch_internet():
    """Background: can the box reach the internet? (subtitles, catalogs, links need it)
    If the Wi-Fi we're on has had none for 2 minutes, move to another saved network
    that has (2026-10-10: the home router lost its internet and the box sat offline
    with a working network in range). iwd alone only moves when the signal goes."""
    down_since, retry_at = None, 0
    while True:
        NET["ok"] = online()
        t = time.time()
        if NET["ok"]:
            down_since = None
        else:
            down_since = down_since or t
            if t - down_since >= 120 and t >= retry_at:
                try:
                    NET["ok"] = wifi_failover()
                except Exception as e:  # noqa: BLE001 — the watcher must outlive a bad iwctl
                    event("net.error", error=f"{type(e).__name__}: {e}")
                down_since = None if NET["ok"] else down_since
                retry_at = time.time() + 600             # all failed: don't hop every 2 minutes
        time.sleep(60 if NET["ok"] else 30 if t - down_since > 30 else 3)     # at boot the Wi-Fi is a few seconds behind


def fmt_time(t):
    t = int(t or 0)
    return f"{t // 3600}:{t // 60 % 60:02d}:{t % 60:02d}" if t >= 3600 else f"{t // 60}:{t % 60:02d}"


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


# ---------------------------------------------------------------- find: titles and sources

_cache = {}


def http_json(url, ttl=0, timeout=15):
    hit = _cache.get(url)
    if hit and time.time() - hit[0] < ttl:
        return hit[1]
    req = urllib.request.Request(url, headers={"User-Agent": "tvd/1 (+https://github.com/)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.load(r)
    if ttl:
        _cache[url] = (time.time(), data)
    return data


def kept_json(url, name, ttl):
    """http_json kept on the disk (state/meta/<name>.json): the copy at once, and a new one
    fetched behind it when it's older than ttl. Waits for the internet only the first time."""
    path = f"{STATE}/meta/{name}.json"
    try:
        old = time.time() - os.path.getmtime(path) > ttl
        with open(path, "rb") as f:
            data = json.load(f)
    except (OSError, ValueError):
        data = None

    def fetch():
        try:
            new = http_json(url)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            write_durable(path, json.dumps(new, ensure_ascii=False).encode(), backup=False)
            return new
        finally:
            _fetching.discard(path)
    if data is None:
        return fetch()
    if old and path not in _fetching:
        _fetching.add(path)

        def behind():
            try:
                fetch()
            except (OSError, ValueError):          # offline: the copy will do
                pass
        threading.Thread(target=behind, daemon=True).start()
    return data


_fetching = set()


def title_card(m):
    return {"id": m.get("imdb_id") or m.get("id"), "type": m.get("type"), "name": m.get("name"),
            "year": m.get("releaseInfo") or m.get("year"), "poster": m.get("poster"),
            "rating": m.get("imdbRating")}


class Catalog:
    """Cinemeta for titles; any Stremio stream addon for sources. Plain HTTP + JSON."""

    def __init__(self, cfg):
        self.cfg = cfg

    @property
    def base(self):
        return self.cfg["addons"]["catalog"].rstrip("/")

    def _parallel(self, fns):
        out = [None] * len(fns)

        def run(i, fn):
            try:
                out[i] = fn()
            except Exception as e:  # noqa: BLE001 — one slow addon must not sink the answer
                out[i] = e
        ts = [threading.Thread(target=run, args=(i, fn)) for i, fn in enumerate(fns)]
        for t in ts:
            t.start()
        for t in ts:
            t.join(20)
        return out

    def find(self, q):
        qq = quote(q.strip())
        res = self._parallel([lambda t=t: http_json(f"{self.base}/catalog/{t}/top/search={qq}.json", ttl=600)
                              for t in ("movie", "series")])
        movies, series = [r.get("metas", []) if isinstance(r, dict) else [] for r in res]
        cards = [title_card(m) for pair in zip(movies + [None] * len(series), series + [None] * len(movies))
                 for m in pair if m]        # interleave: the best movie and best series both surface
        exact = q.strip().lower()
        cards.sort(key=lambda c: (c["name"] or "").lower() != exact)
        return cards[:30]

    def rows(self):
        """One row per catalog in every manifest of addons.catalogs. Catalogs that
        need input we can't give are skipped; genre/search/skip are optional enough
        (Cinemeta's "New" lists a required genre, but the bare endpoint answers)."""
        manifests = self._parallel([lambda u=u: http_json(u, ttl=24 * 3600)
                                    for u in self.cfg["addons"].get("catalogs", [])])
        rows = []
        for url, m in zip(self.cfg["addons"].get("catalogs", []), manifests):
            if not isinstance(m, dict):
                event("find.addon_failed", addon=urlparse(url).netloc, error=str(m))
                continue
            base = url.rsplit("/manifest.json", 1)[0]
            for c in m.get("catalogs", []):
                if c.get("type") not in ("movie", "series"):
                    continue
                if any(e.get("isRequired") and e.get("name") not in ("genre", "search", "skip")
                       for e in c.get("extra", [])):
                    continue
                genres = next((e.get("options") or [] for e in c.get("extra", []) if e.get("name") == "genre"), [])
                rows.append({"base": base, "addon": m.get("name"), "type": c["type"], "id": c["id"], "genres": genres,
                             "name": " ".join((c.get("name") or c["id"]).split())})
        return rows

    def genres(self):
        seen = []
        for r in self.rows():
            if r["id"] in ("top", "imdbRating"):            # "year" lists years, not genres
                seen += [g for g in r["genres"] if g not in seen]
        return seen

    def discover(self, genre=None):
        rows = self.rows()
        if genre:                      # only catalogs that can filter by it; "New" lists years
            rows = [r for r in rows if genre in r["genres"] and r["id"] != "year"]
        extra = f"/genre={quote(genre)}" if genre else ""
        res = self._parallel([lambda r=r: http_json(f"{r['base']}/catalog/{r['type']}/{r['id']}{extra}.json", ttl=6 * 3600)
                              for r in rows])
        out = []
        for r, d in zip(rows, res):
            titles = [title_card(m) for m in (d.get("metas", []) if isinstance(d, dict) else [])
                      if (m.get("imdb_id") or m.get("id") or "").startswith("tt")][:40]
            if titles:
                for t in titles:
                    t["type"] = t["type"] or r["type"]
                out.append({"shelf": f"{r['name']} · {'Movies' if r['type'] == 'movie' else 'Series'}",
                            "addon": r["addon"], "titles": titles})
        return out

    def meta(self, tid, kind=None):
        """Cinemeta answers /meta/movie/<series id> with a bare stub, so with no
        type given ask both and keep the one that is really there."""
        def one(t):
            try:
                return kept_json(f"{self.base}/meta/{t}/{tid}.json", f"{t}-{clean(tid)}", 6 * 3600).get("meta") or {}
            except urllib.error.HTTPError:
                return {}
        if kind:
            found = [one(kind)]
        else:
            movie, series = self._parallel([lambda: one("movie"), lambda: one("series")])
            movie, series = (x if isinstance(x, dict) else {} for x in (movie, series))
            found = [series] if series.get("videos") else [movie, series]
        for m in found:
            if m.get("name"):
                return m
        raise FileNotFoundError(tid)

    def title(self, tid, kind=None, marks=None):
        m = self.meta(tid, kind)
        mine = {}                                  # identity id -> fetch/library item we hold
        for v in (FETCHER.views(skipped=True) if FETCHER else []):
            ident = v.get("identity") or {}
            if ident.get("id") == tid and not (v["skip"] and ident_id(ident) in mine):
                mine[ident_id(ident)] = v
        for ref in lib_refs_for(tid):          # files we have that weren't grabbed here
            for i in library():
                key = i["key"]
                if i.get("fetching"):
                    continue
                ep = EPISODE_RE.search(os.path.basename(key))
                if ep and show_dir(key) == ref:
                    mine.setdefault(f"{tid}:{int(ep[1])}:{int(ep[2])}", {"dest": key[5:], "hash": None, "keep": True,
                                                                          "state": "done"})
                elif key == ref:
                    mine.setdefault(tid, {"dest": key[5:], "hash": None, "keep": True, "state": "done"})

        def local(vid):
            f = mine.get(vid)
            if not f:
                return None
            key = f"file:{f['dest']}"
            return {"key": key, "hash": f["hash"], "keep": f.get("keep"), "state": f.get("state"),
                    "skip": bool(f.get("skip")), "episode": f.get("episode"), "mark": (marks or {}).get(key)}
        out = {**title_card(m), "description": m.get("description"), "runtime": m.get("runtime"),
               "genres": m.get("genres") or m.get("genre"), "background": m.get("background"),
               "logo": m.get("logo"),
               "trailer": next((f"https://www.youtube.com/watch?v={t['ytId']}" for t in m.get("trailerStreams") or []
                                if t.get("ytId")), None)}
        if m.get("type") == "series":
            eps = sorted((v for v in m.get("videos", []) if (v.get("season") or 0) > 0),
                         key=lambda v: (v["season"], v.get("episode") or v.get("number") or 0))
            out["episodes"] = [{"season": v["season"], "episode": v.get("episode") or v.get("number"),
                                "name": v.get("name") or v.get("title"), "released": v.get("released"),
                                "thumbnail": v.get("thumbnail"),
                                "local": local(f"{tid}:{v['season']}:{v.get('episode') or v.get('number')}")}
                               for v in eps]
        else:
            out["local"] = local(tid)
        return out

    def sources(self, tid, season=None, episode=None, pack=False):
        """Ranked sources for a movie, an episode, or (pack) a whole season. Packs come
        from the same stream addon: every season pack contains the first episode, so
        its list holds them all; we keep the releases named for the season alone."""
        kind = "series" if season is not None else "movie"
        m = self.meta(tid, kind)
        ident = {"id": tid, "type": kind, "name": m.get("name"),
                 "year": (re.match(r"\d{4}", str(m.get("releaseInfo") or m.get("year") or "")) or [None])[0],
                 "poster": m.get("poster")}
        sid = tid
        n_eps = 1
        if pack:
            season = int(season)
            eps = sorted(v.get("episode") or v.get("number") or 0 for v in m.get("videos", []) if v.get("season") == season)
            if not eps:
                raise FileNotFoundError(f"no season {season}")
            n_eps, episode = len(eps), eps[0]
            ident.update(season=season, pack=True)
            sid = f"{tid}:{season}:{episode}"
        elif season is not None:
            ident.update(season=int(season), episode=int(episode))
            sid = f"{tid}:{int(season)}:{int(episode)}"
            for v in m.get("videos", []):
                if v.get("season") == int(season) and (v.get("episode") or v.get("number")) == int(episode):
                    ident["episode_name"] = v.get("name") or v.get("title")
        urls = self.cfg["addons"]["streams"]
        res = self._parallel([lambda u=u: http_json(f"{u.rstrip('/')}/stream/{kind}/{sid}.json", ttl=900)
                              for u in urls])
        seen, srcs = set(), []
        for u, r in zip(urls, res):
            if not isinstance(r, dict):
                event("find.addon_failed", addon=urlparse(u).netloc, error=str(r))
                continue
            for st in r.get("streams", []):
                src = parse_stream(st, urlparse(u).netloc)
                if src and (src.get("hash"), src.get("file_index"), src.get("url")) not in seen:
                    seen.add((src.get("hash"), src.get("file_index"), src.get("url")))
                    is_pack = season is not None and is_season_pack(src["release"], int(season))
                    if pack and (not is_pack or src.get("kind") != "torrent"):
                        continue
                    src["score"], src["tags"] = score_source(src, self.cfg.get("hwdec"), season is not None)
                    if is_pack:
                        src["tags"].append("pack")
                    if pack:
                        src.update(pack=True, episodes=n_eps)
                    srcs.append(src)
        srcs.sort(key=lambda x: -x["score"])
        srcs = srcs[:20]
        for n, src in enumerate(srcs, 1):
            src["n"] = n
        write_json("last-sources.json", {"at": now(), "identity": ident, "sources": srcs})
        event("find.sources", id=sid, count=len(srcs))
        return {"identity": ident, "sources": srcs}


def is_season_pack(release, season):
    """'Show.S02.1080p…', 'Show Season 2 …', 'Show S02 Complete' — but not 'S02E03'."""
    t = (release or "").lower()
    if re.search(rf"\bs0?{season}[ ._-]?e\d{{1,3}}\b|\b{season}x\d{{2}}\b", t):
        return False
    return bool(re.search(rf"\bs0?{season}\b(?![ ._-]?e\d)|\bseason[ ._-]*0?{season}\b", t))


def ident_id(ident):
    if ident.get("season") is not None:
        return f"{ident['id']}:{ident['season']}:{ident['episode']}"
    return ident.get("id")


def parse_stream(st, addon):
    """One Stremio stream object -> a Source. Torrent (infoHash) or direct (url)."""
    lines = [l.strip() for l in (st.get("title") or st.get("description") or "").split("\n") if l.strip()]
    info = next((l for l in lines if "👤" in l or "💾" in l), "")
    text = [l for l in lines if l != info and not l.startswith(("Multi Audio", "🇬"))]
    hints = st.get("behaviorHints") or {}
    src = {"addon": addon, "release": text[0] if text else (st.get("name") or "").replace("\n", " "),
           "file": hints.get("filename") or (text[-1] if len(text) > 1 else None),
           "quality": (st.get("name") or "").replace("\n", " ").strip(), "seeders": None, "size": None}
    if m := re.search(r"👤\s*(\d+)", info):
        src["seeders"] = int(m[1])
    if m := re.search(r"💾\s*([\d.]+)\s*([KMGT]B)", info):
        src["size"] = int(float(m[1]) * {"KB": 1e3, "MB": 1e6, "GB": 1e9, "TB": 1e12}[m[2]])
    elif hints.get("videoSize"):
        src["size"] = int(hints["videoSize"])
    if m := re.search(r"⚙️\s*(.+)$", info):
        src["provider"] = m[1].strip()
    if st.get("infoHash"):
        src.update(kind="torrent", hash=st["infoHash"].lower(), file_index=st.get("fileIdx"),
                   trackers=[s[8:] for s in st.get("sources", []) if s.startswith("tracker:")])
    elif st.get("url"):
        src.update(kind="url", url=st["url"])
    else:
        return None                        # externalUrl / ytId etc.: not something the box plays
    return src


FOREIGN = re.compile(r"\b(rus|russian|ukr|ukrainian|ita|italian|vostfr|french|truefrench|german|deutsch|"
                     r"spanish|espanol|castellano|latino|nordic|hindi|tamil|telugu|dubbed|korsub|hc)\b")


def score_source(src, hwdec, is_episode):
    """The house taste (docs/pi/01-domain.md). The codec preference is keyed to what
    this box *measured* it can hardware-decode — `hwdec` in config.json — and inverts
    on a software-only box. 4K is down-ranked, never hidden. Returns (score, tags)."""
    t = " " + re.sub(r"[._\[\]()+-]", " ", " ".join(filter(None, [src["release"], src.get("file"), src["quality"]])).lower()) + " "
    tags, score = [], 0.0
    seeders = src.get("seeders")
    if src.get("kind") == "url":
        score += 30; tags.append("direct")      # no swarm needed: as fast as the line
    elif seeders is not None:
        score += math.log10(seeders + 1) * 20 if seeders else -40
    res = ("2160p" if re.search(r" (2160p|4k|uhd) ", t) else "1080p" if " 1080p " in t or " 1080i " in t
           else "720p" if " 720p " in t else "480p" if re.search(r" (480p|576p|sd) ", t) else None)
    score += {"1080p": 40, "720p": 22, "2160p": -35, "480p": -20, None: 0}[res]
    codec = ("av1" if " av1 " in t else "hevc" if re.search(r" (x265|h265|h 265|hevc) ", t)
             else "h264" if re.search(r" (x264|h264|h 264|avc) ", t) else None)
    if hwdec:
        score += {"hevc": 18, "h264": 6, "av1": -40, None: 0}[codec]
    else:
        score += {"h264": 18, "hevc": -25, "av1": -40, None: 0}[codec]
    if re.search(r" (dv|dovi|dolby ?vision) ", t):
        score -= 25; tags.append("DV")           # profile 5 renders purple without a DV pipeline
    elif re.search(r" (hdr|hdr10|hdr10plus) ", t):
        score -= 8; tags.append("HDR")
    if " remux " in t:
        score -= 20; tags.append("remux")
    if re.search(r" (web ?dl|webrip|web|amzn|nf|dsnp|hmax|atvp) ", t):
        score += 8
    if re.search(r" (cam|camrip|hdcam|telesync|ts|hdts|tc|scr|screener) ", t):
        score -= 80; tags.append("cam")
    if FOREIGN.search(t) and not re.search(r" (eng|english|multi) ", t):
        score -= 36; tags.append("foreign")
    gb = (src.get("size") or 0) / 1e9
    if gb:
        hi, mid, lo = (5, 3, 0.15) if is_episode else (15, 8, 0.7)
        score -= 30 if gb > hi else 8 if gb > mid else 15 if gb < lo else 0
    if " 10bit " in t or " 10 bit " in t:
        tags.append("10-bit")
    tags = [x for x in (res, codec and codec.upper()) if x] + tags
    return round(score, 1), tags


# ---------------------------------------------------------------- fetch: the torrent session

TRACKERS = ["udp://tracker.opentrackr.org:1337/announce", "udp://open.demonii.com:1337/announce",
            "udp://open.stealth.si:80/announce", "udp://tracker.torrent.eu.org:451/announce",
            "udp://exodus.desync.com:6969/announce", "udp://explodie.org:6969/announce",
            "udp://tracker.openbittorrent.com:6969/announce", "udp://tracker.dler.org:6969/announce",
            # more places to ask for peers: a season with one or two seeders needs every one (2026-10-21)
            "udp://open.tracker.cl:1337/announce", "udp://tracker.theoks.net:6969/announce",
            "udp://tracker.moeking.me:6969/announce", "udp://p4p.arenabg.com:1337/announce",
            "udp://tracker.bittor.pw:1337/announce", "udp://opentracker.io:6969/announce",
            "udp://tracker.qu.ax:6969/announce", "udp://retracker01-msk-virt.corbina.net:80/announce"]
STALL_AFTER = 10 * 60                   # seconds of next to no progress before a fetch counts as stuck


def clean(name):
    return re.sub(r'[\\/:*?"<>|]+', " ", name or "").strip(" .") or "Untitled"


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
        self.player = None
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
            free = shutil.disk_usage(ROOT).free
            if need and free - need < 1 << 30:
                raise ValueError(f"not enough space: needs {need >> 20} MB, {free >> 20} MB free")
            files = [] if pack else [{"index": idx, "dest": dest_for(ident, src.get("file") or src.get("release")),
                                      "size": src.get("size"), "done": False, "linked": False}]
            rec = {"hash": h, "identity": ident, "name": src.get("release"), "trackers": src.get("trackers") or [],
                   "keep": bool(keep), "why": why, "addedAt": now(), "state": "fetching", "files": files}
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
        if self.records[v["hash"]].get("paused") and self.player and self.player.mpv.get("paused-for-cache"):
            self.pause(v["hash"], False, "the film on the TV caught up with it")   # else it freezes there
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
            rec["paused"] = on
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
            p = self.player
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
                for key in keys:
                    if p:
                        p.forget(key)
                    shutil.rmtree(subs_dir(key), ignore_errors=True)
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
            p = self.player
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
            p = self.player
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
                p.forget(key)
            shutil.rmtree(subs_dir(key), ignore_errors=True)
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
        if self.player and f"file:{f['dest']}" != old_key and old_key in self.player.marks:
            self.player.marks[f"file:{f['dest']}"] = self.player.marks.pop(old_key)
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
        s = self.player.session
        ahead = 0
        if f"file:{v['dest']}" == playing and s.get("duration") and v.get("piece_length"):
            pos = int(v["size"] * min(1, (s.get("position") or 0) / s["duration"]))
            ahead = self.ready(v, pos) / v["size"] * s["duration"]
        waiting = any(d.get("held") for d in self.livedata.values())
        return v["hash"] if ahead < (AHEAD_OK if waiting else AHEAD_LOW) else None

    def _tick(self):
        p = self.player
        playing = p.session.get("key") if p and p.session.get("state") in ("playing", "paused") else None
        first = self._goes_first(playing) if p else None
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
            if all((p.marks.get(k) or {}).get("finished") for k in keys) and p.session.get("key") not in keys:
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
            marks = self.player.marks if self.player else {}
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
                   "release": rec.get("name"), "state": rec.get("state"), "paused": paused, "held": held, "keep": rec.get("keep"),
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


def prune_dirs(d, stop):
    stop = os.path.realpath(stop)
    d = os.path.realpath(d)
    while d.startswith(stop + os.sep) and os.path.isdir(d) and not os.listdir(d):
        os.rmdir(d)
        d = os.path.dirname(d)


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


def same_lang(a, b):
    if not a or not b:
        return False
    return a == b or LANG_NAMES.get(a, a) == LANG_NAMES.get(b, b)


SITE_PREFIX_RE = re.compile(r"(?i)^(www\.)?[\w-]+\.(org|com|net|to|cc|re|me|io|se)\s*-\s*")


def disk_show_name(key):
    """'Rick and Morty' for '.../www.UIndex.org - Rick and Morty S08E01 ... .mkv' or
    '.../rick.and.morty.s08e04.1080p.mkv'; '' when the file has no name before SxxEyy."""
    stem = SITE_PREFIX_RE.sub("", os.path.splitext(os.path.basename(key))[0])
    ep = EPISODE_RE.search(stem)
    head = re.sub(r"[._]+", " ", stem[:ep.start()] if ep else "")
    head = re.sub(r"\s+", " ", head).strip(" -[(")
    return string.capwords(head) if head.islower() else head


def show_dir(key):
    """An episode's show folder ('Shows/Name' for 'Shows/Name/Season 3/x.S03E05.mkv'),
    or None for anything that isn't an episode."""
    if not key.startswith("file:") or not EPISODE_RE.search(os.path.basename(key)):
        return None
    disk = disk_of(key)
    if disk:                           # a disk is however someone filled it: the show is the
        name = disk_show_name(key)     # name in the file, whatever folder it sits in
        if name:
            return f"@{disk}/{name.lower()}"
    d = os.path.dirname(key[5:])
    if disk:                           # no name before SxxEyy: folders, as in the library
        d = d[len(disk) + 2:]
    if re.fullmatch(r"(?i)(season|series|s)[ ._-]?\d+", os.path.basename(d)):
        d = os.path.dirname(d)
    if "/" not in d:                   # 'Shows/Name.S01E02.mkv': no folder of its own, group by name
        name = re.sub(r"\s*S\d+E\d+.*$", "", pretty_name(os.path.basename(key))).strip()
        d = f"{d}/{name}" if d not in ("", ".") else name
    return f"@{disk}/{d}" if disk else d


def delete_item(p, key, why="request"):
    """Delete one library item for good: a downloaded file leaves its download (the whole
    download when it was the only file), a library file or a plug-in disk's file is unlinked."""
    if FETCHER and FETCHER.by_key(key):
        return FETCHER.remove_file(key, why=f"item deleted ({why})")
    disk = disk_of(key)
    path = resolve(key)
    top = os.path.realpath(os.path.join(DISKS, disk) if disk else LIB)
    if p.session.get("key") == key and p.session.get("state") != "stopped":
        p.ctl("stop")
    os.unlink(path)
    parent = os.path.dirname(path)
    try:
        while parent != top and parent.startswith(top + os.sep) and not os.listdir(parent):
            os.rmdir(parent)           # don't leave empty show folders behind
            parent = os.path.dirname(parent)
    except OSError:
        pass
    p.forget(key)
    shutil.rmtree(subs_dir(key), ignore_errors=True)
    if disk:
        DISK.changed(disk, remove=key)
    event("item.deleted", key=key, path=os.path.relpath(path, top), disk=disk, why=why)
    return {"ok": True, "deleted": key}


def eject_drive(p, name):
    """Unmount every filesystem of the drive `name` is on and power it down (disk-mount eject)."""
    view = {d["name"]: d for d in DISK.view()}
    if name not in view:
        raise FileNotFoundError(f"no disk {name}")
    names = view[name]["same_drive"] or [name]
    playing = p.session.get("state") in ("playing", "paused") and disk_of(p.session.get("key") or "") in names
    if playing:
        p.ctl("stop")                  # it can't be unmounted under the player
        time.sleep(1)
    if MOVER.busy(names):
        raise ValueError("a move to this drive is still running — wait for it or cancel it first")
    DISK.let_go(names)
    r = subprocess.run(["sudo", "-n", os.path.join(HERE, "disk-mount"), "eject", name],
                       capture_output=True, text=True, timeout=60)
    out = (r.stdout + r.stderr).strip()
    event("disk.ejected" if r.returncode == 0 else "disk.eject_failed", disk=name, drive=view[name]["drive"], out=out[-200:])
    if r.returncode != 0:
        raise ValueError(f"couldn't eject: {out[-160:] or 'busy'}")
    DISK.poll()
    return {"ok": True, "ejected": names, "stopped": bool(playing)}


class Mover:
    """Pi library -> plug-in disk, one file at a time in the background (2026-10-22). Copy to
    a .part, fsync, re-read and compare hashes, then the original goes; the watch mark and
    the downloaded subtitles move with it. The copy lands at <disk>/Pi TV/<library path>."""
    FOLDER = "Pi TV"

    def __init__(self):
        self.jobs, self.lock = [], threading.Lock()
        self.wake = threading.Event()
        self.player = None
        threading.Thread(target=self._loop, daemon=True, name="mover").start()

    def add(self, keys, disk, why):
        if disk not in {d["name"] for d in DISK.view()}:
            raise FileNotFoundError(f"no disk {disk}")
        added = []
        with self.lock:
            for key in keys:
                if disk_of(key) or not key.startswith("file:"):
                    continue                     # already on a disk / not a file
                if any(j["key"] == key and j["state"] in ("queued", "copying", "checking") for j in self.jobs):
                    continue
                path = resolve(key)
                j = {"id": hashlib.sha1(f"{key}{time.time()}".encode()).hexdigest()[:10], "key": key,
                     "name": item_name(key), "disk": disk, "size": os.path.getsize(path), "done": 0,
                     "state": "queued", "why": why, "at": now()}
                self.jobs.append(j)
                added.append(j["id"])
        event("move.queued", disk=disk, keys=len(added), why=why)
        self.wake.set()
        return {"ok": True, "queued": len(added)}

    def cancel(self, jid):
        with self.lock:
            for j in self.jobs:
                if j["id"] == jid and j["state"] in ("queued", "copying", "checking"):
                    j["state"] = "cancelled"
                    return {"ok": True}
        raise FileNotFoundError(jid)

    def busy(self, disks):
        with self.lock:
            return any(j["disk"] in disks and j["state"] in ("copying", "checking") for j in self.jobs)

    def view(self):
        cutoff = time.time() - 15 * 60
        with self.lock:                          # finished ones stay a while so the phone can say so
            self.jobs = [j for j in self.jobs if j["state"] in ("queued", "copying", "checking") or j.get("ended", 1e18) > cutoff]
            return [{k: v for k, v in j.items() if k != "why"} for j in self.jobs]

    def _loop(self):
        while True:
            self.wake.wait(5)
            self.wake.clear()
            while True:
                with self.lock:
                    j = next((x for x in self.jobs if x["state"] == "queued"), None)
                    if j:
                        j["state"] = "copying"
                if not j:
                    break
                try:
                    self._move(j)
                    j["state"] = "done"
                except Exception as e:  # noqa: BLE001 — say why on the phone; the original stays
                    if j["state"] != "cancelled":
                        j.update(state="failed", error=str(e)[:200])
                    event("move.failed" if j["state"] == "failed" else "move.cancelled", key=j["key"], disk=j["disk"],
                          error=j.get("error"))
                j["ended"] = time.time()

    def _move(self, j):
        p, key, disk = self.player, j["key"], j["disk"]
        src = resolve(key)
        base = os.path.join(DISKS, disk)
        if not os.path.ismount(base):
            raise OSError(f"{disk} isn't plugged in any more")
        if DISK.free(disk) < j["size"] + (256 << 20):
            raise OSError(f"not enough space on {disk}")
        rel = os.path.relpath(src, LIB)
        dest = os.path.join(base, self.FOLDER, rel)
        top = os.path.join(base, self.FOLDER)
        if not os.path.isdir(top):
            try:
                os.mkdir(top)
            except PermissionError:              # a Linux-formatted drive whose top belongs to root
                r = subprocess.run(["sudo", "-n", "install", "-d", "-o", str(os.getuid()), "-g", str(os.getgid()), top],
                                   capture_output=True, text=True, timeout=20)
                if r.returncode:
                    raise PermissionError(f"can't write on {disk}: {r.stderr.strip()[-120:]}")
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        part = dest + ".part"
        h_src = hashlib.sha256()
        try:
            with open(src, "rb") as fi, open(part, "wb") as fo:
                while True:
                    if j["state"] == "cancelled":
                        raise InterruptedError("cancelled")
                    buf = fi.read(4 << 20)
                    if not buf:
                        break
                    fo.write(buf)
                    h_src.update(buf)
                    j["done"] += len(buf)
                fo.flush()
                os.fsync(fo.fileno())
            j["state"] = "checking"              # read the copy back: the drive must hold what we sent
            h_dst = hashlib.sha256()
            with open(part, "rb") as fi:
                while buf := fi.read(4 << 20):
                    h_dst.update(buf)
            if h_dst.digest() != h_src.digest() or os.path.getsize(part) != j["size"]:
                raise OSError("the copy on the drive doesn't match — the original was kept")
            os.replace(part, dest)
            _fsync_dir(os.path.dirname(dest))
        except BaseException:
            try:
                os.unlink(part)
            except OSError:
                pass
            raise
        if p and p.session.get("key") == key and p.session.get("state") in ("playing", "paused"):
            raise OSError("it's playing — copied, but the original stays until it's not")
        item = DISK.item_for(disk, dest)
        new = item["key"]
        mark = (p.marks.get(key) if p else None)
        old_subs, new_subs = subs_dir(key), subs_dir(new)
        if os.path.isdir(old_subs) and not os.path.exists(new_subs):
            shutil.copytree(old_subs, new_subs)
        delete_item(p, key, why=f"moved to {disk}")
        if p and mark:
            with p.lock:
                p.marks[new] = mark
                p._save_marks()
        DISK.changed(disk, add=item)
        j["dest_key"] = new
        event("move.done", key=key, to=new, size=j["size"], why=j.get("why"))


# ---------------------------------------------------------------- library as shows and films

def library_groups(marks):
    """The library the way a person thinks of it: shows (episodes in order, what's
    next) and films. Still-fetching kept items are included, flagged."""
    shows, films = {}, []
    for i in library():
        key, m = i["key"], marks.get(i["key"])
        d = show_dir(key)
        if d:
            ep = EPISODE_RE.search(os.path.basename(key))
            sh = shows.setdefault(d, {"dir": d, "name": os.path.basename(d), "disk": disk_of(key), "episodes": []})
            spelt = disk_show_name(key) if sh["disk"] else ""
            if spelt and (sh["name"] == os.path.basename(d) or sh["name"] == string.capwords(sh["name"]) != spelt):
                sh["name"] = spelt             # a disk show, named as its files spell it ('Rick and Morty')
            sh["episodes"].append({"key": key, "season": int(ep[1]), "episode": int(ep[2]), "name": i["name"],
                                   "size": i["size"], "fetching": i.get("fetching"), "mark": m})
        else:
            films.append({**i, "mark": m})
    for sh in shows.values():
        sh["episodes"].sort(key=lambda e: (e["season"], e["episode"]))
        sh["next"] = next_up(sh["episodes"])
        sh["unwatched"] = sum(1 for e in sh["episodes"] if not (e["mark"] or {}).get("finished"))
        sh["updatedAt"] = max(((e["mark"] or {}).get("updatedAt") or "") for e in sh["episodes"])
    return list(shows.values()), films


def next_up(eps):
    """What to put on for a show: the episode in progress, else the one after the
    last finished, else the first unwatched. None when every episode is watched."""
    # Only real watching counts: an episode opened for a few seconds (a mis-press, a peek)
    # neither resumes nor moves the show on (2026-10-14: 4 s of S01E04 offered S01E05).
    touched = [e for e in eps if (e["mark"] or {}).get("updatedAt")
               and (e["mark"].get("finished") or (e["mark"].get("position") or 0) > 30)]
    if touched:
        last = max(touched, key=lambda e: e["mark"]["updatedAt"])
        if not last["mark"].get("finished") and (last["mark"].get("position") or 0) > 30:
            return {**_ep_ref(last), "kind": "resume", "position": last["mark"]["position"],
                    "duration": last["mark"].get("duration")}
        after = eps[eps.index(last) + 1:]
        nxt = next((e for e in after if not (e["mark"] or {}).get("finished")), None)
        if nxt:
            return {**_ep_ref(nxt), "kind": "next"}
    first = next((e for e in eps if not (e["mark"] or {}).get("finished")), None)
    return {**_ep_ref(first), "kind": "start"} if first else None


def _ep_ref(e):
    return {"key": e["key"], "season": e["season"], "episode": e["episode"]}


_lib_ids = None
_lib_pending = {}
_lib_lock = threading.Lock()


def lib_id(ref, key):
    """Catalog id for a show folder or a film key, so a library poster opens the full
    title page. Grabs know it; anything else is looked up once in the background
    (cached in state/library-ids.json; None = looked, no match)."""
    global _lib_ids
    with _lib_lock:
        if _lib_ids is None:
            _lib_ids = read_json("library-ids.json", {})
        if ref in _lib_ids:
            return _lib_ids[ref]
        v = FETCHER.by_key(key) if FETCHER else None
        if v and (v.get("identity") or {}).get("id"):
            _lib_ids[ref] = v["identity"]["id"]
            write_json("library-ids.json", _lib_ids)
            return _lib_ids[ref]
        if not _lib_pending:
            threading.Thread(target=_lib_lookup, daemon=True).start()
        _lib_pending[ref] = key
    return None


def _lib_lookup():
    time.sleep(0.5)                    # let a page's worth of refs queue up
    while True:
        with _lib_lock:
            if not _lib_pending:
                return
            ref, key = next(iter(_lib_pending.items()))
        try:
            found = identity_for(key)[0]["id"]
        except FileNotFoundError:
            found = None               # no catalog match: don't ask again
        except Exception:  # noqa: BLE001 — offline or catalog down: ask again next time
            with _lib_lock:
                _lib_pending.clear()
            return
        with _lib_lock:
            _lib_pending.pop(ref, None)
            _lib_ids[ref] = found
            write_json("library-ids.json", _lib_ids)


def lib_refs_for(tid):
    """Library show folders / film keys known to be catalog id tid."""
    with _lib_lock:
        return [r for r, i in (_lib_ids or read_json("library-ids.json", {})).items() if i == tid]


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


def identity_for(key):
    """What a key *is* (imdb id, season, episode), for subtitle lookup. Grabs recorded
    it; a plain library file is matched by its cleaned name (+ year) against Cinemeta."""
    rec = FETCHER.by_key(key) if FETCHER else None
    if rec and (rec.get("identity") or {}).get("id"):
        return rec["identity"], rec.get("name")
    if not key.startswith("file:"):
        raise ValueError("subtitles need a library or fetched item")
    base = os.path.basename(key[5:])
    name = pretty_name(base)
    year = re.search(r"\((\d{4})\)$", name)
    ep = EPISODE_RE.search(base)
    q = re.sub(r"\s*\(\d{4}\)$|\s*S\d+E\d+.*$", "", name)
    if ep and q == name:
        q = re.sub(r"\s*S\d+E\d+.*$", "", name)
    norm = lambda t: re.sub(r"[^a-z0-9]+", " ", (t or "").lower()).strip()
    found = [h for h in CATALOG.find(q) if h["type"] == ("series" if ep else "movie")]
    hits = [h for h in found if norm(h["name"]) == norm(q)]   # a wrong match is worse than none
    if year:
        hits = [h for h in hits if str(h.get("year") or "").startswith(year[1])] or hits
        if not hits:                   # 'Name: Subtitle (2026)' vs 'Name (2026)': same year, same start
            hits = [h for h in found if str(h.get("year") or "").startswith(year[1])
                    and (norm(h["name"]).startswith(norm(q)) or norm(q).startswith(norm(h["name"])))]
    if not hits:
        raise FileNotFoundError(f"no catalog match for '{q}'")
    ident = {"id": hits[0]["id"], "type": hits[0]["type"], "name": hits[0]["name"]}
    if ep:
        ident.update(season=int(ep[1]), episode=int(ep[2]))
    return ident, os.path.splitext(base)[0]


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
    v = FETCHER.by_key(key) if FETCHER and key.startswith("file:") else None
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
            hits = [h for h in CATALOG.find(fix["q"]) if not want or h["type"] == want]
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
        v = FETCHER.by_key(key) if FETCHER else None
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


_idents = {}


def poster_for(key):
    """A poster URL for a key, or a frame grabbed from the file. Name matches are
    remembered in state/idents.json so the catalog is asked once per item."""
    if key.startswith("url:"):
        return None
    if not _idents:
        _idents.update(read_json("idents.json", {}))
    if key not in _idents:
        rec = FETCHER.by_key(key) if FETCHER else None
        try:
            ident = rec["identity"] if rec and (rec.get("identity") or {}).get("id") else identity_for(key)[0]
            poster = ident.get("poster")
            if not poster:
                poster = CATALOG.meta(ident["id"], ident.get("type")).get("poster")
        except Exception:  # noqa: BLE001 — no match: fall back to a frame
            poster = None
        _idents[key] = poster
        write_json("idents.json", _idents)
    return _idents[key]


FRAMES = threading.BoundedSemaphore(2)  # a plugged-in disk is hundreds of new cards: two ffmpegs at a time


def frame_for(key):
    """One frame ~10 % in, 480 px wide, cached under thumbs/."""
    path = locate(key)
    out = f"{THUMBS}/{hashlib.sha1(key.encode()).hexdigest()[:16]}.jpg"
    if os.path.exists(out):
        return out
    with FRAMES:
        if os.path.exists(out):                # made while this request waited
            return out
        os.makedirs(THUMBS, exist_ok=True)
        try:
            dur = float(run("ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", path) or 0)
        except ValueError:
            dur = 0
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-ss", str(int(dur * 0.1)), "-i", path, "-frames:v", "1",
                        "-vf", "scale=480:-2", "-q:v", "5", out + ".tmp.jpg"], timeout=60, check=True)
        os.replace(out + ".tmp.jpg", out)
    return out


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
    live = player.session.get("key") == key and player.session.get("state") != "stopped"
    if live:
        try:
            player.mpv.cmd("sub-add", path, "select", sub.get("release") or sub["lang"], sub["lang"])
        except RuntimeError:
            os.unlink(path)
            raise ValueError("That subtitle file is damaged — pick another one") from None
        player.remember_subs()
    event("subs.added", key=key, lang=sub["lang"], id=sub["id"], live=live, why=why, match=sub.get("match"))
    return {"ok": True, "path": path, "live": live}


# ---------------------------------------------------------------- sound: TV or Bluetooth speaker

def power(action):
    """Shut the box down or restart it. systemd stops tvd first, and tvd's SIGTERM
    handler saves marks and fastresume. Turning it back on: the Pi 5's power button."""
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
        self.player = None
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
        if self.player:
            self.player.mpv.cmd("show-text", "Staying on", 2500)
        return True

    def waiting_for(self):
        fetching = [f for f in (FETCHER.status() if FETCHER else []) if f.get("state") == "fetching" and not f["paused"]]
        if fetching:
            return f"{len(fetching)} download{'s' if len(fetching) > 1 else ''}"
        st = self.player.session.get("state") if self.player else None
        if st == "paused":             # a pause is still watching, unless it was left for good
            self.paused_since = self.paused_since or time.time()
            if time.time() - self.paused_since < self.PAUSE_GIVEUP:
                return "the paused film (or 20 min of pause)"
        else:
            self.paused_since = 0
        if st == "playing":
            return "what's playing to finish"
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
                if self.player:
                    self.player.mpv.cmd("show-text", "Downloads finished — shutting down in 60 s\n"
                                        "Press any key on the remote to stay on", self.GRACE * 1000)
            elif time.time() >= self.deadline:
                self.armed, self.deadline = False, 0
                power("off")


AUTO_OFF = None


def run(*cmd, timeout=15):
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    return r.stdout


def audio_outputs():
    """PipeWire sinks, named for a person: the TV's HDMI, or the speaker's own name."""
    dump = json.loads(run("pw-dump") or "[]")
    default = None
    for o in dump:
        if o.get("type", "").endswith("Metadata"):
            for m in o.get("metadata") or []:
                if m.get("key") == "default.audio.sink":
                    default = (m.get("value") or {}).get("name")
    outs = []
    for o in dump:
        props = (o.get("info") or {}).get("props") or {}
        if props.get("media.class") != "Audio/Sink":
            continue
        bt = props.get("node.name", "").startswith("bluez_")
        outs.append({"id": o["id"], "node": props.get("node.name"), "kind": "bluetooth" if bt else "tv",
                     "name": props.get("node.description") if bt else "TV",
                     "default": props.get("node.name") == default})
    return outs


def bluetooth_devices():
    def macs(which):
        return dict(re.findall(r"Device ([0-9A-F:]{17}) (.+)", run("bluetoothctl", "devices", which)))
    paired, connected = macs("Paired"), macs("Connected")
    return [{"mac": m, "name": n, "connected": m in connected} for m, n in paired.items()]


def sink_volume(step=None, mute=False):
    """Volume of wherever the sound goes (for a Bluetooth speaker this is the
    speaker's own volume). Returns (name, percent, muted)."""
    if mute:
        run("wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "toggle")
    elif step:
        run("wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", f"{abs(step)}%{'+' if step > 0 else '-'}")
    out = run("wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@")
    m = re.search(r"Volume: ([\d.]+)", out)
    name = next((o["name"] for o in audio_outputs() if o["default"]), "Sound")
    return name, round(float(m[1]) * 100) if m else None, "MUTED" in out


def set_sink_volume(percent):
    run("wpctl", "set-volume", "-l", "1.0", "@DEFAULT_AUDIO_SINK@", f"{max(0, min(100, int(percent))) / 100:.2f}")
    return sink_volume()


def volume_view():
    name, pct, muted = sink_volume()
    return {"output": name, "percent": pct, "muted": muted}


def toggle_output():
    """TV <-> the connected Bluetooth speaker."""
    outs = audio_outputs()
    cur = next((o for o in outs if o["default"]), None)
    other = next((o for o in outs if o is not cur and o["kind"] != (cur or {}).get("kind")), None)
    if other:
        set_output(other["id"])
    return other["name"] if other else (cur or {}).get("name", "TV")


def set_output(out_id):
    if not any(o["id"] == int(out_id) for o in audio_outputs()):
        raise FileNotFoundError(f"no audio output {out_id}")
    run("wpctl", "set-default", str(int(out_id)))
    event("audio.output", output=int(out_id))
    return {"ok": True, "outputs": audio_outputs()}


ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]|\x01|\x02")


class Bluetooth:
    """Scan, then let a person pick. bluetoothctl is driven as one interactive
    session (agent + scan in the same process): its one-shot `scan on` loses the
    agent, and the buds/speakers we want often advertise no audio class until they
    are paired, so filtering for audio up front hides exactly them (2026-10-10)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.state = {"scanning": False, "found": {}, "pairing": None, "result": None}

    def _session(self, commands, seconds, on_line=None):
        proc = subprocess.Popen(["bluetoothctl"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, bufsize=1)
        lines = []

        def reader():
            for raw in proc.stdout:
                line = ANSI.sub("", raw).strip()
                lines.append(line)
                if on_line:
                    on_line(line)
        t = threading.Thread(target=reader, daemon=True)
        t.start()
        try:
            for cmd, wait in commands:
                proc.stdin.write(cmd + "\n")
                proc.stdin.flush()
                time.sleep(wait)
            end = time.time() + seconds
            while time.time() < end and proc.poll() is None:
                time.sleep(0.5)
            proc.stdin.write("quit\n")
            proc.stdin.flush()
            proc.wait(5)
        except (OSError, subprocess.TimeoutExpired):
            proc.kill()
        return lines

    def scan(self, seconds=20):
        with self.lock:
            if self.state["scanning"] or self.state["pairing"]:
                return {"ok": False, "error": "busy"}
            self.state.update(scanning=True, found={}, result=None)
        paired = {d["mac"] for d in bluetooth_devices()}

        def poll():
            """bluetoothctl only prints [NEW] lines on a terminal; its device list is
            the reliable view, so read that while discovery runs."""
            for mac, name in re.findall(r"Device ([0-9A-F:]{17}) (.+)", run("bluetoothctl", "devices")):
                if mac in paired or re.fullmatch(r"[0-9A-F]{2}([-:][0-9A-F]{2}){5}", name.strip()):
                    continue                    # paired already, or no name yet (an address isn't a name)
                self.state["found"].setdefault(mac, {"mac": mac})["name"] = name.strip()

        def go():
            try:
                done = threading.Event()

                def poller():
                    while not done.is_set():
                        poll()
                        done.wait(2)
                threading.Thread(target=poller, daemon=True).start()
                self._session([("power on", 0.5), ("agent NoInputNoOutput", 0.3), ("default-agent", 0.3),
                               ("scan on", 0.5)], seconds)
                done.set()
                poll()
                for mac, d in list(self.state["found"].items()):    # audio first in the list
                    info = run("bluetoothctl", "info", mac)
                    d["audio"] = bool(re.search(r"Icon: audio|Audio Sink|Handsfree|Headset", info))
                event("bluetooth.scanned", found=len(self.state["found"]),
                      names=[d.get("name") for d in self.state["found"].values()])
            finally:
                self.state["scanning"] = False
        threading.Thread(target=go, daemon=True).start()
        return {"ok": True, "scanning": seconds}

    def pair(self, mac):
        if not re.fullmatch(r"[0-9A-F:]{17}", mac or ""):
            raise ValueError("bad mac")
        with self.lock:
            if self.state["pairing"]:
                return {"ok": False, "error": "already pairing"}
            self.state.update(pairing=mac, result=None)
        name = (self.state["found"].get(mac) or {}).get("name", mac)

        def go():
            try:
                out = "\n".join(self._session([("agent NoInputNoOutput", 0.3), ("default-agent", 0.3),
                                               ("scan on", 2), (f"pair {mac}", 12), (f"trust {mac}", 1),
                                               (f"connect {mac}", 8), ("scan off", 0.3)], 0))
                ok = bool(re.search(r"Connection successful|Connected: yes", out))
                paired = bool(re.search(r"Pairing successful|Paired: yes|AlreadyExists", out))
                self.state["result"] = {"mac": mac, "name": name, "ok": ok, "paired": paired}
                event("bluetooth.paired" if ok else "bluetooth.pair_failed", mac=mac, name=name,
                      paired=paired, tail=None if ok else out[-400:])
            finally:
                self.state["pairing"] = None
        threading.Thread(target=go, daemon=True).start()
        return {"ok": True, "pairing": mac}

    def view(self):
        found = sorted((d for d in self.state["found"].values() if d.get("name")),
                       key=lambda d: (not d.get("audio"), d["name"].lower()))
        return {"scanning": self.state["scanning"], "pairing": self.state["pairing"],
                "found": found, "result": self.state["result"]}


BT = Bluetooth()


def bt_connect(mac, on=True):
    if not re.fullmatch(r"[0-9A-F:]{17}", mac or ""):
        raise ValueError("bad mac")
    out = run("bluetoothctl", "connect" if on else "disconnect", mac, timeout=30)
    ok = bool(re.search(r"successful", out, re.I))
    event("bluetooth.connect" if on else "bluetooth.disconnect", mac=mac, ok=ok)
    return {"ok": ok, "output": out[-200:] if not ok else None, "outputs": audio_outputs()}


ICON_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512"><defs>
<linearGradient id="b" x1="0" y1="0" x2="1" y2="1"><stop offset="0" stop-color="#ffc552"/><stop offset=".5" stop-color="#ff7b3f"/><stop offset="1" stop-color="#d92c63"/></linearGradient>
<linearGradient id="s" x1="0" y1="0" x2="0" y2="1"><stop offset="0" stop-color="#3a2358"/><stop offset="1" stop-color="#150d26"/></linearGradient></defs>
<rect x="16" y="16" width="480" height="480" rx="112" fill="url(#b)"/>
<g fill="none" stroke="#fff" stroke-width="30" stroke-linecap="round" stroke-linejoin="round"><path d="M186 82l70 72 70-72"/><path d="M170 392l-20 38M342 392l20 38"/></g>
<rect x="72" y="146" width="368" height="252" rx="52" fill="#fff"/><rect x="104" y="178" width="304" height="188" rx="28" fill="url(#s)"/>
<path d="M224 222v100l88-50z" fill="#ffc552" stroke="#ffc552" stroke-width="22" stroke-linejoin="round"/></svg>"""

FETCHER = None
APPS = None
CATALOG = None


# ---------------------------------------------------------------- posters for the TV menu
# mpv draws images given as raw BGRA files (overlay-add), on top of the menu's ASS layer
# (osd.c renders OSDTYPE_EXTERNAL2 after EXTERNAL). Each poster is fetched once, scaled
# and converted with ffmpeg, and kept under state/posters/.
POSTER_W, POSTER_H = 240, 360          # 2 rows of 7 (2026-10-22/23: 3 rows of 10 were too small)
POSTERS = f"{STATE}/posters"


def poster_file(url):
    return f"{POSTERS}/{hashlib.sha1(url.encode()).hexdigest()[:16]}-{POSTER_W}x{POSTER_H}.bgra"


class PosterFetcher:
    """Fetches posters in the background, newest requests first; calls on_ready after each."""

    def __init__(self):
        self.want, self.busy, self.lock = [], set(), threading.Lock()
        self.on_ready = None
        for i in range(3):
            threading.Thread(target=self._work, daemon=True, name=f"poster-{i}").start()

    def ask(self, urls):
        with self.lock:
            for u in reversed(urls):
                if u and u not in self.busy and not os.path.exists(poster_file(u)):
                    if u in self.want:
                        self.want.remove(u)
                    self.want.append(u)              # newest at the end: popped first

    def _work(self):
        while True:
            with self.lock:
                u = self.want.pop() if self.want else None
                if u:
                    self.busy.add(u)
            if not u:
                time.sleep(0.2)
                continue
            try:
                os.makedirs(POSTERS, exist_ok=True)
                out = poster_file(u)
                req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0 tvd/1"})
                with urllib.request.urlopen(req, timeout=15) as r:
                    img = r.read(4 << 20)
                subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "image2pipe", "-i", "-",
                                "-vf", f"scale={POSTER_W}:{POSTER_H}:force_original_aspect_ratio=increase,"
                                       f"crop={POSTER_W}:{POSTER_H},format=bgra",
                                "-f", "rawvideo", out + ".tmp"], input=img, capture_output=True, timeout=20, check=True)
                os.replace(out + ".tmp", out)
                if self.on_ready:
                    self.on_ready()
            except Exception:  # noqa: BLE001 — no poster: the card shows its name instead
                pass
            finally:
                with self.lock:
                    self.busy.discard(u)


POSTER_Q = PosterFetcher()
MOVER = None                            # set in main()


# Browse rows kept on disk (2026-10-22): the menu opens at once from the last copy, even
# right after a restart, and a copy older than an hour is refreshed in the background.
SHELF_FRESH = 3600


def _shelf_file(genre):
    return f"browse-{re.sub(r'[^a-z0-9]+', '-', genre.lower()).strip('-')}.json" if genre else "browse.json"


def cached_shelves(genre=None):
    """(rows, age in seconds) from disk, or (None, None)."""
    c = read_json(_shelf_file(genre), None)
    if not isinstance(c, dict) or not c.get("rows"):
        return None, None
    return c["rows"], time.time() - c.get("at", 0)


def fetch_shelves(genre=None):
    rows = CATALOG.discover(genre)
    if rows:
        write_json(_shelf_file(genre), {"at": time.time(), "rows": rows})
    return rows


def warm_browse():
    """Keep Popular & new (and the first posters of every row) ready: once online, then every 6 h."""
    time.sleep(60)
    while True:
        try:
            if online():
                rows = fetch_shelves()
                POSTER_Q.ask([c.get("poster") for r in rows for c in r["titles"][:TvMenu.P_COLS * 2] if c.get("poster")])
        except Exception as e:  # noqa: BLE001 — offline or a catalog down: next round
            event("browse.warm_failed", error=str(e)[:200])
        time.sleep(6 * 3600)


# ---------------------------------------------------------------- TV menu (remote only)

# Everything the phone page does, from the remote, for when the phone is out (2026-10-10).
# Drawn by mpv (osd-overlay, ASS) over the black screen or the film. Open: ↑/↓ on the
# blank screen, or 5 / hold OK ~2 s while playing; 5 again closes it. Back goes up a level; the menu takes only
# arrows, OK, Back and numbers — colour and media keys keep their usual jobs.

# Every code a track or OpenSubtitles may use for a language (ISO 639-1, 639-2 T and B)
LANG_NAMES = {code: name for name, codes in {
    "Albanian": "sqi alb sq", "Arabic": "ara ar", "Armenian": "hye arm hy", "Azerbaijani": "aze az", "Basque": "eus baq eu",
    "Bengali": "ben bn", "Bosnian": "bos bs", "Bulgarian": "bul bg", "Burmese": "mya bur my", "Catalan": "cat ca",
    "Chinese": "zho chi zh", "Chinese (bilingual)": "zhe", "Chinese (traditional)": "zht", "Croatian": "hrv hr",
    "Czech": "ces cze cs", "Danish": "dan da", "Dutch": "nld dut nl", "English": "eng en", "Esperanto": "epo eo",
    "Estonian": "est et", "Finnish": "fin fi", "French": "fra fre fr", "Galician": "glg gl", "Georgian": "kat geo ka",
    "German": "deu ger de", "Greek": "ell gre el", "Hebrew": "heb he", "Hindi": "hin hi", "Hungarian": "hun hu",
    "Icelandic": "isl ice is", "Indonesian": "ind id", "Italian": "ita it", "Japanese": "jpn ja", "Kannada": "kan kn",
    "Kazakh": "kaz kk", "Khmer": "khm km", "Korean": "kor ko", "Kurdish": "kur ku", "Latvian": "lav lv",
    "Lithuanian": "lit lt", "Macedonian": "mkd mac mk", "Malay": "msa may ms", "Malayalam": "mal ml", "Mongolian": "mon mn",
    "Montenegrin": "mne cnr", "Norwegian": "nor nob nno no nb nn", "Persian": "fas per fa", "Polish": "pol pl",
    "Portuguese": "por pt", "Portuguese (BR)": "pob", "Romanian": "ron rum ro", "Russian": "rus ru", "Serbian": "srp scc sr",
    "Sinhala": "sin si", "Slovak": "slk slo sk", "Slovenian": "slv sl", "Spanish": "spa es", "Spanish (EU)": "spn",
    "Spanish (LA)": "spl", "Swahili": "swa sw", "Swedish": "swe sv", "Tagalog": "tgl tl", "Tamil": "tam ta",
    "Telugu": "tel te", "Thai": "tha th", "Turkish": "tur tr", "Ukrainian": "ukr uk", "Urdu": "urd ur",
    "Uzbek": "uzb uz", "Vietnamese": "vie vi"}.items() for code in codes.split()}

KEYBOARDS = {
    "abc": ["abcdefghij", "klmnopqrst", "uvwxyz.-_@"],
    "ABC": ["ABCDEFGHIJ", "KLMNOPQRST", "UVWXYZ.-_@"],
    "#+=": ["1234567890", "!#$%&*()+=", "?/\\:;'\",<>", "[]{}^~|`"],
}
KB_CONTROLS = ["Shift", "#+=", "Space", "Delete", "Done"]
KB_COLS = 10                                    # one grid: a letter is 1 column, a control 2
# The remote's media keys on every keyboard (2026-10-29, asked: deleting meant Back or a trip to
# the bottom row): ⏪ delete (held: on), ⏩ space, ■ clear, ▶/⏸ Done. Back always leaves.
KB_MEDIA = ("rewind", "fastforward", "stop", "play", "pause")


def kb_rows(kb):
    """The keyboard as rows of (key, first column, span) on the shared 10-column grid."""
    rows = [[(ch, c, 1) for c, ch in enumerate(r)] for r in KEYBOARDS[kb]]
    return rows + [[(k, 2 * c, 2) for c, k in enumerate(KB_CONTROLS)]]


def kb_at(row, col):
    """The key in row covering grid column col (a short row: its last key)."""
    return next((k for k in row if k[1] <= col < k[1] + k[2]), row[-1])


def ass_text(t):
    t = re.sub(r"\s+", " ", str(t))
    return t.replace("\\", "\\\\").replace("{", "\\{").replace("}", "\\}")


def ep_code(e):
    return f"S{e['season']}E{e['episode']:02d}"


def cont_right(c):
    """A Continue Watching row's right side: where you are, or that it's the next one."""
    if c.get("next"):
        return "next episode"
    return fmt_time(c["position"]) + (f" / {fmt_time(c['duration'])}" if c.get("duration") else "")


def fmt_size(n):
    return f"{n / 1e9:.1f} GB" if n and n >= 1e9 else f"{n / 1e6:.0f} MB" if n else ""


class Screen:
    """One menu page: a list of items (label, right-hand text, action) or a keyboard."""

    def __init__(self, title, items=None, hint=None, note=None, kind="list", on_text=None, text="", secret=False):
        self.title, self.items, self.hint, self.note = title, items or [], hint, note
        self.kind, self.on_text, self.text, self.secret = kind, on_text, text, secret
        self.sel, self.top = 0, 0
        self.kb, self.row, self.col = "abc", 0, 0
        self.suggest, self.results, self.rsel, self.in_results, self.gen = None, None, 0, False, 0
        self.done_label = "Done"
        self.on_lr = None                       # left/right do this instead of paging
        self.on_stop = None                     # ■ does this here (else it stops the film)
        self.rebuild = None                     # fn() redrawing this page after a change under it


def item(label, action=None, right="", header=False, more=None):
    """A menu row. more: what holding OK on it opens (its options page)."""
    return {"label": label, "action": action, "right": right, "header": header, "more": more}


class TvMenu:
    ROWS = 11                                   # list rows on screen
    IDLE_CLOSE = 180                            # seconds without a key

    def __init__(self, player, cec):
        self.player, self.cec = player, cec
        self.stack = []
        self.lock = threading.RLock()
        self.last_key = 0
        threading.Thread(target=self._idle, daemon=True, name="menu-idle").start()

    @property
    def is_open(self):
        return bool(self.stack)

    # -- drawing
    def _draw(self):
        if not self.stack or self.stack[-1].kind != "posters":
            self._show_posters({})                  # images only belong to the poster screen
        if not self.stack:
            return self._overlay("none", "")
        s = self.stack[-1]
        if s.kind == "posters":
            return self._draw_posters(s)
        x0, x1, y0, y1 = (110, 1810, 90, 990) if s.kind == "keyboard" and s.suggest else (300, 1620, 110, 970)
        ev = [f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H101010&\\1a&H18&\\p1}}m {x0} {y0} l {x1} {y0} {x1} {y1} {x0} {y1}{{\\p0}}",
              f"{{\\an7\\pos({x0 + 40},{y0 + 26})\\fs54\\b1\\bord0\\shad0\\1c&HFFFFFF&}}{ass_text(s.title)}"]
        y = y0 + 110
        if s.note:
            for line in s.note.split("\n"):
                ev.append(f"{{\\an7\\pos({x0 + 40},{y})\\fs32\\bord0\\shad0\\1c&HB0B0B0&}}{ass_text(line)}")
                y += 44
            y += 10
        if s.kind == "keyboard":
            ev += self._draw_keyboard(s, x0, y)
        elif not s.items:
            ev.append(f"{{\\an7\\pos({x0 + 40},{y})\\fs38\\bord0\\shad0\\1c&H909090&}}{ass_text(s.hint or 'Loading…')}")
        else:
            rows = max(3, self.ROWS - (y - (y0 + 110)) // 62)
            s.top = min(max(s.top, s.sel - rows + 1), s.sel)
            for i, it in enumerate(s.items[s.top:s.top + rows], s.top):
                if i == s.sel:
                    ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&HD07A2A&\\p1}}m {x0 + 24} {y - 6} l {x1 - 24} {y - 6} {x1 - 24} {y + 50} {x0 + 24} {y + 50}{{\\p0}}")
                col = "&H3DA3E8&" if it.get("header") else "&HFFFFFF&" if it.get("action") else "&H909090&"
                ev.append(f"{{\\an7\\pos({x0 + 44},{y})\\fs38\\bord0\\shad0\\1c{col}}}{ass_text(it['label'][:62])}")
                if it.get("right"):
                    ev.append(f"{{\\an9\\pos({x1 - 44},{y + 2})\\fs32\\bord0\\shad0\\1c&HD8D8D8&}}{ass_text(it['right'])}")
                y += 62
            if len(s.items) > rows:
                ev.append(f"{{\\an9\\pos({x1 - 40},{y0 + 36})\\fs30\\bord0\\shad0\\1c&H909090&}}{s.sel + 1} / {len(s.items)}")
        hint = ("OK play   ·   Back go back" if s.on_stop else "OK play   ·   ■ Stop for more (Delete…)   ·   Back go back")
        hint = (hint if any(it.get("more") for it in s.items)
                else "OK select   ·   Back go back   ·   5 close") if s.kind == "list" else \
            f"◀◀ delete   ·   ▶▶ space   ·   ■ clear   ·   ▶ {(s.done_label or 'Done').lower()}   ·   Back leaves" \
            + ("   ·   → off the right edge: results" if s.suggest else "")
        ev.append(f"{{\\an1\\pos({x0 + 40},{y1 - 24})\\fs28\\bord0\\shad0\\1c&H909090&}}{hint}")
        self._overlay("ass-events", "\n".join(ev))

    def _draw_keyboard(self, s, x0, y):
        shown = "•" * len(s.text) if s.secret else s.text
        kx0, cw, gap, kh = x0 + 50, 100, 10, 78         # a grid column: 100 px + 10 px gap
        width = KB_COLS * (cw + gap) - gap
        ev = [f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H303030&\\p1}}m {kx0} {y - 6} l {kx0 + width} {y - 6} {kx0 + width} {y + 60} {kx0} {y + 60}{{\\p0}}",
              f"{{\\an7\\pos({kx0 + 16},{y})\\fs44\\bord0\\shad0\\1c&HFFFFFF&}}{ass_text(shown[-44:])}_"]
        y += 96
        top = y
        rows = kb_rows(s.kb)
        cur = kb_at(rows[min(s.row, len(rows) - 1)], s.col)
        for r, row in enumerate(rows):
            ctl = r == len(rows) - 1
            for key in row:
                k, c, span = key
                kx, w = kx0 + c * (cw + gap), span * cw + (span - 1) * gap
                on = not s.in_results and r == s.row and key == cur
                ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c{'&HD07A2A&' if on else '&H4A4A4A&' if ctl else '&H383838&'}\\p1}}"
                          f"m {kx} {y} l {kx + w} {y} {kx + w} {y + kh} {kx} {y + kh}{{\\p0}}")
                label = {"Shift": "abc" if s.kb == "ABC" else "ABC", "#+=": "abc" if s.kb == "#+=" else "#+=",
                         "Delete": "⌫ Delete", "Done": s.done_label}.get(k, k) if ctl else k
                ev.append(f"{{\\an5\\pos({kx + w // 2},{y + kh // 2})\\fs{34 if ctl else 44}\\bord0\\shad0\\1c&HFFFFFF&}}{ass_text(label)}")
            y += kh + 12
        if s.suggest:                                   # live results, right of the keyboard
            rx, rw = kx0 + width + 40, 1810 - 40 - (kx0 + width + 40)
            ev.append(f"{{\\an7\\pos({rx},{top - 96})\\fs30\\bord0\\shad0\\1c&H909090&}}Results")
            if s.results is None:
                msg = "Type a few letters" if len(s.text.strip()) < 2 else "Searching…"
                ev.append(f"{{\\an7\\pos({rx},{top})\\fs34\\bord0\\shad0\\1c&H909090&}}{msg}")
            elif not s.results:
                ev.append(f"{{\\an7\\pos({rx},{top})\\fs34\\bord0\\shad0\\1c&H909090&}}Nothing found yet")
            for i, res in enumerate((s.results or [])[:7]):
                ry = top + i * 64
                if s.in_results and i == s.rsel:
                    ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&HD07A2A&\\p1}}m {rx - 12} {ry - 6} l {rx + rw} {ry - 6} {rx + rw} {ry + 54} {rx - 12} {ry + 54}{{\\p0}}")
                ev.append(f"{{\\an7\\pos({rx},{ry})\\fs34\\bord0\\shad0\\1c&HFFFFFF&}}{ass_text(res['label'][:24])}")
                if res.get("right"):
                    ev.append(f"{{\\an9\\pos({rx + rw - 8},{ry + 4})\\fs26\\bord0\\shad0\\1c&HB0B0B0&}}{ass_text(res['right'])}")
        return ev

    # -- poster rows (Browse): 3 rows of 10 on screen, ▲▼ rows, ◀▶ along a row, OK opens
    P_COLS, P_ROWS, P_X0, P_Y0, P_STEP, P_ROW_H = 7, 2, 54, 160, 262, 422

    def _show_posters(self, want):
        """want: {overlay id: (file, x, y)}. Sends only what changed."""
        shown = getattr(self, "shown_posters", {})
        try:
            for oid in [o for o in shown if o not in want]:
                self.player.mpv.cmd("overlay-remove", oid)
            for oid, spec in want.items():
                if shown.get(oid) != spec:
                    f, x, y = spec
                    self.player.mpv.cmd("overlay-add", oid, x, y, f, 0, "bgra", POSTER_W, POSTER_H, POSTER_W * 4)
        except Exception:  # noqa: BLE001 — mpv restarting: the next draw puts them back
            want = {}
        self.shown_posters = dict(want)

    def _draw_posters(self, s):
        x0, x1, y0, y1 = 20, 1900, 30, 1050      # nearly full width: 7 posters a row (2026-10-23)
        ev = [f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H101010&\\1a&H10&\\p1}}m {x0} {y0} l {x1} {y0} {x1} {y1} {x0} {y1}{{\\p0}}",
              f"{{\\an7\\pos({self.P_X0},{y0 + 22})\\fs46\\b1\\bord0\\shad0\\1c&HFFFFFF&}}{ass_text(s.title)}"]
        want = {}
        if not s.rows:
            ev.append(f"{{\\an7\\pos({self.P_X0},{self.P_Y0})\\fs38\\bord0\\shad0\\1c&H909090&}}{ass_text(s.hint or 'Nothing here')}")
        else:
            card = s.rows[s.pr]["cards"][s.pc]
            bits = [str(card.get("year") or "")[:9], "Series" if card.get("type") == "series" else "Film",
                    f"★ {card['rating']}" if card.get("rating") else ""]
            ev.append(f"{{\\an7\\pos({self.P_X0},{y0 + 82})\\fs34\\bord0\\shad0\\1c&HFFFFFF&}}{ass_text((card.get('name') or '')[:60])}"
                      f"{{\\1c&HB0B0B0&}}   {ass_text('  ·  '.join(b for b in bits if b))}")
            urls = []
            for vi, ri in enumerate(range(s.ptop, min(len(s.rows), s.ptop + self.P_ROWS))):
                row = s.rows[ri]
                ry = self.P_Y0 + vi * self.P_ROW_H
                ev.append(f"{{\\an7\\pos({self.P_X0},{ry})\\fs30\\b1\\bord0\\shad0\\1c{'&H3DA3E8&' if ri == s.pr else '&HD0D0D0&'}}}"
                          f"{ass_text(row['name'])}{{\\b0\\1c&H909090&}}  ·  {len(row['cards'])}")
                py = ry + 42
                for vj, ci in enumerate(range(row["off"], min(len(row["cards"]), row["off"] + self.P_COLS))):
                    c = row["cards"][ci]
                    px = self.P_X0 + vj * self.P_STEP
                    if ri == s.pr and ci == s.pc:          # a frame around the chosen one (outside the image)
                        b, t = 7, 5
                        for (ax, ay, bx, by) in ((px - b, py - b, px + POSTER_W + b, py - b + t), (px - b, py + POSTER_H + b - t, px + POSTER_W + b, py + POSTER_H + b),
                                                 (px - b, py - b, px - b + t, py + POSTER_H + b), (px + POSTER_W + b - t, py - b, px + POSTER_W + b, py + POSTER_H + b)):
                            ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H2A7AD0&\\p1}}m {ax} {ay} l {bx} {ay} {bx} {by} {ax} {by}{{\\p0}}")
                    f = poster_file(c["poster"]) if c.get("poster") else None
                    if f and os.path.exists(f):
                        want[1 + vi * self.P_COLS + vj] = (f, px, py)
                    else:                                  # until the poster lands: its name in a box
                        if c.get("poster"):
                            urls.append(c["poster"])
                        ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H303030&\\p1}}m {px} {py} l {px + POSTER_W} {py} {px + POSTER_W} {py + POSTER_H} {px} {py + POSTER_H}{{\\p0}}")
                        ev.append(f"{{\\an8\\pos({px + POSTER_W // 2},{py + 80})\\fs24\\q0\\bord0\\shad0\\1c&HD0D0D0&}}{ass_text((c.get('name') or '')[:40])}")
            # what's on screen now, then the next row and the next page along this one
            nxt = [c.get("poster") for ri in range(s.ptop + self.P_ROWS, min(len(s.rows), s.ptop + self.P_ROWS + 1))
                   for c in s.rows[ri]["cards"][:self.P_COLS]]
            row = s.rows[s.pr]
            nxt += [c.get("poster") for c in row["cards"][row["off"] + self.P_COLS:row["off"] + 2 * self.P_COLS]]
            POSTER_Q.ask(urls + [u for u in nxt if u])
        ev.append(f"{{\\an1\\pos({x0 + 60},{y1 - 18})\\fs28\\bord0\\shad0\\1c&H909090&}}"
                  "◀ ▶ along a row   ·   ▲ ▼ rows   ·   OK open   ·   Back go back")
        self._overlay("ass-events", "\n".join(ev))
        self._show_posters(want)

    def _poster_key(self, s, name):
        if name == "back":
            self.pop()
            return True
        if name == "5":
            self.close()
            return True
        if not s.rows:
            return True
        row = s.rows[s.pr]
        if name in ("left", "right"):
            s.pc = max(0, min(len(row["cards"]) - 1, s.pc + (1 if name == "right" else -1)))
        elif name in ("up", "down"):
            col = s.pc - row["off"]                        # keep the column on screen
            s.pr = max(0, min(len(s.rows) - 1, s.pr + (1 if name == "down" else -1)))
            row = s.rows[s.pr]
            s.pc = min(len(row["cards"]) - 1, row["off"] + col)
        elif name in ("ok", "ok_held"):
            if name == "ok":
                self.title_page(row["cards"][s.pc])
            return True
        else:
            return True
        row["off"] = min(max(row["off"], s.pc - self.P_COLS + 1), s.pc)
        s.ptop = min(max(s.ptop, s.pr - self.P_ROWS + 1), s.pr)
        self._draw()
        return True

    def posters_landed(self):
        """A poster finished downloading: redraw the poster screen (at most ~3 times a second)."""
        with self.lock:
            if not self.stack or self.stack[-1].kind != "posters" or getattr(self, "redraw_due", False):
                return
            self.redraw_due = True

        def later():
            time.sleep(0.35)
            with self.lock:
                self.redraw_due = False
                if self.stack and self.stack[-1].kind == "posters":
                    self._draw()
        threading.Thread(target=later, daemon=True).start()

    def browse_page(self, genre=None):
        title = f"Browse · {genre}" if genre else "Browse"

        def screen(shelves):
            s = Screen(title, kind="posters", hint="The catalogs didn't answer — try again in a moment")
            s.rows = [{"name": sh["shelf"], "cards": sh["titles"], "off": 0} for sh in shelves if sh.get("titles")]
            s.pr = s.pc = s.ptop = 0
            return s
        rows, age = cached_shelves(genre)
        if rows is None:                         # never fetched: wait for the catalogs once
            return self.load(title, lambda: screen(fetch_shelves(genre)), note="Asking the catalogs…")
        s = screen(rows)
        self.push(s)
        if age > SHELF_FRESH:                    # shown at once; newer rows slot in when they come

            def refresh():
                try:
                    fresh = screen(fetch_shelves(genre))
                except Exception:  # noqa: BLE001 — offline: the saved rows stay
                    return
                with self.lock:
                    if not fresh.rows:
                        return
                    cur = s.rows[s.pr]["cards"][s.pc].get("id") if s.rows else None
                    s.rows = fresh.rows          # keep the place: same row, same title if still there
                    s.pr = min(s.pr, len(s.rows) - 1)
                    ids = [c.get("id") for c in s.rows[s.pr]["cards"]]
                    s.pc = ids.index(cur) if cur in ids else min(s.pc, len(ids) - 1)
                    s.rows[s.pr]["off"] = max(0, s.pc - self.P_COLS + 1)
                    s.ptop = min(s.ptop, s.pr)
                    if self.stack and self.stack[-1] is s:
                        self._draw()
            threading.Thread(target=refresh, daemon=True, name="browse-refresh").start()

    def genres_page(self):
        def page():
            return Screen("Browse by genre", [item(g, lambda g=g: self.browse_page(g)) for g in CATALOG.genres()],
                          hint="No genres listed")
        self.load("Browse by genre", page)

    def _overlay(self, fmt, data):
        try:
            self.player.mpv.cmd("osd-overlay", 61, fmt, data, 1920, 1080, 5)
        except Exception:  # noqa: BLE001 — mpv restarting: the next key redraws
            pass

    # -- navigation
    def open(self):
        with self.lock:
            self.last_key = time.time()
            self.stack = [self._main()]
            event("menu.open")
            self._draw()

    def open_to(self, page):
        """A shortcut key: straight to a page, with the main menu under it (Back goes there)."""
        with self.lock:
            self.open()
            page()

    def search_keyboard(self):
        self.push(self.keyboard("Search", self.search, suggest=self._suggest, done="Search"))

    def close(self):
        with self.lock:
            self.stack = []
            self._draw()

    def push(self, screen):
        with self.lock:
            self.stack.append(screen)
            self._draw()

    def replace(self, old, screen):
        with self.lock:
            if old in self.stack:
                self.stack[self.stack.index(old)] = screen
                self._draw()

    def pop(self):
        with self.lock:
            self.stack.pop()
            self._draw()

    def load(self, title, fn, note=None):
        """Push a 'Loading…' page and fill it from a thread (catalog, scans, connects)."""
        placeholder = Screen(title, note=note)
        self.push(placeholder)

        def work():
            try:
                screen = fn()
            except Exception as e:  # noqa: BLE001 — show it, don't die
                screen = Screen(title, [item("Back", self.pop)], note=f"Couldn't: {e}")
            self.replace(placeholder, screen)
        threading.Thread(target=work, daemon=True, name="menu-load").start()

    def _idle(self):
        while True:
            time.sleep(5)
            if self.stack and time.time() - self.last_key > self.IDLE_CLOSE:
                self.close()

    def key(self, name):
        """Returns True if the menu used the key (the caller then does nothing else)."""
        with self.lock:
            if not self.stack:
                return False
            if name == "stop" and self.stack[-1].on_stop:
                self.last_key = time.time()
                self.stack[-1].on_stop()
                return True
            top = self.stack[-1]
            if name == "stop" and top.kind == "list" and top.items and top.items[top.sel].get("more"):
                self.last_key = time.time()         # the TV sends no hold: ■ opens a row's options
                top.items[top.sel]["more"]()
                return True
            s = self.stack[-1]
            if s.kind == "keyboard" and name in KB_MEDIA:
                self.last_key = time.time()         # typing: the media keys are the keyboard's
                self._kb_key(s, name)
                return True
            if name not in ("up", "down", "left", "right", "ok", "ok_held", "back") and not (name or "").isdigit():
                return False                    # colour + media keys keep their jobs
            self.last_key = time.time()
            if s.kind == "posters":
                return self._poster_key(s, name)
            if s.kind == "keyboard":
                self._kb_key(s, name)
            elif name == "5":                   # 5 opens it during a film, so 5 closes it too
                self.close()
                return True
            elif name == "back":
                self.pop()
                return True
            elif name in ("up", "down") and s.items:
                for _ in s.items:                   # headings ("Season 2") are passed over
                    s.sel = (s.sel + (1 if name == "down" else -1)) % len(s.items)
                    if not s.items[s.sel].get("header"):
                        break
            elif name in ("left", "right") and s.on_lr:
                s.on_lr(name)
            elif name in ("left", "right") and s.items:      # page through long lists
                s.sel = max(0, min(len(s.items) - 1, s.sel + (self.ROWS if name == "right" else -self.ROWS)))
            elif name.isdigit() and s.items:
                n = int(name) or 10
                if n <= len(s.items):
                    s.sel = n - 1
            elif name == "ok_held":                 # OK still down: the row's options instead
                pd, self.pending = getattr(self, "pending", None), None
                if pd and pd[0] is s and s.items[pd[1]].get("more"):
                    s.items[pd[1]]["more"]()
                return True
            elif name == "ok" and s.items and s.items[s.sel].get("more"):
                # a tap plays, a hold opens the options: wait to see which (the TV
                # repeats a held key as fresh presses)
                pd = self.pending = (s, s.sel)
                threading.Timer(0.9, self._ok_settled, args=(pd,)).start()
                return True
            elif name == "ok" and s.items:
                act = s.items[s.sel].get("action")
                if act:
                    try:
                        act()
                    except Exception as e:  # noqa: BLE001
                        event("menu.error", error=f"{type(e).__name__}: {e}")
                        self.push(Screen("Something went wrong", [item("Back", self.pop)], note=str(e)))
                    return True
            self._draw()
            return True

    def _ok_settled(self, pd):
        with self.lock:
            if getattr(self, "pending", None) is not pd:
                return                              # held (options opened) or superseded
            self.pending = None
            act = pd[0].items[pd[1]].get("action")
        if act:
            try:
                act()
            except Exception as e:  # noqa: BLE001
                event("menu.error", error=f"{type(e).__name__}: {e}")

    def changed(self, depth, text):
        """Something under the menu changed: drop `depth` pages, redraw the list below, say it."""
        with self.lock:
            for _ in range(depth):
                if self.stack:
                    self.stack.pop()
            top = self.stack[-1] if self.stack else None
        if top and top.rebuild:
            top.rebuild()
        else:
            self._draw()
        self.cec._osd(text, 2500)

    def item_options(self, key, name):
        """Hold OK on a film or an episode: play / start over / watched / skip / delete."""
        p = self.player
        m = p.marks.get(key) or {}
        pos, done = m.get("position") or 0, bool(m.get("finished"))
        resume = not done and pos > 30
        items = [item(f"▶ Resume from {fmt_time(pos)}" if resume else "▶ Play", lambda: self.play(key))]
        if resume or done:
            items.append(item("Start over", lambda: self.play(key, start=0)))

        def watched():
            p.set_watched(key, not done)
            self.changed(1, f"{name}: {'unwatched' if done else 'watched'}")
        items.append(item("Mark unwatched" if done else "✓ Mark watched", watched))
        v = FETCHER.by_key(key) if FETCHER else None
        if v and v.get("pack") and v.get("state") == "fetching" and (FETCHER.live(v).get("progress") or 0) < 1:
            def skip():
                FETCHER.set_skip(v["hash"], v["episode"], True, why="remote menu")
                self.changed(1, f"Skipped {name} — Downloads to get it back")
            items.append(item("✕ Skip this episode (stop downloading it)", skip))
        if True:                                 # plug-in disks are writable since 2026-10-22
            def delete():
                try:
                    delete_item(p, key, why="remote menu")
                except Exception as e:  # noqa: BLE001
                    return self.changed(2, f"Couldn't delete: {e}")
                self.changed(2, f"Deleted {name}")
            items.append(item("Delete from the TV…", lambda: self.push(Screen(
                f"Delete {name}?", [item("No, keep it", self.pop), item("Yes, delete it for good", delete)],
                note="The file is removed from the TV box. This can't be undone."))))
        self.push(Screen(name, items, note=f"On the plugged-in drive {disk_of(key)}" if disk_of(key) else None))

    def _kb_key(self, s, name):
        rows = kb_rows(s.kb)
        s.row = min(s.row, len(rows) - 1)
        before = s.text
        if s.in_results:                                # the results column
            n = len(s.results or [])
            if name in ("up", "down") and n:
                s.rsel = (s.rsel + (1 if name == "down" else -1)) % min(n, 7)
            elif name == "left":
                s.in_results = False
            elif name == "ok" and n:
                act = s.results[s.rsel].get("action")
                if act:
                    return act()
            elif name == "back":
                s.in_results = False
            self._draw()
            return
        row = rows[s.row]
        key = kb_at(row, s.col)
        if name == "back":                              # always out (2026-10-29: it deleted first,
            return self.pop()                           # so leaving took a press per letter)
        elif name == "rewind":
            s.text = s.text[:-1]
        elif name == "fastforward":
            s.text += " "
        elif name == "stop":
            s.text = ""
        elif name in ("play", "pause"):
            return s.on_text(s.text)
        elif name.isdigit():
            s.text += name
        elif name in ("up", "down"):                    # straight up/down: the column is kept
            s.row = (s.row + (1 if name == "down" else -1)) % len(rows)
        elif name in ("left", "right"):
            i = row.index(key) + (1 if name == "right" else -1)
            if name == "right" and i >= len(row) and s.suggest and s.results:
                s.in_results, s.rsel = True, min(s.rsel, len(s.results) - 1)
            else:
                k = row[i % len(row)]
                s.col = k[1] + (k[2] - 1 if name == "left" and i < 0 else 0)
        elif name == "ok":
            if s.row < len(rows) - 1:
                s.text += key[0]
            else:
                k = key[0]
                if k == "Shift":
                    s.kb = "abc" if s.kb == "ABC" else "ABC"
                elif k == "#+=":
                    s.kb = "abc" if s.kb == "#+=" else "#+="
                elif k == "Space":
                    s.text += " "
                elif k == "Delete":
                    s.text = s.text[:-1]
                elif k == "Done":
                    return s.on_text(s.text)
                s.row = len(kb_rows(s.kb)) - 1          # stay on the controls row in the new layout
        if s.text != before:
            self._typed(s)
        self._draw()

    # -- pages
    def _main(self):
        p = self.player
        now = []
        if p.session.get("state") in ("playing", "paused"):
            now = [item("Subtitles", self.subs_page, right=self._current_sub()),
                   item("Audio language", self.audio_page)]
            show = show_dir(p.session.get("key") or "")
            if show:                             # an episode: its show's list, right here
                now.insert(0, item("Episodes", lambda: self.episodes_page(show), right=p.session.get("name") or ""))
            elif playlist(p.session.get("key") or ""):   # an album's or a folder's videos (2026-10-23)
                album = (p.session.get("key") or "").startswith("url:")
                now.insert(0, item("This album" if album else "This folder", self.playlist_page,
                                   right=p.session.get("name") or ""))
        # Five things on a blank screen (2026-10-22: thirteen was too many): what's on,
        # then Continue / Search / Browse / Library / Settings; the rest one level down.
        # Back (or 5) on this page closes the menu.
        downloading = sum(1 for r in (FETCHER.status() if FETCHER else []) if r["state"] == "fetching" and not r["paused"])
        on = p.session.get("state") in ("playing", "paused")     # which shortcut keys apply right now
        key_for = {"search": "8" if on else "◀", "browse": "7" if on else "▶", "library": ""}
        return Screen("Pi TV", now + [
            item("Continue watching", self.continue_page, right=str(len(p.continue_list()) or "")),
            item("Search", self.search_keyboard, right=key_for["search"]),
            item("Browse", right=key_for["browse"], action=lambda: self.push(Screen("Browse", [
                item("Popular & new", lambda: self.browse_page(), right="films and series"),
                item("By genre", self.genres_page)]))),
            item("Library", self.library_page, right=f"⬇ {downloading} downloading" if downloading else key_for["library"]),
            *([item("Apps", self.apps_page, right=" · ".join(a["name"] for a in APPS.available().values()) + "   9")]
              if APPS and APPS.available() else []),
            item("Settings", self.settings_page, right=read_json("net.json", {}).get("wifi") or ""),
        ])

    def apps_page(self):
        """Other programs on the screen (2026-10-26). mpv steps aside while one is open."""
        items = []
        for k, a in APPS.available().items():
            items.append(item(a["name"], lambda k=k: threading.Thread(target=APPS.open, args=(k,), daemon=True).start(),
                              right="open — back to it at once" if APPS.running == k else ""))
            if APPS.running == k:
                items.append(item(f"Close {a['name']}", lambda: (APPS.close("remote menu"), self.pop()),
                                  right="frees its memory"))
        self.push(Screen("Apps", items, note="9 switches between Pi TV and the app; 5 — or Back on its home screen — comes back too.\n"
                                             "An app you leave stays open for 30 min."))

    def settings_page(self):
        """Wi-Fi, Sound, Restart, Shut down, with the box's vitals as the note (the TV box
        page held only Restart and Shut down; folded in 2026-10-23)."""
        h = health(self.player.mpv.connected.is_set(), self.cec)
        st = os.statvfs(ROOT)
        net = read_json("net.json", {})
        note = "\n".join([
            f"Internet: {'yes' if NET.get('ok') else 'no'}   ·   phone remote: {NET.get('addr') or '—'}",
            f"Temperature {h.get('tempC')} °C   ·   free space {fmt_size(st.f_bavail * st.f_frsize)}",
        ])
        self.push(Screen("Settings", [
            item("Wi-Fi", self.wifi_page, right=net.get("wifi") or ""),
            item("Sound", self.sound_page),
            item("Restart", lambda: self.confirm("Restart the TV box?", "Restart", lambda: power("reboot"))),
            item("Shut down", lambda: self.confirm("Shut down the TV box?", "Shut down", lambda: power("off"),
                                                   note="To turn it back on, press the button on the Pi")),
        ], note=note))

    # subtitles + audio language for what's playing
    def _tracks(self, kind):
        return [t for t in self.player.mpv.get("track-list", []) or [] if t.get("type") == kind]

    @staticmethod
    def _track_name(t):
        lang = LANG_NAMES.get((t.get("lang") or "").lower(), t.get("lang") or "")
        bits = [lang, t.get("title") or "", "forced" if t.get("forced") else "", "downloaded" if t.get("external") else ""]
        out, seen = [], set()
        for b in bits:                           # "English · English" → "English"
            if b and b.lower() not in seen:
                out.append(b)
                seen.add(b.lower())
        return " · ".join(out) or f"Track {t['id']}"

    def _current_sub(self):
        try:
            on = [t for t in self._tracks("sub") if t.get("selected")]
        except Exception:  # noqa: BLE001
            return ""
        return self._track_name(on[0]) if on else "off"

    def subs_page(self):
        self.push(self._subs_screen())

    def _subs_screen(self):
        p = self.player
        tracks = self._tracks("sub")
        on = next((t for t in tracks if t.get("selected")), None)
        delay = p.mpv.get("sub-delay", 0) or 0

        def pick(value):
            p.ctl("sub", value)
            self.close()
        items = [item("Off", lambda: pick("no"), right="" if on else "on")]
        items += [item(self._track_name(t), lambda t=t: pick(str(t["id"])), right="on" if t is on else "") for t in tracks]

        def timing(v):
            p.ctl("subdelay", v)
            s = self._subs_screen()
            s.sel = self.stack[-1].sel
            self.stack[-1] = s
            self._draw()
        if delay:
            items.append(item(f"Timing: reset ({delay:+.1f} s → 0)", lambda: timing("0")))
        items.append(item("Download subtitles…", self.subs_download))
        note = (f"Now: {self._track_name(on) if on else 'off'}" + (f"   ·   timing {delay:+.1f} s" if delay else "")
                + "\n◀ ▶  subtitles earlier / later")
        scr = Screen("Subtitles", items, note=note)
        scr.on_lr = lambda name: timing("-0.5" if name == "left" else "+0.5")
        return scr

    def subs_download(self, lang=None):
        key = self.player.session.get("key")

        def page():
            r = find_subs(key, CATALOG.cfg, lang, player=self.player)
            items = [item(f"{LANG_NAMES.get(x['lang'], x['lang'])} · {x.get('release') or ''}",
                          lambda x=x: self._subs_install(key, x), right=x.get("match") or "") for x in r["subs"]]
            if r["langs"]:
                items.insert(0, item("Language…", lambda: self.push(Screen("Subtitle language", [
                    item(x["name"], lambda c=x["lang"]: self.subs_download(c), right=str(x["n"])) for x in r["langs"]])),
                    right=LANG_NAMES.get(lang, lang) if lang else "all"))
            s = Screen("Download subtitles", items, hint="None found for this video",
                       note="Best match for this release first")
            s.sel = 1 if r["subs"] else 0
            return s
        self.load("Download subtitles", page, note="Searching…")

    def _subs_install(self, key, sub):
        def page():
            install_sub(key, sub, self.player)
            self.close()
            self.cec._osd(f"Subtitles: {LANG_NAMES.get(sub['lang'], sub['lang'])}", 2500)
            return Screen("Subtitles")
        self.load("Download subtitles", page, note="Downloading…")

    def audio_page(self):
        p = self.player

        def pick(t):
            p.ctl("aud", str(t["id"]))
            self.close()
        tracks = self._tracks("audio")
        items = [item(self._track_name(t) + (f" · {t['demux-channel-count']} ch" if t.get("demux-channel-count") else ""),
                      lambda t=t: pick(t), right="on" if t.get("selected") else "") for t in tracks]
        self.push(Screen("Audio language", items, note="Only one audio track" if len(tracks) == 1 else None))

    def keyboard(self, title, on_text, secret=False, note=None, suggest=None, done="Done"):
        """An on-screen keyboard. suggest(text) -> [item] fills a results column as you
        type (OK on one runs its action); done labels the bottom-right key."""
        s = Screen(title, kind="keyboard", on_text=on_text, secret=secret, note=note)
        s.suggest, s.done_label = suggest, done
        return s

    def _typed(self, s):
        """The text changed: look up results after a short pause (newest typing wins)."""
        s.results, s.rsel, s.in_results = None, 0, False
        if not s.suggest:
            return
        s.gen += 1
        gen, q = s.gen, s.text.strip()
        if len(q) < 2:
            return

        def work():
            time.sleep(0.6)
            if s.gen != gen:
                return
            try:
                res = s.suggest(q)
            except Exception:  # noqa: BLE001 — offline: just no results
                res = []
            with self.lock:
                if s.gen == gen:
                    s.results = res
                    if self.stack and self.stack[-1] is s:
                        self._draw()
        threading.Thread(target=work, daemon=True, name="kb-suggest").start()

    def play(self, key, start=None):
        self.close()
        self.player.play(key, why="remote menu", start=start)

    def continue_page(self, sel=0):
        cont = self.player.continue_list()
        items = [item(c["name"], lambda k=c["key"]: self.play(k), right=cont_right(c),
                      more=lambda k=c["key"], n=c["name"]: self.item_options(k, n)) for c in cont]
        dirs = {show_dir(c["key"]) for c in cont} - {None}
        if dirs:                                 # the shows on the list: any episode of them
            def which():
                shows = [sh for sh in library_groups(self.player.marks)[0] if sh["dir"] in dirs]
                self.push(Screen("Which show?", [item(sh["name"], lambda d=sh["dir"]: self.episodes_page(d),
                                                      right=f"{len(sh['episodes'])} ep.") for sh in shows]))
            items.append(item("Pick another episode…", which))
        s = Screen("Continue watching", items, hint="Nothing to continue yet",
                   note="■ Stop takes the selected one off this list" if cont else None)
        s.sel = min(sel, max(0, len(items) - 1))
        s.rebuild = lambda: (self.stack.remove(s) if s in self.stack else None, self.continue_page(s.sel))

        def stop():
            if s.sel < len(cont):
                self.player.hide_continue(cont[s.sel]["key"])
                self.cec._osd(f"Off Continue watching: {cont[s.sel]['name']}", 2500)
                s.rebuild()
        s.on_stop = stop
        self.push(s)

    def library_page(self, sel=None):
        """The Pi's own files first, then each plugged-in disk (2026-10-21); in each, shows
        A-Z (OK opens the episode list), then films by full path under a heading per folder."""
        shows, films = library_groups(self.player.marks)
        disks = sorted({x["disk"] for x in shows + films if x.get("disk")}, key=str.lower)
        items = []
        dl = [r for r in (FETCHER.status() if FETCHER else []) if r["state"] == "fetching" or not r.get("keep")]
        if dl:                                   # what used to be its own menu item
            paused = sum(1 for r in dl if r["paused"])
            active = sum(1 for r in dl if r["state"] == "fetching") - paused
            items.append(item("⬇ Downloads", self.downloads_page,
                              right=f"{active} downloading" if active else f"{paused} paused" if paused else f"{len(dl)} ready"))
        for disk in [None] + disks:
            sh = sorted((x for x in shows if x.get("disk") == disk), key=lambda x: x["name"].lower())
            fi = sorted((x for x in films if x.get("disk") == disk), key=lambda f: natural(f["key"]))
            if not sh and not fi:
                continue
            if disks:
                items.append(item(f"Disk: {disk}" if disk else "On the Pi", header=True,
                                  right=f"{len(sh)} shows · {len(fi)} films"))
            if sh and fi:
                items.append(item(f"Shows · {len(sh)}", header=True))
            for x in sh:
                n = x["next"]
                right = ep_code(n) + (" next" if n["kind"] == "next" else "") if n and x["updatedAt"] else \
                    "all watched" if not n else f"{len(x['episodes'])} ep."
                items.append(item(x["name"], lambda d=x["dir"]: self.episodes_page(d), right=right))
            if sh and fi:
                items.append(item(f"Films · {len(fi)}", header=True))
            folder, many = None, len({f["folder"] for f in fi}) > 1
            for f in fi:
                if many and f["folder"] != folder:
                    folder = f["folder"]
                    items.append(item("/" + re.sub(r"^@[^/]+/?", "", folder).strip("."), header=True))
                m = f["mark"] or {}
                right = "watched" if m.get("finished") else fmt_time(m["position"]) if (m.get("position") or 0) > 30 \
                    else fmt_size(f["size"])
                items.append(item(f["name"], lambda k=f["key"]: self.play(k), right=right,
                                  more=lambda k=f["key"], n=f["name"]: self.item_options(k, n)))
        s = Screen("Library", items, hint="Nothing downloaded yet — use Search")
        s.sel = sel if sel is not None else next((i for i, it in enumerate(items)
                                                  if not it["header"] and it["action"] != self.downloads_page), 0)
        s.sel = min(s.sel, max(0, len(items) - 1))
        s.rebuild = lambda: (self.stack.remove(s) if s in self.stack else None, self.library_page(s.sel))
        self.push(s)

    def downloads_page(self, sel=0):
        """What's downloading; ■ holds one or lets it go on; a season opens its episodes,
        where OK leaves one out or takes it back."""
        def row_text(r):
            if r.get("error"):
                return "error"
            if r["state"] != "fetching":
                return "done" if r.get("keep") else "ready"
            return ("paused · " if r["paused"] else "waiting · " if r["held"] else "") + f"{round(r['progress'] * 100)}%" \
                + (f" · {r.get('wanted', 0)} eps" if r.get("pack") else "") \
                + (" · stuck" if r.get("stalled") else "")

        def hold(r):
            try:
                FETCHER.pause(r["hash"], not r["paused"], why="remote menu")
            except (FileNotFoundError, ValueError):      # finished or deleted since this was drawn
                return self.changed(0, "That download has finished")
            self.changed(0, f"{'Downloading' if r['paused'] else 'Paused'}: {r['name']}")
        rows = [r for r in (FETCHER.status() if FETCHER else []) if r["state"] == "fetching" or not r.get("keep")]
        items = [item(r["name"], (lambda h=r["hash"]: self.season_download_page(h)) if r.get("pack") else
                      (lambda k=r["key"]: self.play(k)) if r.get("key") else None, right=row_text(r),
                      more=(lambda r=r: hold(r)) if r["state"] == "fetching" else None) for r in rows]
        notes = (["■  pause a download, or let it go on"] if any(i["more"] for i in items) else []) \
            + (["A season: OK to choose its episodes"] if any(r.get("pack") for r in rows) else [])
        s = Screen("Downloads", items, note="\n".join(notes) or None, hint="Nothing downloading")
        s.sel = min(sel, max(0, len(items) - 1))
        s.rebuild = lambda: (self.stack.remove(s) if s in self.stack else None, self.downloads_page(s.sel))
        self.push(s)

    def season_download_page(self, h, sel=0):
        r = next((x for x in (FETCHER.status() if FETCHER else []) if x["hash"] == h), None)
        if not r:
            return self.push(Screen("Downloads", [item("Back", self.pop)], note="That download is gone."))
        if not r.get("episodes"):
            return self.push(Screen(r["name"], [item("Back", self.pop)], note="Still finding the season's files — try again in a moment."))

        def toggle(e):
            try:
                FETCHER.set_skip(h, e["episode"], not e["skip"], why="remote menu")
            except ValueError as err:
                return self._note(str(err))
            cur = self.stack[-1].sel
            self.stack.pop()
            self.season_download_page(h, cur)
        items = []
        for e in r["episodes"]:
            right = "skipped" if e["skip"] else "✓ got it" if e["progress"] >= 1 else \
                f"{round(e['progress'] * 100)}%" + (" · playable" if e["playable"] else "")
            items.append(item(f"{'○' if e['skip'] else '●'}  Episode {e['episode']}  ·  {fmt_size(e.get('size'))}",
                              lambda e=e: toggle(e), right=right))
        s = Screen(r["name"], items, note="OK leaves an episode out ○ or takes it back ●")
        s.sel = min(sel, len(items) - 1)
        self.push(s)

    def _note(self, text):
        self.cec._osd(text, 3000)

    def episodes_page(self, ref, keep_sel=None):
        """One show, every episode we hold under season headings, opened on the one to
        watch (or the one playing). Episode titles come from the catalog when it knows
        the show; OK plays (a watched one from the start)."""
        def page():
            p = self.player
            shows, _ = library_groups(p.marks)
            sh = next((x for x in shows if x["dir"] == ref), None)
            if not sh:
                return Screen("Episodes", [item("Back", self.pop)], note="That show isn't here any more.")
            titles = {}
            tid = lib_id(sh["dir"], sh["episodes"][0]["key"])
            if tid and CATALOG:
                try:
                    for v in CATALOG.meta(tid, "series").get("videos", []):
                        titles[(v.get("season"), v.get("episode") or v.get("number"))] = v.get("name") or v.get("title")
                except Exception:  # noqa: BLE001 — offline: plain episode numbers
                    pass
            now = p.session.get("key") if p.session.get("state") in ("playing", "paused") else None
            n = sh["next"]
            items, sel, season = [], None, None
            if n and n["key"] != now:
                what = {"resume": "Continue", "next": "Next", "start": "Start"}[n["kind"]]
                items.append(item(f"▶ {what} {ep_code(n)}", lambda k=n["key"]: self.play(k),
                                  right=f"from {fmt_time(n['position'])}" if n["kind"] == "resume" else ""))
            items.append(item("⬇ Every season & episode…", lambda: self.all_seasons(sh, tid),
                              right="get the ones not here"))
            for e in sh["episodes"]:
                if e["season"] != season:
                    season = e["season"]
                    items.append(item(f"Season {season}", header=True))
                m = e["mark"] or {}
                pos, dur = m.get("position") or 0, m.get("duration") or 0
                right = "▶ playing" if e["key"] == now else "✓ watched" if m.get("finished") else \
                    f"{fmt_time(dur - pos)} left" if pos > 30 and dur else ""
                title = titles.get((e["season"], e["episode"]))
                label = f"{e['episode']:>2}.  {title or 'Episode ' + str(e['episode'])}"
                items.append(item(label, lambda k=e["key"], done=m.get("finished"): self.play(k, start=0 if done else None),
                                  right=right, more=lambda k=e["key"], n=f"{sh['name']} {ep_code(e)}": self.item_options(k, n)))
                if e["key"] == (now or (n or {}).get("key")) and sel is None:
                    sel = len(items) - 1
            s = Screen(sh["name"], items, note="OK plays  ·  ■ Stop: watched, skip, delete")
            s.sel = keep_sel if keep_sel is not None else 0 if items and items[0]["label"].startswith("▶") and not now else (sel or 0)
            s.sel = min(s.sel, max(0, len(items) - 1))
            s.rebuild = lambda: (self.stack.remove(s) if s in self.stack else None, self.episodes_page(ref, s.sel))
            return s
        self.load("Episodes", page)

    def all_seasons(self, sh, tid):
        """From a show in the library to its catalog page: every season, the episodes not
        here yet one by one or as a season pack. Matched once in the background (lib_id);
        until then (or with no match) it's a search for the show's name."""
        tid = tid or lib_id(sh["dir"], sh["episodes"][0]["key"])
        if tid:
            return self.title_page({"id": tid, "type": "series", "name": sh["name"]})
        self.search(sh["name"])

    def playlist_page(self):
        """What's playing's album / folder, in order, opened on the one playing; OK plays one."""
        p = self.player
        cur = p.session.get("key") or ""
        keys = playlist(cur)
        items = []
        for i, k in enumerate(keys, 1):
            m = p.marks.get(k) or {}
            right = "▶ playing" if k == cur else "✓ watched" if m.get("finished") else \
                fmt_time(m["position"]) if (m.get("position") or 0) > 30 else ""
            items.append(item(f"{i:>2}.  {item_name(k)}", lambda k=k: self.play(k), right=right))
        s = Screen("This album" if cur.startswith("url:") else "This folder", items, hint="Nothing else here",
                   note="Each plays on to the next by itself")
        s.sel = keys.index(cur) if cur in keys else 0
        self.push(s)

    # search → title → (season → episode) → source → play / download
    def _suggest(self, q):
        return [item(c["name"], lambda c=c: self.title_page(c),
                     right=" · ".join(filter(None, [str(c.get("year") or "")[:4], "series" if c.get("type") == "series" else ""])))
                for c in CATALOG.find(q)]

    def search(self, q):
        if not q.strip():
            return                               # the keyboard stays below: Back returns to the text
        def results():
            cards = CATALOG.find(q)
            return Screen(f"“{q}”", [item(c["name"], lambda c=c: self.title_page(c),
                                          right=" · ".join(filter(None, [str(c.get("year") or ""), "series" if c.get("type") == "series" else ""])))
                                     for c in cards], hint="Nothing found")
        self.load(f"“{q}”", results)

    def title_page(self, card):
        tid, kind = card["id"], card.get("type")

        def page():
            t = CATALOG.title(tid, kind, self.player.marks)
            if kind == "series":
                seasons = sorted({e["season"] for e in t.get("episodes", [])})
                def count(n):
                    eps = [e for e in t["episodes"] if e["season"] == n]
                    have = sum(bool((e.get("local") or {}).get("key")) and not e["local"].get("skip") for e in eps)
                    return f"{have} of {len(eps)} here" if have else f"{len(eps)} episodes"
                return Screen(t["name"], [item(f"Season {n}", lambda n=n, t=t: self.season_page(t, tid, n), right=count(n))
                                          for n in seasons], note=(t.get("description") or "")[:150], hint="No episodes listed")
            items = []
            if (t.get("local") or {}).get("key"):
                items.append(item("Play (already on the TV)", lambda k=t["local"]["key"]: self.play(k)))
            items.append(item("Choose a source…", lambda: self.sources_page(t["name"], tid)))
            return Screen(t["name"], items, note=(t.get("description") or "")[:150])
        self.load(card["name"], page)

    def season_page(self, t, tid, n):
        items = [item(f"⬇ Whole season {n}…", lambda: self.sources_page(f"{t['name']} · Season {n}", tid, n, pack=True),
                      right="complete season packs")]
        for e in t["episodes"]:
            if e["season"] != n:
                continue
            local = (e.get("local") or {}).get("key") if not (e.get("local") or {}).get("skip") else None
            label = f"{e['episode']}. {e.get('name') or ''}".strip()
            if local:
                where = "downloading" if (e["local"].get("state") or "done") != "done" else \
                    f"on {local[6:].split('/', 1)[0]}" if local.startswith("file:@") else "on the TV"
                items.append(item(label, lambda k=local: self.play(k), right=where))
            else:
                items.append(item(label, lambda e=e: self.sources_page(f"{t['name']} S{n:02d}E{e['episode']:02d}", tid, n, e["episode"])))
        self.push(Screen(f"{t['name']} · Season {n}", items))

    def sources_page(self, name, tid, season=None, episode=None, pack=False):
        """Sources for a film or an episode, or (pack) complete-season packs."""
        def page():
            r = CATALOG.sources(tid, season, episode, pack=pack)
            items = []
            for src in r["sources"]:
                size = src.get("size") or 0
                if src.get("pack") and (src.get("episodes") or 0) > 1:
                    size_txt = f"≈ {size * src['episodes'] / 1e9:.0f} GB · {src['episodes']} eps"
                else:
                    size_txt = fmt_size(size)
                bits = [size_txt, f"{src['seeders']} seeds" if src.get("seeders") is not None else ""]
                items.append(item(src.get("release") or src.get("quality") or "source",
                                  lambda src=src, ident=r["identity"]: self.source_actions(name, src, ident),
                                  right=" · ".join(filter(None, bits))))
            return Screen(name, items, note="Best first" + ("  ·  whole-season packs" if pack else ""),
                          hint="No complete-season packs found — pick episodes one by one" if pack else "No sources found")
        self.load(name, page, note="Finding complete season packs…" if pack else None)

    def source_actions(self, name, src, ident):
        pack = bool(src.get("pack"))

        def go(play, keep):
            self.close()
            why = f"remote menu: picked #{src.get('n')}" + (" (season pack)" if pack else "")
            if src.get("kind") == "url":
                return self.player.play("url:" + src["url"], why=why, name=name)
            try:
                FETCHER.grab(src, ident, why, keep=keep, play=play)
            except (ValueError, OSError) as e:           # the menu is closed: say it on screen
                event("menu.error", error=f"{type(e).__name__}: {e}")
                return self.cec._osd(str(e), 6000)
            self.cec._osd(f"Downloading {name}" + (" — the first episode plays at ~5 %" if play else "") if keep
                          else f"Starting {name}…", 4000)
        if pack:                                 # a season is always kept: it's what was asked for
            items = [item("Download the season", lambda: go(False, True)),
                     item("Play episode 1, get the rest", lambda: go(True, True))]
        else:
            items = [item("Play now", lambda: go(True, False))]
        if src.get("kind") != "url" and not pack:
            items.append(item("Download to the TV", lambda: go(False, True)))
        items.append(item("Back", self.pop))
        self.push(Screen(name, items, note=(src.get("release") or "")[:120]))

    # Wi-Fi
    def wifi_page(self):
        def page():
            iwctl("station", "wlan0", "scan")
            time.sleep(4)
            nets = wifi_networks()
            cur = next((n["name"] for n in nets if n["current"]), None)
            items = []
            for n in sorted(nets, key=lambda n: (not n["current"], not n["known"], -n["signal"])):
                right = ("connected · " if n["current"] else "saved · " if n["known"] else "") + "▮" * n["signal"]
                items.append(item(n["name"], lambda n=n: self.wifi_pick(n), right=right))
            items.append(item("Scan again", lambda: (self.pop(), self.wifi_page())))
            addr = NET.get("addr")
            note = (f"On {cur}" if cur else "Not connected") + (f"   ·   phone remote: {addr}" if addr and cur else "") \
                + ("" if NET.get("ok") else "\nNo internet right now")
            return Screen("Wi-Fi", items, note=note)
        self.load("Wi-Fi", page, note="Looking for networks…")

    def wifi_pick(self, n):
        if n["current"]:
            return
        if n["known"]:
            return self.wifi_connect(n["name"])
        self.push(self.keyboard(f"Password for {n['name']}", lambda pw: (self.pop(), self.wifi_connect(n["name"], pw)),
                                note="Upper case: Shift   ·   symbols: #+="))

    def wifi_connect(self, name, password=None):
        def page():
            args = (["--passphrase", password] if password else []) + ["station", "wlan0", "connect", name]
            iwctl(*args, timeout=40)
            for _ in range(15):
                time.sleep(2)
                if wifi_name() == name and online():
                    NET["ok"] = True
                    break
            now_on = wifi_name()
            event("menu.wifi", network=name, connected=now_on == name, internet=NET.get("ok"))
            if now_on != name:
                return Screen("Wi-Fi", [item("Back", self.pop)],
                              note=f"Couldn't join {name}" + (" — wrong password?" if password else "") + f"\nStill on {now_on or 'nothing'}")
            return Screen("Wi-Fi", [item("Done", self.close)],
                          note=f"Connected to {name}" + ("" if online() else " — but no internet yet")
                          + "\nThe phone remote's address is shown on screen in a moment")
        self.load("Wi-Fi", page, note=f"Joining {name}…")

    # Sound
    def sound_page(self):
        self.push(self._sound_screen())

    def _sound_screen(self):
        items = []
        for o in audio_outputs():
            items.append(item(o["name"], lambda o=o: self._sound_do(lambda: set_output(o["id"])),
                              right="playing here" if o["default"] else ""))
        for d in bluetooth_devices():
            if not d["connected"]:
                items.append(item(f"Connect {d['name']}", lambda d=d: self._sound_do(lambda: bt_connect(d["mac"], True))))
        name, pct, muted = sink_volume()
        return Screen("Sound", items, hint="No speakers found",
                      note=f"{name} · {'muted' if muted else f'{pct}%'}   ·   green / yellow change the volume")

    def _sound_do(self, fn):
        """Do it off the remote thread (a Bluetooth connect takes seconds), then redraw the page."""
        self.stack.pop()
        self.load("Sound", lambda: (fn(), self._sound_screen())[1], note="One moment…")

    def confirm(self, title, verb, fn, note=None):
        def yes():
            self.close()
            self.cec._osd(f"{verb}…", 8000)
            fn()
        self.push(Screen(title, [item("Cancel", self.pop), item(f"Yes, {verb.lower()}", yes)], note=note))


# ---------------------------------------------------------------- TV remote (CEC)

# rc-cec keymap names -> evdev codes (linux/input-event-codes.h). Census 2026-10-08:
# the Samsung remote passes arrows, OK, back, play, pause, stop, rewind, fast-forward.
KEYS = {103: "up", 108: "down", 105: "left", 106: "right", 352: "ok", 28: "ok",
        158: "back", 174: "back", 1: "back",
        207: "play", 200: "play", 119: "pause", 201: "pause", 164: "playpause",
        128: "stop", 166: "stop", 168: "rewind", 208: "fastforward",
        163: "next", 165: "prev", 115: "volup", 114: "voldown", 113: "mute",
        # census 2026-10-10: the TV keeps volume/mute/channel for itself, but passes these
        398: "red", 399: "green", 400: "yellow", 401: "blue",
        **{512 + n: str(n) for n in range(10)}}
EV_KEY = 1
EVENT = struct.Struct("llHHi")       # struct input_event on 64-bit

# ---------------------------------------------------------------- apps (2026-10-26)
#
# Other programs on the screen: YouTube first (VacuumTube, the TV app with its ad blocker).
# mpv stays the default and never stops. It owns console 1; an app runs in cage (a one-window
# Wayland compositor; seatd hands it the screen) on console 2, and the screen is switched with
# chvt (< 0.1 s; both let go of the display when switched away and take it back on return).
# One app at a time, kept running in the background after you leave it (instant to come back
# to), closed after 30 min unused or at once when memory runs short. A film playing when an
# app opens is unloaded at its place (~90 MB) and comes back paused there. tvd keeps the
# remote: while an app is on screen it grabs the CEC key device and types into the app
# through a virtual keyboard. 5, or Back on the app's home screen, goes back to Pi TV.

UI_SET_EVBIT, UI_SET_KEYBIT, UI_DEV_CREATE, UI_DEV_DESTROY = 0x40045564, 0x40045565, 0x5501, 0x5502
EVIOCGRAB = 0x40044590
EV_SYN = 0
KEY_ESC, KEY_ENTER, KEY_PLAYPAUSE, KEY_REWIND, KEY_FASTFORWARD = 1, 28, 164, 168, 208
# remote key -> keyboard key. ⏸ alone does nothing in YouTube's TV app, ▶ toggles: both send
# play/pause. OK arrives as KEY_OK, which browsers ignore (2026-10-26: OK did nothing).
APP_KEYS = {"up": 103, "down": 108, "left": 105, "right": 106, "ok": KEY_ENTER, "back": KEY_ESC,
            "play": KEY_PLAYPAUSE, "pause": KEY_PLAYPAUSE, "rewind": KEY_REWIND, "fastforward": KEY_FASTFORWARD,
            **{str(n): 2 + (n - 1) % 10 for n in range(10)}}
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
    cmd = ((APPS.cfg if APPS else {}).get(WEB_APP) or {}).get("cmd") or []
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
    if not APPS or APPS.active != WEB_APP:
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
    if WEB_APP not in (APPS.available() if APPS else {}):
        raise FileNotFoundError("Web isn't set up on this Pi")

    def go():
        try:
            APPS.open(WEB_APP, why)
            for _ in range(60):                       # a fresh start: wait for its first page
                if APPS.active != WEB_APP:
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
                self.cec._osd(f"Opening {a['name']}…", 2000)        # every switch says where it goes (asked)
                time.sleep(0.7)
                t0 = time.time()
                self._front(app_id, gen)
                event("app.front", app=app_id, why=why, ms=round((time.time() - t0) * 1000))
                return {"ok": True, "app": app_id}
            self.cec._osd(f"Opening {a['name']}…   9 comes back", 2500)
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
            return self.cec._osd("No apps here yet", 2000)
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
            self.cec._osd(f"{name} closed — {say}", 3500)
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


def vt_active():
    try:
        return int(open("/sys/class/tty/tty0/active").read().strip()[3:])
    except (OSError, ValueError):
        return None


def chvt(n):
    if vt_active() != n:
        sudo("chvt", str(n))


def sudo(*args):
    return subprocess.run(["sudo", "-n", *args], capture_output=True, text=True, timeout=30)


def tv_screen():
    """(connector, its EDID, the size the TV prefers) of the connected TV, or None. The kernel
    lists the preferred mode first; with no EDID it lists only small standard ones."""
    def read(path):
        try:
            with open(path, "rb") as f:
                return f.read()
        except OSError:
            return b""
    for name in sorted(os.listdir(DRM)) if os.path.isdir(DRM) else []:
        d = f"{DRM}/{name}"
        if "-HDMI-" in name and read(f"{d}/status").strip() == b"connected":
            m = re.match(rb"(\d+)x(\d+)", read(f"{d}/modes"))
            return d, read(f"{d}/edid"), (int(m[1]), int(m[2])) if m else None
    return None


def watch_screen(player, every=5):
    """Background: the picture follows the TV. mpv takes the TV's size only as it starts: started
    before the TV has sent its EDID, or with another TV plugged in since, it stays at the wrong
    one. Then it's restarted (what's on comes back at its place), once per TV and size. The
    sound system too looks for a TV only as it starts: with none then, there's no HDMI output."""
    seen, tried, greeted, wrong, wait = None, None, None, 0, min(every, 1)
    while True:
        time.sleep(wait)
        try:
            tv = tv_screen()
            if tv and (not tv[1] or tv[1] != seen):     # no EDID yet, or another TV: read it again
                sudo("sh", "-c", f"echo detect > {tv[0]}/status")
                tv = tv_screen()
                seen = tv and tv[1]
                heard = lambda: any(o["kind"] == "tv" for o in audio_outputs())
                if seen and not heard():
                    event("audio.found_late")
                    run("systemctl", "--user", "restart", "wireplumber")
                    for _ in range(10):
                        time.sleep(1)
                        if heard():
                            break
                    if player.mpv.connected.is_set() and player.mpv.get("aid") is False:
                        player.ctl("aud")                    # a film begun meanwhile gave up on sound ("auto" won't bring it back)
            wait = (every if greeted else min(every, 1)) if not tv or tv[1] else min(wait * 2, 60)   # quick until the first picture
            if not tv or not tv[1] or not tv[2] or (APPS and APPS.active) or not player.mpv.connected.is_set():
                wrong = 0
                continue
            size = (player.mpv.get("display-width"), player.mpv.get("display-height"))
            wrong = wrong + 1 if size != tv[2] else 0
            if not wrong:
                tried = None
                if greeted != tv[1]:                    # the first picture on this TV: not just black
                    greeted = tv[1]
                    player._idle_hint(60000)
            elif wrong >= 2 and tried != tv[1:]:        # twice: an mpv just starting has no size yet
                tried, wrong = tv[1:], 0
                event("screen.resized", was=size, now=tv[2])
                with player.lock:
                    player._mark_current(flush=True)
                sudo("systemctl", "restart", "mpv")
        except Exception as e:  # noqa: BLE001 — the watcher must outlive one bad read
            event("screen.error", error=f"{type(e).__name__}: {e}")
            wait = 60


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
        self.player = None
        self.hold = {}                 # key -> (first_press_time, last_seek_time)
        self.power_ask = 0             # when "Shut down?" went up (0 = not showing)
        self.menu = None               # TvMenu, set in main()
        self.last_logged = {}          # code -> last time it was logged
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
                    if APPS and APPS.active:        # reopened under an open app: still the app's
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
        p = self.player
        if p is None:
            return
        t = time.time()
        if not held_again and AUTO_OFF and AUTO_OFF.cancel(f"remote {name}"):
            return                     # the key only meant "stay on"
        if APPS and (APPS.active or APPS.busy) and APPS.key(name, held_again):
            return                     # an app has the screen: the key was typed into it
        playing = p.session.get("state") in ("playing", "paused")
        if self._power_key(name, t, held_again):
            return
        menu = self.menu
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
                self._osd(f"{dev} · {'muted' if muted else f'{pct}%'}")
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
                    self._osd(f"{'Next' if fwd else 'Previous'} {'episode' if ep else 'in this folder'}\n{item_name(key)}", 3000)
                elif playlist(was or ""):
                    self._osd(("That was the last episode here" if ep else "That was the last one in this folder") if fwd
                              else "Back to the start — this is the first one", 2500)
                elif not r.get("ok", True):
                    self._osd("Nothing after this", 2000)
            elif name in ("volup", "voldown"):
                p.ctl("vol", "+5" if name == "volup" else "-5")
            elif name == "red":
                dev, pct, muted = sink_volume(mute=True)
                self._osd(f"{dev} · {'muted' if muted else f'{pct}%'}")
            elif name == "blue":
                self._osd(f"Sound: {toggle_output()}")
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
        self._osd(f"{'⏪' if want == '-' else '⏩'} {'−' if want == '-' else '+'}{step // 60} min", 1200)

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
                self._osd("Shut down the TV box?\n\nOK = shut down     any other key = cancel", 15000)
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
            self._osd("Shutting down — press the button on the Pi to turn it back on", 8000)
            power("off")
        else:
            self._osd("Cancelled", 1500)
        return True

    def _digit(self, p, n, playing):
        """Numbers never move you anywhere you can't come back from (2026-10-10).
        Playing: 0 back to where I was, 1 subtitles, 2 audio language, 3 info,
        4/6 subtitle timing, 5 the menu. Blank screen: 5 the menu, any other number shows
        Continue Watching; a number pressed while that list is up plays that item."""
        if playing:
            if n == 0:
                self._osd(p.back(), 2500)
            elif n == 1:
                p.ctl("sub", "next")
            elif n == 2:
                p.ctl("aud", "next")
            elif n == 3:
                self._osd(p.info_text(), 5000)
            elif n in (4, 6):
                p.ctl("subdelay", "-0.5" if n == 4 else "+0.5")
            elif n == 5 and self.menu:            # the menu while playing: Subtitles is on top (2026-10-10)
                self.menu.open()
            elif n in (7, 8) and self.menu:      # shortcuts (2026-10-23): Browse, Search
                self.menu.open_to({7: self.menu.browse_page, 8: self.menu.search_keyboard}[n])
            elif n == 9 and APPS:                # 9 switches to the app and back (2026-10-26; was Library)
                APPS.switch()
            return
        listed = time.time() - getattr(self, "menu_at", 0) < 10    # the Continue list is on screen
        if n == 9 and APPS and APPS.available() and not listed:
            return APPS.switch()
        if n == 5 and self.menu and not listed:  # 5 is the menu, blank screen or not (2026-10-23)
            return self.menu.open()
        cont = p.continue_list()[:9]
        if not cont:
            return self._osd("Nothing to continue — find something on the phone"
                             + (f"\n\nPhone remote: {NET['addr']}" if NET.get("addr") else ""), 6000)
        if time.time() - getattr(self, "menu_at", 0) < 10 and 1 <= n <= len(cont):
            self.menu_at = 0                  # the list is on screen: this number picks
            p.play(cont[n - 1]["key"], why=f"remote: Continue Watching #{n}")
            return
        self.menu_at = time.time()            # blank screen: any number just shows the list
        rows = [f"{i}   {c['name']}   {cont_right(c)}" for i, c in enumerate(cont, 1)]
        addr = f"\n\nPhone remote: {NET['addr']}" if NET.get("addr") else ""
        self._osd("Continue watching — press a number\n\n" + "\n".join(rows) + addr, 10000)

    def _osd(self, text, ms=2000):
        if APPS and APPS.active:
            return APPS.toast(text, ms)
        try:
            self.player.mpv.cmd("show-text", text, ms)
        except Exception:  # noqa: BLE001 — the OSD is a courtesy
            pass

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
        p = self.player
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
                    playing = self.player and self.player.session.get("state") == "playing"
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


# ---------------------------------------------------------------- HTTP

def parse_since(s):
    if not s:
        return None
    m = re.fullmatch(r"(\d+)([mhd])", s)
    if m:
        delta = timedelta(**{{"m": "minutes", "h": "hours", "d": "days"}[m[2]]: int(m[1])})
        return (datetime.now(timezone.utc) - delta).isoformat(timespec="seconds")
    return s


class Api(BaseHTTPRequestHandler):
    player: Player = None
    server_version = "tvd/1"

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype="application/json"):
        data = body if isinstance(body, bytes) else (json.dumps(body, ensure_ascii=False) + "\n").encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}") if n else {}

    def _guard(self, fn):
        try:
            self._guarded(fn)
        except (BrokenPipeError, ConnectionResetError):
            pass                        # the phone went away mid-answer

    def _guarded(self, fn):
        try:
            fn()
        except FileNotFoundError as e:
            self._send(404, {"ok": False, "error": f"not found: {e}"})
        except (ValueError, KeyError) as e:
            self._send(400, {"ok": False, "error": str(e)})
        except ConnectionError as e:
            self._send(503, {"ok": False, "error": str(e)})
        except Exception as e:  # noqa: BLE001 — every error is a JSON answer (rule 5)
            self._send(500, {"ok": False, "error": f"{type(e).__name__}: {e}"})

    def do_GET(self):
        self._guard(self._get)

    do_HEAD = do_GET

    def do_POST(self):
        self._guard(self._post)

    def do_DELETE(self):
        self._guard(self._delete)

    def _get(self):
        u = urlparse(self.path)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        p = self.player
        if u.path == "/":
            with open(os.path.join(HERE, "index.html"), "rb") as f:
                self._send(200, f.read(), "text/html; charset=utf-8")
        elif u.path == "/status":
            self._send(200, p.status())
        elif u.path == "/apps":
            self._send(200, {"apps": [{"id": k, "name": a["name"]} for k, a in (APPS.available() if APPS else {}).items()],
                             "active": APPS.active if APPS else None, "running": APPS.running if APPS else None})
        elif u.path == "/web":                    # Web's bookmarks + recent sites, and the page it shows
            self._send(200, {**web_lists(), "now": web_now(), "ready": WEB_APP in (APPS.available() if APPS else {})})
        elif u.path == "/library":
            marks = p.marks
            self._send(200, [{**i, "mark": marks.get(i["key"])} for i in library()])
        elif u.path == "/shows":
            shows, films = library_groups(p.marks)
            for sh in shows:
                sh["id"] = lib_id(sh["dir"], sh["episodes"][0]["key"])
            for f in films:
                f["id"] = lib_id(f["key"], f["key"]) if not f.get("fetching") else None
            self._send(200, {"shows": shows, "films": films, "disks": DISK.view()})
        elif u.path == "/tracks":
            self._send(200, track_view(p))
        elif u.path == "/shelves":
            lib = [i for i in library() if not i.get("fetching")]   # those live under Downloads
            shelves = [{"shelf": "Continue watching", "items": p.continue_list()}]
            for folder in sorted({i["folder"] for i in lib}, key=natural):
                shelves.append({"shelf": folder, "items": [i for i in lib if i["folder"] == folder]})
            self._send(200, [s for s in shelves if s["items"]])
        elif u.path == "/events":
            since = parse_since(q.get("since"))
            out = []
            try:
                with open(f"{STATE}/events.ndjson", errors="replace") as f:
                    for line in f:
                        try:                    # a line cut short (or zeroed) by a power cut: skip it
                            ev = json.loads(line.strip("\0 \n"))
                        except ValueError:
                            continue
                        if not isinstance(ev, dict) or "at" not in ev:
                            continue
                        if (not since or ev["at"] >= since) and (not q.get("event") or ev["event"].startswith(q["event"])):
                            out.append(ev)
            except FileNotFoundError:
                pass
            self._send(200, out[-int(q.get("limit", 500)):])
        elif m := re.fullmatch(r"/relay/([0-9a-f]{20})/(pl|seg|key|map)/\d+\.\w+", u.path):
            rid, kind = m[1], m[2]
            target = q.get("u") or ""                  # parse_qs already decoded it
            data, ctype = relay_fetch(rid, target)
            if kind == "pl" or data.lstrip()[:7] == b"#EXTM3U":
                body = relay_playlist(rid, target, data.decode("utf-8", "replace")).encode()
                return self._send(200, body, "application/vnd.apple.mpegurl")
            if kind in ("seg", "map"):
                data = undisguise(data)
                ctype = "video/mp4" if data[4:8] in (b"ftyp", b"moof", b"styp", b"sidx") else "video/mp2t"
            self._send(200, data, ctype or "application/octet-stream")
        elif u.path == "/albums":                 # the phone's Albums (2026-10-23): newest first, each video's place
            cur = p.session.get("key") if p.session.get("state") in ("playing", "paused") else None
            out = []
            for url, al in sorted(albums().items(), key=lambda kv: kv[1]["at"], reverse=True):
                if al.get("v") != ALBUM_V and not al.get("refreshing"):   # read by an older album_files: again
                    al["refreshing"] = True
                    threading.Thread(target=lambda u=url, at=al["at"]: remember_album(u, *album_files(u), at=at), daemon=True).start()
                vids = [{**it, "key": "url:" + it["url"], "mark": p.marks.get("url:" + it["url"]),
                         "playing": cur == "url:" + it["url"]} for it in al["items"]]
                out.append({"url": url, "title": al.get("title") or urlparse(url).netloc, "at": al["at"], "videos": vids,
                            "playing": any(v["playing"] for v in vids)})
            self._send(200, out)
        elif u.path.startswith("/stream/"):
            key = unquote(u.path[8:])
            try:
                self._stream(resolve(key))
            except FileNotFoundError:
                rec = FETCHER and FETCHER.by_key(key)
                if not rec or not rec.get("file"):
                    raise
                self._stream(FETCHER.file_path(rec), rec, wait=q.get("wait") == "1")
        elif u.path == "/find":
            self._send(200, CATALOG.find(q.get("q", "")))
        elif u.path == "/discover":
            self._send(200, CATALOG.discover(q.get("genre")))
        elif u.path == "/manifest.json":
            self._send(200, {"name": "TV", "short_name": "TV", "start_url": "/", "display": "standalone",
                             "background_color": "#0e0f12", "theme_color": "#0e0f12",
                             "icons": [{"src": "/icon.svg", "sizes": "any", "type": "image/svg+xml"}]},
                       "application/manifest+json")
        elif u.path == "/icon.svg":
            self._send(200, ICON_SVG.encode(), "image/svg+xml")
        elif u.path == "/genres":
            self._send(200, CATALOG.genres())
        elif u.path.startswith("/title/"):
            self._send(200, CATALOG.title(u.path[7:], q.get("type"), p.marks))
        elif u.path.startswith("/sources/"):
            self._send(200, CATALOG.sources(u.path[9:], q.get("s"), q.get("e"), pack=q.get("pack") == "1"))
        elif u.path == "/subs":
            key = q.get("key") or p.session.get("key") or p.session.get("last")
            if not key:
                raise ValueError("nothing playing; pass key=")
            fix = {"q": q.get("q"), "season": q.get("s"), "episode": q.get("e")}
            self._send(200, subs_answer(key, CATALOG.cfg, p, q.get("lang"), fix))
        elif u.path.startswith("/thumb/"):
            key = unquote(u.path[7:])
            poster = poster_for(key)
            if poster:
                self.send_response(302)
                self.send_header("Location", poster)
                self.send_header("Cache-Control", "max-age=86400")
                self.end_headers()
                return
            with open(frame_for(key), "rb") as f:
                data = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "max-age=86400")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)
        elif u.path == "/audio":
            self._send(200, {"outputs": audio_outputs(), "bluetooth": bluetooth_devices(), "volume": volume_view(),
                             **BT.view()})
        elif u.path == "/fetches":
            self._send(200, FETCHER.status() if FETCHER else [])
        else:
            self._send(404, {"ok": False, "error": "no such endpoint"})

    def _stream(self, path, rec=None, wait=False):
        """Range/206. A still-fetching file streams up to its contiguous frontier:
        phones get 416 {"buffered"} past it; the TV's mpv (wait=1) is held until
        the pieces arrive, with deadlines on exactly the pieces it is waiting for."""
        size = rec["size"] if rec else os.path.getsize(path)
        live = rec and rec.get("state") == "fetching"
        rng = re.fullmatch(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        start, end = 0, size - 1
        if rng:
            if rng[1]:
                start = int(rng[1])
                end = int(rng[2]) if rng[2] else size - 1
            else:
                start = size - int(rng[2])
        if start >= size:
            self.send_response(416)
            self.send_header("Content-Range", f"bytes */{size}")
            self.end_headers()
            return
        end = min(end, size - 1)
        if live and not wait:
            buffered = FETCHER.frontier(rec)
            if start >= buffered:
                return self._send(416, {"ok": False, "buffered": buffered})
            end = min(end, buffered - 1)
        self.send_response(206 if rng else 200)
        self.send_header("Content-Type", "video/x-matroska" if path.endswith(".mkv") else "video/mp4")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if rng:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        if self.command == "HEAD":
            return
        pos, left, stalled = start, end - start + 1, None
        f = None
        try:
            while left > 0:
                n = min(1 << 20, left)
                if live and rec.get("state") == "fetching":
                    rec = FETCHER.by_key(f"file:{rec['dest']}") or rec      # it may finish mid-read
                    ready = FETCHER.ready(rec, pos)
                    if ready <= 0:
                        stalled = stalled or time.time()
                        if time.time() - stalled > STREAM_STALL or rec["hash"] not in FETCHER.records:
                            break
                        FETCHER.want(rec, pos)
                        time.sleep(0.25)
                        continue
                    stalled = None
                    n = min(n, ready)
                if f is None:
                    f = open(path, "rb")
                f.seek(pos)
                chunk = f.read(n)
                if not chunk:
                    break
                self.wfile.write(chunk)
                pos += len(chunk)
                left -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass
        finally:
            if f:
                f.close()

    def _post(self):
        u = urlparse(self.path)
        b = self._body()
        p = self.player
        if u.path == "/play":
            if b.get("url"):                   # a direct source: straight to mpv, never stored
                return self._send(200, p.play("url:" + b["url"], why=b.get("why", "request"),
                                              start=b.get("start"), wake=b.get("wake", True), name=b.get("name")))
            if b.get("path"):
                full = os.path.realpath(b["path"])
                if full.startswith(os.path.realpath(DISKS) + os.sep):
                    b["key"] = "file:@" + os.path.relpath(full, DISKS)
                elif full.startswith(os.path.realpath(LIB) + os.sep):
                    b["key"] = "file:" + os.path.relpath(full, LIB)
                else:
                    raise ValueError("path must be inside the library or on a plugged-in disk")
            if not b.get("key"):
                return self._send(200, p.resume_last("api"))
            self._send(200, p.play(b["key"], why=b.get("why", "request"), start=b.get("start"),
                                   wake=b.get("wake", True)))
        elif u.path == "/ctl":
            self._send(200, p.ctl(b["cmd"], b.get("value")))
        elif u.path == "/fetch":
            self._send(200, self._fetch(b))
        elif u.path == "/audio":
            self._send(200, set_output(b["output"]))
        elif u.path == "/audio/volume":           # the device's volume: TV output or the speaker itself
            if b.get("mute"):
                sink_volume(mute=True)
            elif b.get("set") is not None:
                set_sink_volume(b["set"])
            else:
                sink_volume(int(b.get("step", 5)))
            v = volume_view()
            if p.session.get("state") in ("playing", "paused"):
                try:
                    p.mpv.cmd("show-text", f"{v['output']} · {'muted' if v['muted'] else str(v['percent']) + '%'}", 1500)
                except Exception:  # noqa: BLE001
                    pass
            self._send(200, {"ok": True, **v})
        elif u.path == "/move":            # {keys: [...], disk}: Pi library -> a plug-in disk
            keys = b.get("keys") or ([b["key"]] if b.get("key") else [])
            self._send(200, MOVER.add(keys, b["disk"], why=b.get("why") or "phone"))
        elif m := re.fullmatch(r"/disk/([^/]+)/eject", u.path):
            self._send(200, eject_drive(p, unquote(m[1])))
        elif u.path == "/web":               # {op: add|remove|move|forget|clear, url, title, dir}
            self._send(200, web_edit(b))
        elif u.path == "/web/open":          # a person's tap: Web on the TV at {url}
            self._send(200, web_open(b["url"], why=b.get("why") or "phone"))
        elif u.path == "/apps/leave":       # back to Pi TV, the app frozen behind it
            self._send(200, APPS.leave(b.get("why") or "phone"))
        elif m := re.fullmatch(r"/apps/([\w-]+)", u.path):
            self._send(200, APPS.open(m[1], why=b.get("why") or "phone"))
        elif u.path == "/cec/claim":       # a person's "reconnect the remote": may switch the TV to us
            if not p.cec.dev:
                raise ConnectionError("no CEC adapter (is the TV on?)")
            p.cec.claim()
            event("cec.claimed", why=b.get("why") or "phone: reconnect remote")
            self._send(200, {"ok": True})
        elif u.path == "/power" and b.get("action") == "after-downloads":
            self._send(200, AUTO_OFF.set(b.get("on", True)))
        elif u.path == "/power":
            try:
                p.mpv.cmd("show-text", "Shutting down — press the button on the Pi to turn it back on"
                          if b.get("action") == "off" else "Restarting…", 8000)
            except Exception:  # noqa: BLE001 — the OSD is a courtesy
                pass
            self._send(200, power(b.get("action")))
        elif u.path == "/bluetooth/scan":
            self._send(200, BT.scan())
        elif u.path == "/bluetooth/pair":
            self._send(200, BT.pair(b["mac"]))
        elif u.path in ("/bluetooth/connect", "/bluetooth/disconnect"):
            self._send(200, bt_connect(b["mac"], u.path.endswith("/connect")))
        elif u.path == "/subs":
            if b.get("n") is not None:
                last = read_json("last-subs.json", {})
                pick = [x for x in last.get("subs", []) if x["n"] == int(b["n"])]
                if not pick:
                    raise ValueError(f"no subtitle #{b['n']} in the last list")
                self._send(200, install_sub(last["key"], pick[0], p))
            else:
                self._send(200, install_sub(b.get("key") or p.session.get("key"), b, p))
        elif u.path.startswith("/mark/"):
            self._send(200, p.set_watched(unquote(u.path[6:]), bool(b.get("watched", True))))
        elif re.fullmatch(r"/fetch/[0-9a-f]{40}/skip", u.path):     # {episode, skip}: a season download
            self._send(200, FETCHER.set_skip(u.path[7:47], b["episode"], bool(b.get("skip", True)),
                                             why=b.get("why", "phone")))
        elif re.fullmatch(r"/fetch/[0-9a-f]{40}/pause", u.path):    # {paused}: hold it / let it go on
            self._send(200, FETCHER.pause(u.path[7:47], bool(b.get("paused", True)), why=b.get("why", "phone")))
        elif re.fullmatch(r"/fetch/[0-9a-f]{40}/keep", u.path):
            self._send(200, FETCHER.keep(u.path.split("/")[2]))
        else:
            self._send(404, {"ok": False, "error": "no such endpoint"})

    def _fetch(self, b):
        """Grab one explicitly picked source: {n} from last-sources.json, or
        {source, identity}, or {magnet}. keep=false is Play (temporary), true is Download."""
        if not FETCHER:
            raise ConnectionError("libtorrent is not installed")
        why = b.get("why") or "picked"
        ident = b.get("identity") or {}
        if b.get("n") is not None:
            last = read_json("last-sources.json", {})
            pick = [x for x in last.get("sources", []) if x.get("n") == int(b["n"])]
            if not pick:
                raise ValueError(f"no source #{b['n']} in the last list")
            src, ident = pick[0], last["identity"]
            why = f"{why} #{b['n']}"
        elif b.get("magnet") or b.get("hash"):
            m = re.search(r"btih:([0-9a-fA-F]{40})", b.get("magnet") or "") or re.fullmatch(r"[0-9a-fA-F]{40}", b.get("hash") or "")
            if not m:
                raise ValueError("need a v1 magnet or a 40-hex infohash")
            dn = re.search(r"[?&]dn=([^&]+)", b.get("magnet") or "")
            src = {"kind": "torrent", "hash": (m[1] if m.re.groups else m[0]).lower(), "file_index": b.get("file_index"),
                   "release": unquote(dn[1]).replace("+", " ") if dn else None,
                   "trackers": [unquote(t) for t in re.findall(r"[?&]tr=([^&]+)", b.get("magnet") or "")]}
        else:
            src = b["source"]
        play, keep = bool(b.get("play")), bool(b.get("keep", not b.get("play")))
        if src.get("kind") == "url":
            if keep:
                raise ValueError("direct links are play-only for now (downloads arrive with yt-dlp, milestone 5)")
            name = ident.get("name")
            if ident.get("season") is not None:
                name = f"{name} S{int(ident['season']):02d}E{int(ident['episode']):02d}"
            return self.player.play("url:" + src["url"], why=why, wake=b.get("wake", True), name=name)
        return FETCHER.grab(src, ident, why, keep=keep, play=play, wake=b.get("wake", True))

    def _delete(self):
        u = urlparse(self.path)
        p = self.player
        if u.path.startswith("/move/"):
            return self._send(200, MOVER.cancel(u.path[6:]))
        if u.path == "/apps":                     # end the app (its memory back); Pi TV if it was on
            return self._send(200, APPS.close("phone"))
        if u.path == "/albums":                   # off the phone's Albums list (the videos' places stay)
            url = parse_qs(u.query).get("url", [""])[0]
            gone = albums().pop(url, None)
            if gone:
                write_json("albums.json", albums())
            return self._send(200, {"ok": bool(gone)})
        if u.path.startswith("/fetch/"):
            h = u.path[7:].lower()
            keep_files = parse_qs(u.query).get("keep_files", ["0"])[0] == "1"
            return self._send(200, FETCHER.remove(h, delete=not keep_files, why="request"))
        if u.path.startswith("/item/"):
            self._send(200, delete_item(p, unquote(u.path[6:]), why="phone"))
        elif u.path.startswith("/mark/"):
            key = unquote(u.path[6:])
            p.forget(key)
            event("mark.forgotten", key=key)
            self._send(200, {"ok": True, "forgot": key})
        else:
            self._send(404, {"ok": False, "error": "no such endpoint"})


def bind_addresses(patterns):
    """Enumerated interfaces only — never 0.0.0.0 (docs/pi/03-interfaces.md)."""
    import fnmatch
    out = subprocess.run(["ip", "-4", "-o", "addr"], capture_output=True, text=True).stdout
    addrs = []
    for line in out.splitlines():
        f = line.split()
        iface, addr = f[1], f[3].split("/")[0]
        for pat in patterns:
            if pat == addr or fnmatch.fnmatch(iface, pat):
                addrs.append(addr)
                break
    return sorted(set(addrs))


def main():
    os.makedirs(STATE, exist_ok=True)
    os.makedirs(LIB, exist_ok=True)
    global FETCHER, CATALOG, AUTO_OFF, APPS
    cfg = load_config()
    CATALOG = Catalog(cfg)
    if lt:
        FETCHER = Fetcher(cfg)
    cec = Cec(cfg)
    player = Player(cec)
    cec.player = player
    AUTO_OFF = AutoOff()
    AUTO_OFF.player = player
    cec.menu = TvMenu(player, cec)
    APPS = Apps(cfg, player, cec, cec.menu)
    POSTER_Q.on_ready = cec.menu.posters_landed
    global MOVER
    MOVER = Mover()
    MOVER.player = player
    if FETCHER:
        FETCHER.player = player

    def stop(signum, _frame):
        if FETCHER:
            FETCHER.shutdown()           # fastresume flushed: the next start costs seconds
        with player.lock:
            if player.dirty:
                player._save_marks()
        event("tvd.stopped", signal=signum)
        os._exit(0)
    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    Api.player = player
    servers = {}
    threading.Thread(target=watch_internet, daemon=True, name="net").start()
    threading.Thread(target=DISK.loop, daemon=True, name="disks").start()
    threading.Thread(target=watch_screen, args=(player,), daemon=True, name="screen").start()
    threading.Thread(target=warm_browse, daemon=True, name="browse-warm").start()
    event("tvd.started", cec=cec.dev, libtorrent=lt.__version__ if lt else None)
    while True:                        # Wi-Fi may get (or change) its address long after boot
        wanted = set(bind_addresses(cfg["bind"]))
        for addr in wanted - servers.keys():
            try:
                srv = ThreadingHTTPServer((addr, PORT), Api)
            except OSError as e:
                event("tvd.listen_failed", addr=addr, error=str(e))
                continue
            srv.daemon_threads = True
            threading.Thread(target=srv.serve_forever, daemon=True, name=f"http-{addr}").start()
            servers[addr] = srv
        for addr in servers.keys() - wanted:
            srv = servers.pop(addr)
            threading.Thread(target=lambda s=srv: (s.shutdown(), s.server_close()), daemon=True).start()
        listen = sorted(servers)
        if listen != getattr(main, "listen", None):
            main.listen = listen
            event("tvd.listen", listen=[f"{a}:{PORT}" for a in listen])
            threading.Thread(target=announce_address, args=(player, listen), daemon=True).start()
            print(f"tvd listening on {', '.join(listen)} port {PORT}; cec={cec.dev}", flush=True)
            if os.environ.get("NOTIFY_SOCKET"):         # ready: what waits for tvd may start (tvd.service)
                with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
                    s.sendto(b"READY=1", os.environ["NOTIFY_SOCKET"].replace("@", "\0", 1))
        time.sleep(10 if len(listen) > 1 else 1)       # at boot tvd is up before the Wi-Fi


if __name__ == "__main__":
    main()
