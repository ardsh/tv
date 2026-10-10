#!/usr/bin/env python3
"""play-agent — runs ON THE HOST as a systemd user service (see play-agent.service).

The catalog container POSTs {path, start, item} here; we launch a fullscreen player on
the laptop (HDMI → TV) at that position. While it plays we poll the player for the
current position and report it back to catalog's watch history, so "continue watching"
works the same whether you streamed in the browser or watched on the TV.

Players: mpv if installed (clean JSON IPC), else VLC (RC interface over TCP).
"""
import hashlib, json, os, re, shutil, signal, socket, sqlite3, subprocess, threading, time, urllib.request
from concurrent.futures import ThreadPoolExecutor
import select
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

PORT = 7677
VLC_RC = ("127.0.0.1", 7678)
MPV_SOCK = "/tmp/catalog-mpv.sock"
CATALOG = os.environ.get("CATALOG_URL", "http://localhost:7676")
DATA_PREFIX, HOST_PREFIX = "/data/", "/home/ard/"
SESSION_FILE = "/home/ard/web/tv/catalog/player-session.json"

proc, item, player = None, None, None
# Metadata in VLC's queue is not enough to identify an episode reliably; keep
# the authoritative item alongside each queued path and switch it on track
# changes before reporting progress.
playlist_items = []
# The host paths currently queued in the player, so a subtitle can be attached
# to the right file and playback rebuilt exactly.
playlist_paths = []
buffer_guard = {"warning": False, "ratio": None, "until": None}
THUMB_ROOT = os.environ.get("THUMB_CACHE", "/home/ard/web/tv/catalog/thumbs")
JELLYFIN_DB = "/home/ard/jellyfin/config/data/jellyfin.db"
JELLYFIN_CONFIG = "/home/ard/jellyfin/config"
thumb_slots = threading.BoundedSemaphore(2)
# Keep the desktop awake only while something is actually playing.  This is a
# separate process rather than a VLC flag so it also covers a VLC opened from
# the desktop and disappears automatically when playback ends.
inhibitor = None
idle_jiggler = None
# X blanking settings captured before playback suppressed them, so they can be
# restored exactly rather than guessed at.
saved_blanking = None
last_external_report = 0.0

def persist_session():
    try:
        with open(SESSION_FILE, "w") as f:
            json.dump({"items": playlist_items, "item": item}, f)
    except Exception: pass

def restore_session():
    global playlist_items
    try:
        with open(SESSION_FILE) as f: playlist_items = json.load(f).get("items") or []
    except Exception: playlist_items = []

def clear_session():
    global playlist_items
    playlist_items = []
    try: os.unlink(SESSION_FILE)
    except FileNotFoundError: pass

def managed_media_file(raw_path):
    """Resolve a library file without ever permitting a path outside ~/Media."""
    if not isinstance(raw_path, str) or not raw_path:
        raise ValueError("library file is required")
    root = os.path.realpath("/home/ard/Media")
    target = os.path.realpath(os.path.join(root, raw_path.lstrip("/")))
    if not target.startswith(root + os.sep) or not os.path.isfile(target):
        raise ValueError("library file is unavailable")
    return root, target

def prune_empty_media_parents(raw_path):
    """Remove empty ancestors of a former Media file, never Media itself."""
    if not isinstance(raw_path, str) or not raw_path:
        raise ValueError("library path is required")
    root = os.path.realpath("/home/ard/Media")
    candidate = raw_path.replace(DATA_PREFIX, HOST_PREFIX, 1)
    target = os.path.realpath(candidate if os.path.isabs(candidate) else os.path.join(root, candidate.lstrip("/")))
    if not target.startswith(root + os.sep):
        raise ValueError("library path must stay inside Media")
    pruned, parent = [], os.path.dirname(target)
    while parent.startswith(root + os.sep):
        try:
            os.rmdir(parent)
        except OSError:
            break
        pruned.append(os.path.relpath(parent, root))
        parent = os.path.dirname(parent)
    return pruned

def move_library_file(raw_path, destination):
    root, source = managed_media_file(raw_path)
    if not isinstance(destination, str) or not destination.strip():
        raise ValueError("destination folder is required")
    folder = os.path.realpath(os.path.join(root, destination.strip().lstrip("/")))
    if not folder.startswith(root + os.sep):
        raise ValueError("destination must stay inside Media")
    os.makedirs(folder, exist_ok=True)
    target = os.path.join(folder, os.path.basename(source))
    if os.path.exists(target):
        raise ValueError("a file with that name already exists there")
    os.rename(source, target)
    return os.path.relpath(target, root)

def delete_library_files(raw_paths):
    """Delete a deliberate batch of files, each confined to the Media tree."""
    if not isinstance(raw_paths, list) or not raw_paths:
        raise ValueError("select at least one library file")
    if len(raw_paths) > 200:
        raise ValueError("too many files in one deletion")
    resolved = [managed_media_file(raw_path)[1] for raw_path in raw_paths]
    if len(set(resolved)) != len(resolved):
        raise ValueError("a file was selected more than once")
    pruned = []
    for target in resolved:
        os.unlink(target)
        pruned.extend(prune_empty_media_parents(target))
    return {"ok": True, "deleted": len(resolved), "pruned": pruned}

def clear_stale_playback_helpers():
    """Remove only helpers left by an older agent, never the surviving VLC.

    The unit deliberately uses KillMode=process so a service/code restart does
    not interrupt a film.  That also leaves its systemd-inhibit and xdotool
    children in the unit cgroup.  They would otherwise accumulate and keep the
    laptop awake forever after playback ended.
    """
    me = str(os.getpid())
    for entry in os.scandir("/proc"):
        if not entry.name.isdigit() or entry.name == me: continue
        try:
            with open(f"/proc/{entry.name}/cgroup") as f: in_agent = "play-agent.service" in f.read()
            if not in_agent: continue
            with open(f"/proc/{entry.name}/cmdline", "rb") as f: command = f.read().decode(errors="ignore")
            helper = (command.startswith("systemd-inhibit\0") or
                      "xdotool mousemove_relative" in command or
                      command.startswith("sleep\0infinity") or command.startswith("sleep\x0060\x00"))
            if helper: os.kill(int(entry.name), signal.SIGTERM)
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            pass

def system_volume(value=None):
    """Read/set PipeWire's default sink (the active JBL/TV output)."""
    target = "@DEFAULT_AUDIO_SINK@"
    try:
        if value is not None:
            # PipeWire permits a modest amplified range. Reflect it in the web
            # remote so an active JBL/TV sink at (for example) 113% is neither
            # misreported nor unexpectedly snapped down to 100 on first touch.
            level = max(0, min(150, round(float(value))))
            subprocess.run(["wpctl", "set-volume", target, f"{level}%"], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
        raw = subprocess.check_output(["wpctl", "get-volume", target], text=True, timeout=2)
        match = re.search(r"([0-9]+(?:\.[0-9]+)?)", raw)
        return {"available": True, "percent": round(float(match.group(1)) * 100) if match else None,
                "muted": "MUTED" in raw}
    except Exception:
        return {"available": False, "percent": None, "muted": False}

# Screensavers/lockers that would black out or lock the TV during a film.  They
# are killed rather than merely inhibited because inhibition needs a live D-Bus
# cookie holder, which does not survive an agent restart mid-playback.
SCREENSAVERS = ["xfce4-screensaver", "xscreensaver", "light-locker", "gnome-screensaver", "mate-screensaver"]

def sync_screensaver(active):
    """Hold X blanking (and any screensaver daemon) off while media plays."""
    global saved_blanking
    if not shutil.which("xset"): return
    try:
        if active:
            if saved_blanking is None:
                raw = subprocess.check_output(["xset", "q"], text=True, timeout=2)
                blank = re.search(r"timeout:\s*(\d+)\s+cycle:\s*(\d+)", raw)
                saved_blanking = ((blank.group(1), blank.group(2)) if blank else ("600", "600"),
                                  "DPMS is Enabled" in raw)
                for name in SCREENSAVERS:
                    subprocess.run(["pkill", "-x", name], check=False,
                                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            # Re-asserted on every poll: a screensaver started later, or an X
            # setting changed by the desktop, would otherwise win.
            subprocess.run(["xset", "s", "off", "-dpms"], check=False, timeout=2,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        elif saved_blanking:
            (timeout, cycle), dpms = saved_blanking
            subprocess.run(["xset", "s", timeout, cycle], check=False, timeout=2,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            if dpms: subprocess.run(["xset", "+dpms"], check=False, timeout=2,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            saved_blanking = None
    except Exception:
        pass

def sync_inhibitor(active):
    global inhibitor, idle_jiggler
    if active and (not inhibitor or inhibitor.poll() is not None):
        try:
            inhibitor = subprocess.Popen([
                "systemd-inhibit", "--what=idle:sleep", "--mode=block",
                "--why=TV playback is active", "sleep", "infinity"
            ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except Exception:
            inhibitor = None
    elif not active and inhibitor and inhibitor.poll() is None:
        inhibitor.terminate()
        inhibitor = None
    # systemd-inhibit blocks system sleep, but X's own blanking timer and a
    # desktop screensaver are separate mechanisms that still black out the TV
    # mid-film.  Suppress those for real playback only, and put them back after.
    sync_screensaver(active)

def jellyfin_artwork(media_path):
    """Return Jellyfin's matched primary artwork for this exact media file.

    Jellyfin stores the canonical artwork path locally. Reading the database
    read-only avoids an API key and gives this UI the same matching artwork the
    media server uses. Episodes inherit their series poster when they have no
    individual image.
    """
    if not os.path.exists(JELLYFIN_DB): return None
    jf_path = media_path.replace("/home/ard/Media/", "/media/", 1)
    db = sqlite3.connect(f"file:{JELLYFIN_DB}?mode=ro", uri=True, timeout=2)
    try:
        row = db.execute("SELECT Id, SeriesId, ParentId FROM BaseItems WHERE Path = ?", (jf_path,)).fetchone()
        if not row: return None
        targets = [x for x in row if x]
        marks = ",".join("?" for _ in targets)
        image = db.execute(f"SELECT Path FROM BaseItemImageInfos WHERE ItemId IN ({marks}) AND ImageType = 0 "
                           "ORDER BY CASE ItemId WHEN ? THEN 0 ELSE 1 END LIMIT 1", (*targets, row[0])).fetchone()
        if not image: return None
        source = image[0].replace("/config/", JELLYFIN_CONFIG + "/", 1)
        return source if source.startswith(JELLYFIN_CONFIG + os.sep) and os.path.isfile(source) else None
    finally:
        db.close()

def thumbnail(path):
    """Create one stable visual preview without decoding the whole video.

    The fraction is pseudo-random but deterministic per file, avoiding title
    cards that all show opening credits while keeping cache hits permanent.
    """
    real = os.path.realpath(path)
    if not real.startswith("/home/ard/Media/") or not re.search(r"\.(mkv|mp4|avi|webm|m4v)$", real, re.I):
        raise ValueError("invalid media path")
    stat = os.stat(real)
    key = hashlib.sha256(f"v2:{real}:{stat.st_size}:{stat.st_mtime_ns}".encode()).hexdigest()
    os.makedirs(THUMB_ROOT, exist_ok=True)
    out = os.path.join(THUMB_ROOT, key + ".jpg")
    if os.path.exists(out): return out
    with thumb_slots:
        if os.path.exists(out): return out
        artwork = jellyfin_artwork(real)
        if artwork:
            # Jellyfin's Primary art is already the title/episode match, so it
            # is both faster and more accurate than choosing an arbitrary frame.
            shutil.copyfile(artwork, out)
            return out
        probe = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                "-of", "default=noprint_wrappers=1:nokey=1", real],
                               capture_output=True, text=True, timeout=15)
        try: duration = float(probe.stdout.strip())
        except (ValueError, TypeError): duration = 0
        if duration <= 0: raise ValueError("video duration is not available yet")
        fraction = .20 + (int(key[:2], 16) / 255) * .20
        # A .part file is safe to inspect only after it has meaningful data;
        # ffmpeg still remains the final authority on whether it is playable.
        seek = max(1, duration * fraction)
        tmp = out + ".tmp.jpg"
        try:
            subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{seek:.3f}", "-i", real,
                            "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "4", "-y", tmp],
                           check=True, timeout=45)
            os.replace(tmp, out)
        finally:
            if os.path.exists(tmp): os.unlink(tmp)
    return out

def external_vlc():
    """Return a running VLC PID not launched by us, if one exists.

    VLC exposes standard MPRIS controls on the logged-in user's D-Bus session.
    This lets the web UI see/control a VLC opened from the desktop too, rather
    than pretending nothing is playing merely because the agent did not start it.
    """
    try:
        mine = str(proc.pid) if proc and proc.poll() is None else None
        rows = subprocess.check_output(["pgrep", "-x", "vlc"], text=True,
                                       stderr=subprocess.DEVNULL).split()
        return next((pid for pid in rows if pid != mine), None)
    except Exception:
        return None

def mpris(args):
    """Small playerctl-compatible subset, with a D-Bus fallback.

    playerctl is convenient but isn't installed on this laptop. VLC already
    publishes MPRIS, so use the session bus directly instead of making external
    VLC instances read-only.
    """
    if shutil.which("playerctl"):
        return subprocess.check_output(["playerctl", "--player=vlc", *args], text=True,
                                       stderr=subprocess.DEVNULL, timeout=2).strip()
    service, obj, iface = "org.mpris.MediaPlayer2.vlc", "/org/mpris/MediaPlayer2", "org.mpris.MediaPlayer2.Player"
    if args == ["status"]:
        raw = subprocess.check_output(["busctl", "--user", "get-property", service, obj, iface, "PlaybackStatus"], text=True, timeout=2)
        return re.search(r'"(.*?)"', raw).group(1)
    if args == ["position"]:
        raw = subprocess.check_output(["busctl", "--user", "get-property", service, obj, iface, "Position"], text=True, timeout=2)
        return re.search(r"-?\d+", raw).group(0)
    # Metadata formatting is only used for friendly labels. Return raw D-Bus
    # output; external_vlc_state extracts title/length from it below.
    if args[:1] == ["metadata"]:
        return subprocess.check_output(["busctl", "--user", "get-property", service, obj, iface, "Metadata"], text=True, timeout=2)
    if args[0] == "seek":
        subprocess.check_output(["busctl", "--user", "call", service, obj, iface, "Seek", "x", str(int(args[1]))], text=True, timeout=2)
        return ""
    if args[0] == "set-position":
        meta = subprocess.check_output(["busctl", "--user", "get-property", service, obj, iface, "Metadata"], text=True, timeout=2)
        track = re.search(r'mpris:trackid"\s+o\s+"([^"]+)"', meta)
        if not track: raise RuntimeError("VLC did not expose a current track")
        subprocess.check_output(["busctl", "--user", "call", service, obj, iface, "SetPosition", "ox",
                                 track.group(1), str(int(float(args[1]) * 1_000_000))], text=True, timeout=2)
        return ""
    method = {"play-pause": "PlayPause", "pause": "Pause", "play": "Play", "next": "Next",
              "previous": "Previous", "stop": "Stop"}.get(args[0])
    if not method: raise RuntimeError("unsupported MPRIS command")
    subprocess.check_output(["busctl", "--user", "call", service, obj, iface, method], text=True, timeout=2)
    return ""

def external_vlc_state(pid):
    out = {"playing": True, "player": "vlc", "item": None, "position": None,
           "duration": None, "paused": False, "external": True, "controllable": True, "pid": pid}
    try:
        # Each busctl call takes roughly 300ms on this desktop. Run independent
        # MPRIS reads together so a refreshed browser gets state in one round.
        with ThreadPoolExecutor(max_workers=3) as pool:
            status_f = pool.submit(mpris, ["status"])
            metadata_f = pool.submit(mpris, ["metadata", "--format", "{{xesam:title}}"])
            position_f = pool.submit(mpris, ["position"])
            status, meta, raw_position = status_f.result(), metadata_f.result(), position_f.result()
        out["paused"] = status.lower() != "playing"
        if shutil.which("playerctl"):
            title, url, length_us = meta, mpris(["metadata", "--format", "{{xesam:url}}"]), mpris(["metadata", "--format", "{{mpris:length}}"])
        else:
            title_m = re.search(r'xesam:title"\s+s\s+"([^"]+)"', meta)
            url_m = re.search(r'xesam:url"\s+s\s+"([^"]+)"', meta)
            len_m = re.search(r'mpris:length"\s+x\s+(\d+)', meta)
            title, url, length_us = (title_m.group(1) if title_m else ""), (url_m.group(1) if url_m else ""), (len_m.group(1) if len_m else "")
        local_path = urllib.request.url2pathname(url.removeprefix("file://")) if url.startswith("file://") else ""
        out["item"] = {"name": title or os.path.basename(local_path) or "VLC", "path": local_path or None}
        out["path"] = local_path or None
        # MPRIS positions are microseconds, unlike playerctl's seconds.
        pos = float(raw_position)
        out["position"] = pos if shutil.which("playerctl") else pos / 1_000_000
        out["duration"] = int(length_us) / 1_000_000 if length_us.isdigit() else None
    except Exception:
        # Detection is still valuable if playerctl/MPRIS is unavailable.
        out["item"] = {"name": "VLC is open"}
        out["controllable"] = False
    return out

def persist_external_progress(state):
    """Keep a VLC process that survived an agent restart in watch history."""
    global last_external_report
    if time.monotonic() - last_external_report < 2: return
    media = state.get("item") or {}
    path, pos, dur = media.get("path"), state.get("position"), state.get("duration")
    if not path or pos is None or dur is None: return
    try:
        body = json.dumps({"path": path, "name": media.get("name"), "position": pos, "duration": dur}).encode()
        urllib.request.urlopen(urllib.request.Request(CATALOG + "/api/progress-path", data=body,
            headers={"Content-Type": "application/json"}), timeout=3).close()
        last_external_report = time.monotonic()
    except Exception: pass

def connected_displays():
    """Every connected output that currently has a mode, with its geometry.

    An output can be "connected" while switched off; those have no mode and so
    no geometry, and moving a window there would send it nowhere visible.
    """
    found = []
    try:
        out = subprocess.check_output(["xrandr", "--query"], text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            m = re.match(r"^(\S+) connected (primary )?(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", line)
            if m:
                found.append({"output": m.group(1), "primary": bool(m.group(2)),
                              "width": int(m.group(3)), "height": int(m.group(4)),
                              "x": int(m.group(5)), "y": int(m.group(6))})
    except Exception: pass
    return found

def display_kind(display):
    output = display["output"]
    return ("TV / HDMI" if output.startswith("HDMI") else
            "Laptop screen" if output.startswith(("eDP", "LVDS")) else
            "External display" if output.startswith(("DP", "DisplayPort", "VGA", "DVI")) else output)

def display_label(display, all_displays):
    """A name a person recognises on the remote, not an X11 connector id.

    The resolution is only added when two outputs would otherwise read the same,
    because it truncates the select on a phone for no benefit.
    """
    kind = display_kind(display)
    if sum(1 for d in all_displays if display_kind(d) == kind) > 1:
        return f"{kind} · {display['width']}×{display['height']}"
    return kind

def tv_geometry():
    """Return the top-left pixel of a connected HDMI display, if one exists.
    KWin chooses a fullscreen output from the window's initial position.  This
    keeps normal laptop playback untouched while making a connected TV the
    natural destination, regardless of its brand/model.
    """
    hdmi = next((d for d in connected_displays() if d["output"].startswith("HDMI")), None)
    return (hdmi["output"], hdmi["width"], hdmi["height"], hdmi["x"], hdmi["y"]) if hdmi else None

def display_containing(x, y, w, h):
    """Which output holds the centre of this window."""
    cx, cy = x + w // 2, y + h // 2
    for d in connected_displays():
        if d["x"] <= cx < d["x"] + d["width"] and d["y"] <= cy < d["y"] + d["height"]:
            return d["output"]
    return None

def vlc_processes(root_pid):
    """Return VLC's launcher PID and short-lived child PIDs."""
    pids = {str(root_pid)}
    try:
        rows = subprocess.check_output(["ps", "-eo", "pid=,ppid="], text=True,
                                       stderr=subprocess.DEVNULL).splitlines()
        # A couple of passes is enough for VLC's X11 helper process to appear.
        for _ in range(4):
            before = len(pids)
            for row in rows:
                cols = row.split()
                if len(cols) == 2 and cols[1] in pids: pids.add(cols[0])
            if len(pids) == before: break
    except Exception: pass
    return pids

# ---------- web pages on the TV ----------
# Chromium-family browsers hand a new window to the *running* instance, so the
# process we spawn exits immediately and closing must target the window, never
# the process — killing "brave" would take the user's whole desktop session.
WEB_BROWSERS = ("brave", "brave-browser", "google-chrome-stable", "google-chrome", "chromium", "chromium-browser", "firefox")
web_window = None

def browser_binary():
    for name in WEB_BROWSERS:
        found = shutil.which(name)
        if found: return found, name
    return None, None

def window_list():
    """Every managed window: id, pid, geometry and class.

    wmctrl prints "<7 fixed columns> <class> <host> <title>", and a WM_CLASS can
    itself contain spaces — Chrome puts its profile directory in there, which is
    the only thing distinguishing drive's browser from the user's own.  Splitting
    on whitespace alone therefore truncates the class and prepends the hostname to
    the title, so cut the remainder on the host instead.
    """
    rows = []
    host = socket.gethostname()
    try:
        out = subprocess.check_output(["wmctrl", "-lpGx"], text=True, stderr=subprocess.DEVNULL)
    except Exception:
        return rows
    for line in out.splitlines():
        cols = line.split(None, 7)
        if len(cols) < 8: continue
        rest, marker = cols[7], f" {host} "
        if marker in rest: klass, title = rest.split(marker, 1)
        else: klass, title = rest.split(None, 1)[0], ""
        rows.append({"id": cols[0], "pid": cols[2], "x": int(cols[3]), "y": int(cols[4]),
                     "width": int(cols[5]), "height": int(cols[6]), "klass": klass.lower(),
                     "title": title})
    return rows

def open_web_page(url, output=None):
    """Open a page in the desktop browser, on the TV, fullscreen."""
    global web_window
    parsed = urlparse(str(url or "").strip())
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("enter a full web address, for example https://youtube.com")
    binary, name = browser_binary()
    if not binary: return {"ok": False, "error": "No supported browser is installed on the laptop"}
    before = {w["id"] for w in window_list()}
    subprocess.Popen([binary, "--new-window", parsed.geturl()],
                     stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 15
    fresh = None
    while time.monotonic() < deadline and not fresh:
        time.sleep(.3)
        fresh = next((w for w in window_list()
                      if w["id"] not in before and name.split("-")[0] in w["klass"]), None)
    if not fresh:
        return {"ok": True, "opened": True, "placed": False,
                "message": "Opened in the browser, but its window could not be found to move to the TV."}
    remember_web_window(fresh["id"])
    target = next((d for d in connected_displays() if d["output"] == output), None) if output else None
    target = target or next((d for d in connected_displays() if d["output"].startswith("HDMI")), None)
    placed = place_on_display(target, seconds=2.5, windows=[fresh["id"]]) if target else False
    return {"ok": True, "opened": True, "placed": placed, "window": web_window,
            "message": f"Opened on {display_label(target, connected_displays())}." if placed else "Opened in the browser."}

# Keys a TV remote may send to a web video.  An allow-list keeps this from
# becoming a general keyboard into the desktop.
WEB_KEYS = {"playpause": "space", "youtube-playpause": "k", "fullscreen": "f", "mute": "m",
            "back": "Left", "forward": "Right", "up": "Up", "down": "Down",
            "escape": "Escape", "reload": "F5", "next": "shift+n"}

def web_command(action, value=None):
    global web_window
    windows = {w["id"]: w for w in window_list()}
    live = set(windows)
    if web_window not in live:
        adopted = adopt_tv_browser_window(windows)
        if adopted: remember_web_window(adopted)
    if action == "close":
        if not web_window or web_window not in live:
            return {"ok": False, "error": "No page opened from here is still open"}
        subprocess.run(["wmctrl", "-i", "-c", web_window], check=False)
        remember_web_window(None)
        return {"ok": True, "message": "Closed the page on the TV"}
    if action == "focus":
        if not web_window or web_window not in live: return {"ok": False, "error": "That page is no longer open"}
        subprocess.run(["wmctrl", "-i", "-a", web_window], check=False)
        return {"ok": True}
    if action == "display":
        target = next((d for d in connected_displays() if d["output"] == value), None)
        if not target: raise ValueError("that display is not connected")
        if not web_window or web_window not in live: return {"ok": False, "error": "That page is no longer open"}
        place_on_display(target, seconds=1.6, windows=[web_window])
        return {"ok": True, "message": f"Moved the page to {display_label(target, connected_displays())}"}
    key = WEB_KEYS.get(str(action or "").lower())
    if not key: return {"ok": False, "error": "Unsupported page control"}
    if not shutil.which("xdotool"): return {"ok": False, "error": "xdotool is not installed on the laptop"}
    if not web_window or web_window not in live:
        return {"ok": False, "error": "No page opened from here is still open"}
    # Chromium ignores synthetic keys sent to an unfocused window, so focus it
    # first — on a TV that is what the viewer expects anyway.
    subprocess.run(["xdotool", "windowactivate", "--sync", web_window], check=False, timeout=5)
    subprocess.run(["xdotool", "key", "--clearmodifiers", key], check=False, timeout=5)
    return {"ok": True}

# ---------- drive: a scriptable browser on the TV ----------
# The keyboard pad above is a blunt instrument — it types at whatever window has
# focus and can only guess whether the page obeyed.  drive drives a Chrome of its
# own over CDP, so "pause" reads the <video> back and tells us it really paused,
# and per-site scripts (.drive/plugins/tv.plugin.ts) turn YouTube's or Netflix's
# own player API into buttons the phone can render.
#
# The daemon is a long-lived process holding that warm Chrome; we speak its
# newline-JSON protocol over a unix socket (~10 ms per call).  Its path is
# derived exactly as the daemon derives it: sha1 of the realpath'd repo root.
DRIVE_ROOT = "/home/ard/web/tv"
DRIVE_CLI = os.path.join(DRIVE_ROOT, "scripts", "drive.sh")
DRIVE_SESSION = "tv"
DRIVE_SOCKET = "/tmp/drive-%s.sock" % hashlib.sha1(
    os.path.realpath(DRIVE_ROOT).encode()).hexdigest()[:12]
# The daemon serialises runs anyway; holding the lock keeps a slow page load from
# interleaving two half-read replies on one socket.
drive_lock = threading.Lock()

def drive_available():
    return os.path.exists(DRIVE_CLI)

def drive_send(request, timeout):
    """One request → one response over the daemon's newline-JSON socket."""
    connection = socket.socket(socket.AF_UNIX)
    connection.settimeout(timeout)
    try:
        connection.connect(DRIVE_SOCKET)
        connection.sendall((json.dumps(request) + "\n").encode())
        chunks = b""
        while b"\n" not in chunks:
            piece = connection.recv(65536)
            if not piece: raise ConnectionError("the drive daemon closed the connection")
            chunks += piece
        return json.loads(chunks.split(b"\n", 1)[0].decode())
    finally:
        connection.close()

def drive_cli(*args, timeout=90):
    subprocess.run([DRIVE_CLI, *args], check=False, timeout=timeout,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                   cwd=DRIVE_ROOT, env={**os.environ, "DRIVE_SESSION": DRIVE_SESSION})

def drive_boot(fresh=False, timeout=90):
    """Start the daemon by running the CLI once; it stays warm afterwards."""
    if fresh: drive_cli("stop", timeout=20)
    drive_cli("codemode", "return 1", timeout=timeout)

def drive_run(code, timeout=60):
    """Run JS in the daemon (Node side, `browser` in scope) and return its value."""
    if not drive_available():
        raise RuntimeError("the drive browser tooling is not installed on the laptop")
    request = {"op": "run", "code": code, "session": DRIVE_SESSION}
    with drive_lock:
        try:
            response = drive_send(request, timeout)
        except (FileNotFoundError, ConnectionRefusedError, ConnectionError, socket.timeout, OSError):
            # No daemon (first use, or the laptop rebooted) — start one and retry
            # once.  A second failure is a real fault worth showing the user.
            drive_boot()
            response = drive_send(request, timeout)
        # A daemon that recycled itself can come back unable to load its own
        # TypeScript, and then every call fails identically until someone runs
        # `drive stop` by hand.  Do that here instead: it is a restart, not a
        # user-visible fault.
        if "harness failed before your code ran" in str(response.get("error") or ""):
            drive_boot(fresh=True)
            response = drive_send(request, timeout)
    if response.get("op") == "error": raise RuntimeError(response.get("error") or "drive refused the request")
    if not response.get("ok"): raise RuntimeError(response.get("error") or "the page did not respond")
    return response.get("result")

def drive_call(method, params=None):
    """Call one browser.tv.* verb with JSON-safe arguments."""
    return drive_run("return await browser.tv.%s(%s)" % (method, json.dumps(params or {})))

def drive_window(windows=None):
    """The drive Chrome window, if it is mapped.

    Its WM_CLASS carries the port-keyed profile directory drive launches with,
    which is what separates it from the browser the user runs themselves — we
    must never move or minimise their own window.
    """
    for window in (windows if windows is not None else window_list()):
        if "state/drive/chrome" in window["klass"]: return window
    return None

def drive_place(display=None, fullscreen=True):
    """Put the drive window on a display (the TV unless told otherwise)."""
    window = drive_window()
    if not window: return False
    displays = connected_displays()
    target = next((d for d in displays if d["output"] == display), None) if display else None
    target = target or next((d for d in displays if d["output"].startswith("HDMI")), None) or next(iter(displays), None)
    if not target: return False
    placed = place_on_display(target, seconds=2.5, windows=[window["id"]])
    if fullscreen:
        subprocess.run(["wmctrl", "-i", "-r", window["id"], "-b", "add,fullscreen"], check=False)
    return placed

# The site manifest is static data compiled into the plugin, but reading it needs
# the daemon, so it is fetched once and kept.  A failed fetch is retried at most
# once a minute — state is polled while the Web tab is open.
drive_sites = {"items": None, "tried": 0.0}

def web_sites():
    if drive_sites["items"] is not None: return drive_sites["items"]
    if not drive_available() or time.monotonic() - drive_sites["tried"] < 60: return []
    drive_sites["tried"] = time.monotonic()
    try:
        drive_sites["items"] = (drive_call("sites") or {}).get("sites") or []
    except Exception as error:
        print("drive sites:", error, flush=True)
        return []
    return drive_sites["items"]

def web_open(url=None, site=None, search=None, display=None):
    """Open a page on the TV and hand back that site's live control surface."""
    if not drive_available(): return open_web_page(url, display)
    params = {k: v for k, v in (("url", url), ("site", site), ("search", search)) if v}
    if not params: raise ValueError("enter an address, or pick a site")
    state = drive_call("open", params)
    placed = drive_place(display)
    message = "Opened on the TV." if placed else "Opened, but the window could not be moved to the TV."
    # A web page fullscreen on the TV hides the player without stopping it, and a
    # film still running behind a YouTube video is a confusing way to find out.
    running = False
    try:
        current = player_state()
        running = bool(current.get("playing") and not current.get("paused"))
    except Exception: pass
    if placed and running:
        message += "  The player is still running behind it — stop it from the remote for quiet."
    return {**state, "ok": True, "placed": placed, "message": message}

def web_control(action, value=None):
    """One control from the phone: a window op, or a page op run through drive."""
    action = str(action or "")
    if action == "close": return web_close()
    if action == "focus":
        window = drive_window()
        if not window: return {"ok": False, "error": "No page is open on the TV"}
        subprocess.run(["wmctrl", "-i", "-a", window["id"]], check=False)
        return {"ok": True}
    if action == "display":
        if not drive_place(value): return {"ok": False, "error": "No page is open on the TV"}
        return {"ok": True, "message": "Moved the page"}
    if action == "reload":
        drive_run("await browser.reload({ wait: true }); return true")
        return {**drive_call("state"), "ok": True}
    if not drive_available(): return web_command(action, value)
    return drive_call("run", {"action": action, "value": value})

def web_close():
    """Leave the TV blank without ending the browser — the daemon stays warm."""
    window = drive_window()
    try:
        drive_run("try { await browser.tv.run({ action: 'pause' }); } catch {}"
                  " await browser.goto('about:blank'); return true", timeout=20)
    except Exception as error:
        print("drive close:", error, flush=True)
    if window:
        subprocess.run(["wmctrl", "-i", "-r", window["id"], "-b", "remove,fullscreen"], check=False)
        time.sleep(.12)
        if shutil.which("xdotool"):
            subprocess.run(["xdotool", "windowminimize", window["id"]], check=False, timeout=5)
    return {"ok": True, "message": "Closed the page on the TV"}

def web_page_state():
    """What the Web tab shows.  Deliberately does NOT touch drive unless its
    window already exists, so polling can never conjure a browser onto the TV."""
    if not drive_available(): return web_state()
    displays = connected_displays()
    windows = window_list()
    window = drive_window(windows)
    state = {"available": drive_available(), "engine": "drive", "sites": web_sites(),
             "open": bool(window), "title": window["title"] if window else None,
             "display": display_containing(window["x"], window["y"], window["width"], window["height"]) if window else None,
             "displays": [{**d, "label": display_label(d, displays)} for d in displays]}
    if not window: return state
    try:
        page = drive_call("state")
    except Exception as error:
        return {**state, "error": str(error)}
    # A blanked page is "not open" as far as the viewer is concerned.
    if str(page.get("url") or "").startswith("about:"): return {**state, "open": False}
    return {**state, **page, "open": True}

WEB_STATE_FILE = "/home/ard/web/tv/catalog/web-window.json"

def remember_web_window(window_id):
    global web_window
    web_window = window_id
    try:
        with open(WEB_STATE_FILE, "w") as handle: json.dump({"window": window_id}, handle)
    except Exception: pass

def restore_web_window():
    global web_window
    try:
        with open(WEB_STATE_FILE) as handle: web_window = json.load(handle).get("window")
    except Exception: web_window = None

def adopt_tv_browser_window(live):
    """Control a browser window already showing on the TV.

    The agent restarts more often than a browser window closes, and a page the
    user opened from the desktop is just as much "the thing on the TV".
    """
    _binary, name = browser_binary()
    if not name: return None
    family = name.split("-")[0]
    tv = next((d for d in connected_displays() if d["output"].startswith("HDMI")), None)
    for window in live.values():
        if family not in window["klass"]: continue
        where = display_containing(window["x"], window["y"], window["width"], window["height"])
        if tv and where == tv["output"]: return window["id"]
    return None

def web_state():
    live = {w["id"]: w for w in window_list()}
    binary, name = browser_binary()
    open_here = web_window if web_window in live else adopt_tv_browser_window(live)
    if open_here and open_here != web_window: remember_web_window(open_here)
    return {"available": bool(binary), "browser": name, "open": bool(open_here),
            "title": live[open_here]["title"] if open_here else None,
            "display": display_containing(live[open_here]["x"], live[open_here]["y"],
                                          live[open_here]["width"], live[open_here]["height"]) if open_here else None,
            "displays": [{**d, "label": display_label(d, connected_displays())} for d in connected_displays()]}

def player_windows(pids=None):
    """X11 windows belonging to the player, with their geometry.

    PID is authoritative when we launched the player. Class matching also covers
    VLC builds that re-parent their X11 window, and a VLC opened from the
    desktop, which we still want to be able to move to the TV.
    """
    rows = []
    try:
        windows = subprocess.check_output(["wmctrl", "-lpGx"], text=True, stderr=subprocess.DEVNULL)
    except Exception:
        return rows
    for line in windows.splitlines():
        cols = line.split(None, 9)
        if len(cols) < 9: continue
        wid, pid, wx, wy, ww, wh, klass = cols[0], cols[2], *map(int, cols[3:7]), cols[7].lower()
        if (pids and pid in pids) or "vlc" in klass or "mpv" in klass:
            rows.append({"id": wid, "x": wx, "y": wy, "width": ww, "height": wh})
    return rows

def place_on_display(display, seconds=10, alive=None, pid=None, windows=None):
    """Hold the player window on one output while the window manager settles.

    This is deliberately bounded in time.  KWin/VLC can briefly remap or
    maximize the window after it first appears, so a single move is not
    reliable; conversely, we must never keep fighting a user who moves the
    window later during playback.
    """
    if not display: return False
    w, h, x, y = display["width"], display["height"], display["x"], display["y"]
    output = display.get("output")
    moved = False
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline and (alive is None or alive()):
        try:
            pids = vlc_processes(pid) if pid else None
            candidates = ([w for w in window_list() if w["id"] in windows] if windows
                          else player_windows(pids))
            for window in candidates:
                # Centre-based, because a window manager legitimately offsets a
                # restored window by its panel/decoration before it is
                # fullscreened again.
                placed = (display_containing(window["x"], window["y"], window["width"], window["height"]) == output
                          and window["width"] >= w * .9 and window["height"] >= h * .9)
                if placed:
                    moved = True
                    continue
                # A fullscreen/maximized window ignores moves.  wmctrl accepts at
                # most two properties per request, so clearing fullscreen and
                # maximization in one call silently does nothing — which is why
                # moving a *playing* (already fullscreen) window used to fail.
                subprocess.run(["wmctrl", "-i", "-r", window["id"], "-b", "remove,fullscreen"], check=False)
                time.sleep(.12)
                subprocess.run(["wmctrl", "-i", "-r", window["id"], "-b", "remove,maximized_vert,maximized_horz"], check=False)
                time.sleep(.12)
                subprocess.run(["wmctrl", "-i", "-r", window["id"], "-e", f"0,{x},{y},{w},{h}"], check=False)
                time.sleep(.08)
                subprocess.run(["wmctrl", "-i", "-r", window["id"], "-b", "add,fullscreen"], check=False)
        except Exception: pass
        time.sleep(.20)
    return moved

def place_on_tv(p, seconds=10):
    target = next((d for d in connected_displays() if d["output"].startswith("HDMI")), None)
    place_on_display(target, seconds, alive=lambda: p.poll() is None, pid=p.pid)

def current_display():
    """The output the player window is on right now, if it can be determined."""
    windows = player_windows(vlc_processes(proc.pid) if proc and proc.poll() is None else None)
    for window in windows:
        found = display_containing(window["x"], window["y"], window["width"], window["height"])
        if found: return found
    return None

def display_options():
    """Displays the player window can be sent to, plus where it is now."""
    found = connected_displays()
    active = current_display() if found else None
    live = bool(proc and proc.poll() is None) or bool(external_vlc())
    return {"items": [{**d, "label": display_label(d, found), "current": d["output"] == active} for d in found],
            "current": active,
            "message": None if live else "Start playback to move the player between displays."}

def move_player_to_display(output):
    """Send the running player window to a named output and fullscreen it."""
    if not isinstance(output, str) or not output:
        raise ValueError("choose a display")
    target = next((d for d in connected_displays() if d["output"] == output), None)
    if not target: raise ValueError("that display is not connected")
    if not (proc and proc.poll() is None) and not external_vlc():
        return {"ok": False, "error": "No player window is open"}
    if not player_windows(vlc_processes(proc.pid) if proc and proc.poll() is None else None):
        return {"ok": False, "error": "The player window is not visible yet"}
    # Bounded so a deliberate press still feels immediate; the window manager
    # occasionally needs a second attempt after leaving fullscreen.
    moved = place_on_display(target, seconds=1.6, pid=proc.pid if proc and proc.poll() is None else None)
    return {"ok": True, "display": output, "settled": moved}

def spawn(path, start, playlist=None, sub_file=None):
    global player, buffer_guard, playlist_items, playlist_paths
    buffer_guard = {"warning": False, "ratio": None, "until": None}
    entries = playlist if isinstance(playlist, list) and playlist else [{"path": path}]
    paths = [x.get("path").replace(DATA_PREFIX, HOST_PREFIX, 1) for x in entries
             if isinstance(x, dict) and isinstance(x.get("path"), str)] or [path]
    playlist_items = [x.get("item") for x in entries if isinstance(x, dict) and isinstance(x.get("item"), dict)]
    playlist_paths = paths
    persist_session()
    if shutil.which("mpv"):
        player = "mpv"
        try: os.unlink(MPV_SOCK)
        except FileNotFoundError: pass
        return subprocess.Popen(["mpv", "--fs", "--slang=eng,en", f"--start={start}",
                                 *( [f"--sub-file={sub_file}"] if sub_file else [] ),
                                 f"--input-ipc-server={MPV_SOCK}", *paths])
    player = "vlc"
    # --codec avcodec: VLC's native eac3 decoder fails ("too low audio sample frequency (0)")
    # on DDP/Atmos tracks and exits; libavcodec handles them fine.
    target = tv_geometry()
    # Do *not* ask VLC to fullscreen yet.  XFCE/KWin fullscreen a new VLC window
    # on the primary/laptop output before honoring coordinates.  place_on_tv()
    # moves the normal window first, then fullscreenes it on HDMI.
    position = ([f"--video-x={target[3]}", f"--video-y={target[4]}"] if target else [])
    # VLC only picks up an external subtitle file at launch, so a freshly
    # downloaded one arrives with the relaunch rather than over the RC socket.
    # With an explicit file, do not also ask VLC to prefer an embedded English
    # track — it would win, and the whole point was to replace it.
    subtitle = [f"--sub-file={sub_file}"] if sub_file else []
    language = [] if sub_file else ["--sub-language=en"]
    p = subprocess.Popen(["vlc", *position, *( [] if target else ["--fullscreen"] ), *language, "--codec", "avcodec", f"--start-time={start}",
                             *subtitle, "--extraintf", "rc", "--rc-host", f"{VLC_RC[0]}:{VLC_RC[1]}",
                             "--play-and-exit", *paths])
    return p

def stop_current(save=True):
    """Fully retire VLC before a replacement claims its RC port.

    Merely terminating VLC and sleeping briefly left the old RC listener alive
    on some launches. The report loop then attributed that old position to the
    new episode, producing identical resume times and unreliable controls.
    """
    global proc
    if not (proc and proc.poll() is None): return
    if save: persist_laptop_progress()
    proc.terminate()
    try: proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        try: proc.wait(timeout=2)
        except subprocess.TimeoutExpired: pass

def stop_for_replacement():
    """Clear an owned *or recovered* VLC before launching a new title.

    After an agent restart `proc` is intentionally empty while the previous
    VLC remains discoverable through MPRIS. Starting another instance then
    leaves that older one holding the RC port, so the new player cannot be
    controlled. Choosing a new title explicitly means replacement.
    """
    if proc and proc.poll() is None:
        stop_current()
    elif external_vlc():
        subprocess.run(["pkill", "-x", "vlc"], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 3
    while time.monotonic() < deadline and (vlc_rc_available() or external_vlc()):
        time.sleep(.05)

def playlist_position():
    """Where VLC is in the queue, as a 0-based position.

    VLC's RC interface prints its own *item ids* ("|  *3 - Episode"), which start
    at 3 and are not queue positions. Reading them as indexes silently attributed
    every auto-advanced episode's position to the wrong file — which is why an
    episode VLC moved to on its own was never remembered. The order of the listed
    entries is the queue order, so use that instead.
    """
    entries = vlc_playlist()
    for position, entry in enumerate(entries):
        if entry.get("current"):
            if position < len(playlist_paths):
                # Cross-check against the filename VLC is showing; a queue we did
                # not build (files added by hand) must not be mis-mapped.
                name = str(entry.get("name") or "")
                base = os.path.splitext(os.path.basename(playlist_paths[position]))[0]
                if not name or base.startswith(name[:24]) or name.startswith(base[:24]):
                    return position
            return position if position < len(playlist_paths) else None
    return None

def sync_playlist_item():
    """Move the persisted identity with VLC as it advances through the queue.

    Returns the previous item when the track changed, so the caller can close its
    watch session: VLC only advances a queue at the end of a file.
    """
    global item
    if player != "vlc" or not playlist_items: return None
    try:
        index = playlist_position()
        if index is None or not (0 <= index < len(playlist_items)) or not playlist_items[index]:
            return None
        if playlist_items[index] is item: return None
        previous = item
        item = playlist_items[index]
        persist_session()
        return previous
    except Exception:
        return None

def mpv_props():
    def q(prop):
        s = socket.socket(socket.AF_UNIX); s.settimeout(2); s.connect(MPV_SOCK)
        s.sendall((json.dumps({"command": ["get_property", prop]}) + "\n").encode())
        data = json.loads(s.recv(4096).decode().splitlines()[0]); s.close()
        return data.get("data")
    return q("time-pos"), q("duration")

def vlc_props():
    s = socket.create_connection(VLC_RC, timeout=2); s.settimeout(2)
    def q(cmd):
        s.sendall((cmd + "\n").encode())
        # VLC writes the response and its next `> ` prompt as independent
        # socket chunks.  The old one-read implementation occasionally read
        # only that leftover prompt for get_length, disabling seeking despite a
        # healthy player.  Keep reading a short bounded window until a complete
        # numeric response arrives.
        deadline = time.monotonic() + .55
        while time.monotonic() < deadline:
            ready, _, _ = select.select([s], [], [], max(0, deadline - time.monotonic()))
            if not ready: break
            text = s.recv(8192).decode(errors="ignore")
            nums = re.findall(r"(?m)^\s*(\d+)\s*$", text)
            if nums: return int(nums[-1])
        return None
    try:
        # VLC emits its RC banner immediately; wait only until it is actually
        # available rather than adding a fixed delay to every UI state refresh.
        if select.select([s], [], [], .15)[0]: s.recv(8192)
    except socket.timeout: pass
    pos, dur = q("get_time"), q("get_length")
    s.close(); return pos, dur

def mpv_command(command):
    s = socket.socket(socket.AF_UNIX); s.settimeout(2); s.connect(MPV_SOCK)
    s.sendall((json.dumps({"command": command}) + "\n").encode())
    data = json.loads(s.recv(4096).decode().splitlines()[0]); s.close()
    return data

def vlc_command(command):
    # Commands do not need the RC banner or a reply. Waiting for either added a
    # visible delay to every web remote button press.
    s = socket.create_connection(VLC_RC, timeout=.35)
    s.sendall((command + "\n").encode())
    s.close()

def vlc_text(command):
    s = socket.create_connection(VLC_RC, timeout=2); s.settimeout(.25)
    try: s.recv(8192) # banner
    except socket.timeout: pass
    s.sendall((command + "\n").encode())
    chunks = []
    while True:
        ready, _, _ = select.select([s], [], [], .2)
        if not ready: break
        try: chunks.append(s.recv(8192).decode(errors="ignore"))
        except socket.timeout: break
    s.close(); return "".join(chunks)

def vlc_playlist():
    raw = vlc_text("playlist")
    items = []
    for line in raw.splitlines():
        # VLC RC uses forms such as "|  - 0 - filename". Keep parsing lenient
        # across VLC versions and return a useful fallback for unusual titles.
        m = re.search(r"\|\s*(\*)?\s*(\d+)\s*-\s*(.+)$", line)
        if m:
            name = m.group(3).strip()
            if name not in ("Playlist", "Media Library"):
                items.append({"index": int(m.group(2)), "name": name, "current": bool(m.group(1))})
    return items

def vlc_rc_available():
    try:
        s = socket.create_connection(VLC_RC, timeout=.2); s.close()
        return True
    except OSError: return False

TRACK_KINDS = {
    "sub": {"rc": "strack", "mpv_property": "sid", "mpv_type": "sub", "noun": "Subtitle", "off": "Off"},
    "audio": {"rc": "atrack", "mpv_property": "aid", "mpv_type": "audio", "noun": "Audio", "off": "Audio off"},
}

def player_tracks(kind):
    """Return the real selectable tracks of one kind, including the active one.

    VLC's RC interface reports these as `strack`/`atrack`; mpv exposes the same
    data through JSON IPC. A recovered TV session still has its RC listener, so
    it remains fully inspectable even after the agent process is replaced.
    """
    spec = TRACK_KINDS[kind]
    owned = proc and proc.poll() is None
    if not owned and not vlc_rc_available():
        return {"items": [], "external": bool(external_vlc()),
                "message": f"{spec['noun']} tracks require a VLC session started by TV."}
    if owned and player == "mpv":
        tracks = mpv_command(["get_property", "track-list"]).get("data") or []
        selected = mpv_command(["get_property", spec["mpv_property"]]).get("data")
        items = [{"id": "no", "name": spec["off"], "current": selected in (False, "no", None)}]
        for t in tracks:
            if t.get("type") == spec["mpv_type"]:
                tid = t.get("id")
                label = t.get("title") or t.get("lang") or f"{spec['noun']} {tid}"
                items.append({"id": str(tid), "name": label, "current": tid == selected})
        return {"items": items}
    raw = vlc_text(spec["rc"])
    items = []
    for line in raw.splitlines():
        # VLC builds mark the active track either before the id or with a
        # trailing star: "| * 1 - English" / "| 2 - English *".
        m = re.search(r"\|\s*(\*)?\s*(-?\d+)\s*-\s*(.*?)(\s+\*)?$", line)
        if m:
            tid, name = m.group(2), m.group(3).strip()
            items.append({"id": tid, "name": spec["off"] if tid == "-1" else name,
                          "current": bool(m.group(1) or m.group(4))})
    return {"items": items, "message": f"No {spec['noun'].lower()} tracks are loaded." if not items else None}

def subtitle_tracks(): return player_tracks("sub")
def audio_tracks(): return player_tracks("audio")

def audio_outputs():
    """Every PipeWire sink the laptop can play through, active one first.

    The remote already sets the volume of whichever sink is default; this makes
    the choice of sink itself — laptop speakers, TV over HDMI, Bluetooth buds —
    something you can change from the sofa instead of from the desktop.
    """
    try:
        sinks = json.loads(subprocess.check_output(["pactl", "-f", "json", "list", "sinks"], text=True, timeout=5))
        default = subprocess.check_output(["pactl", "get-default-sink"], text=True, timeout=3).strip()
    except Exception:
        return {"items": [], "current": None, "message": "PipeWire is not answering on the laptop."}
    items = []
    for sink in sinks:
        name, props = sink.get("name") or "", sink.get("properties") or {}
        kind = ("Bluetooth" if name.startswith("bluez") or props.get("device.bus") == "bluetooth"
                else "TV / HDMI" if "hdmi" in name else "Laptop speakers")
        percent = next(iter((sink.get("volume") or {}).values()), {}).get("value_percent")
        detail = props.get("device.description") or sink.get("description") or name
        # A chipset model ("GB206 High Definition Audio Controller") tells you
        # nothing from the sofa; where the sound comes out does.  Bluetooth is
        # the exception — there the device name *is* the useful label.
        items.append({"id": name, "name": detail if kind == "Bluetooth" else kind, "detail": detail,
                      "kind": kind, "current": name == default, "muted": bool(sink.get("mute")),
                      "percent": int(str(percent).rstrip("%")) if str(percent).rstrip("%").isdigit() else None,
                      "active": sink.get("state") == "RUNNING"})
    items.sort(key=lambda s: (not s["current"], s["kind"], s["name"]))
    return {"items": items, "current": default,
            "message": None if items else "No audio outputs are available."}

def select_audio_output(name):
    if not isinstance(name, str) or not name: raise ValueError("choose an audio output")
    known = {s["id"] for s in audio_outputs()["items"]}
    if name not in known: raise ValueError("that audio output is no longer available")
    subprocess.run(["pactl", "set-default-sink", name], check=True, timeout=5)
    # A new default only affects future streams, so move what is already
    # playing: otherwise VLC keeps coming out of the old device.
    try:
        for line in subprocess.check_output(["pactl", "list", "short", "sink-inputs"], text=True, timeout=5).splitlines():
            stream = line.split("\t")[0].strip()
            if stream.isdigit():
                subprocess.run(["pactl", "move-sink-input", stream, name], check=False, timeout=5,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception: pass
    return {"ok": True, "output": name, "systemVolume": system_volume()}

def bluetoothctl(args, timeout=6):
    return subprocess.check_output(["bluetoothctl", *args], text=True, stderr=subprocess.DEVNULL, timeout=timeout)

def bluetooth_state():
    """Paired devices and whether each is connected, plus adapter power."""
    if not shutil.which("bluetoothctl"):
        return {"items": [], "powered": False, "available": False, "message": "bluetoothctl is not installed on the laptop."}
    try:
        powered = "Powered: yes" in bluetoothctl(["show"])
        paired = re.findall(r"^Device (\S+) (.+)$", bluetoothctl(["devices", "Paired"]), re.M)
        connected = {mac for mac, _ in re.findall(r"^Device (\S+) (.+)$", bluetoothctl(["devices", "Connected"]), re.M)}
    except Exception:
        return {"items": [], "powered": False, "available": False, "message": "The Bluetooth service is not responding."}
    items = [{"mac": mac, "name": name.strip(), "connected": mac in connected} for mac, name in paired]
    items.sort(key=lambda d: (not d["connected"], d["name"].lower()))
    return {"items": items, "powered": powered, "available": True,
            "message": None if items else "Pair a device in Blueman first; paired devices appear here."}

def bluetooth_power(on):
    bluetoothctl(["power", "on" if on else "off"])
    return {"ok": True, "powered": bool(on)}

def bluetooth_connect(mac, connect=True):
    """Connect/disconnect a paired device, reporting the real outcome.

    bluetoothctl exits 0 even when the device refuses, so the returned text is
    what decides — a silent failure on the remote is worse than a clear error.
    """
    if not re.fullmatch(r"(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}", str(mac or "")):
        raise ValueError("choose a paired Bluetooth device")
    if not any(d["mac"].lower() == mac.lower() for d in bluetooth_state()["items"]):
        raise ValueError("that device is not paired with this laptop")
    try:
        out = bluetoothctl(["connect" if connect else "disconnect", mac], timeout=25)
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": "The device did not answer. Wake it and try again."}
    ok = "successful" in out.lower()
    return {"ok": ok, "bluetooth": bluetooth_state(), "systemVolume": system_volume(),
            "error": None if ok else "Bluetooth refused the request. Wake the device and try again."}

# argv[0]/comm values a VLC (or the agent's mpv) can appear under.  `pkill -x
# vlc` missed every one of the others, which is why "force close" used to leave
# instances behind.
PLAYER_PROCESS_NAMES = {"vlc", "vlc-wrapper", "vlc-cache-gen", "cvlc", "qvlc", "svlc", "nvlc", "rvlc", "mpv"}

def player_pids():
    """Every running VLC/mpv process, matched on both comm and argv[0]."""
    me = os.getpid()
    found = {}
    try:
        rows = subprocess.check_output(["ps", "-eo", "pid=,stat=,comm=,args="], text=True,
                                       stderr=subprocess.DEVNULL).splitlines()
    except Exception:
        return found
    for row in rows:
        parts = row.split(None, 3)
        if len(parts) < 3 or not parts[0].isdigit(): continue
        pid, state, comm = int(parts[0]), parts[1], parts[2]
        # A killed VLC stays listed as a zombie until its parent reaps it.  It
        # owns no window and holds no device, so counting it as "still running"
        # would report a successful close as a frozen failure.
        if state.startswith("Z"): continue
        args = parts[3] if len(parts) > 3 else ""
        # Match the executable only: a media *file* named "…vlc…" must not make
        # an unrelated process look like a player.
        binary = os.path.basename(args.split(" ")[0]) if args else ""
        if pid != me and (comm in PLAYER_PROCESS_NAMES or binary in PLAYER_PROCESS_NAMES):
            found[pid] = comm or binary
    return found

def force_close_players(deadline=6.0):
    """Close every VLC/mpv, escalating to SIGKILL for frozen ones.

    A wedged VLC (stuck on an audio device or a dead X connection) ignores
    SIGTERM entirely, so the old single `pkill` left a black fullscreen window
    on the TV and reported success. Terminate first so VLC can save state, then
    kill whatever is still alive, and report honestly if the kernel still holds
    a process in uninterruptible sleep.
    """
    global proc
    targets = player_pids()
    if not targets:
        return {"ok": True, "closed": 0, "killed": 0, "stuck": [], "message": "No player was running."}
    for pid in list(targets):
        try: os.kill(pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError): targets.pop(pid, None)
    end = time.monotonic() + min(2.5, deadline)
    while time.monotonic() < end and any(pid in player_pids() for pid in targets):
        time.sleep(.1)
    survivors = [pid for pid in targets if pid in player_pids()]
    for pid in survivors:
        try: os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError): pass
    end = time.monotonic() + min(2.5, deadline)
    while time.monotonic() < end and any(pid in player_pids() for pid in survivors):
        time.sleep(.1)
    stuck = [pid for pid in survivors if pid in player_pids()]
    # Reap our own child so it does not linger as a zombie in the unit.
    if proc and proc.poll() is None:
        try: proc.wait(timeout=1)
        except Exception: pass
    # The RC port outlives a killed VLC for a moment; the next launch must not
    # inherit it, so wait for it to actually go away.
    end = time.monotonic() + 2
    while time.monotonic() < end and vlc_rc_available():
        time.sleep(.1)
    return {"ok": not stuck, "closed": len(targets) - len(stuck), "killed": len(survivors) - len(stuck),
            "stuck": stuck,
            "error": (f"{len(stuck)} player process did not respond even to SIGKILL — "
                      "the laptop may need a display restart.") if stuck else None,
            "message": None if stuck else
                       (f"Closed {len(targets)} player process{'' if len(targets) == 1 else 'es'}"
                        + (f" ({len(survivors)} had frozen)" if survivors else "") + ".")}

def current_media_path():
    """The file the player is on right now, as a host path."""
    if not (proc and proc.poll() is None): return None
    if len(playlist_paths) == 1: return playlist_paths[0]
    try:
        index = playlist_position()
        if index is not None and 0 <= index < len(playlist_paths): return playlist_paths[index]
    except Exception: pass
    return playlist_paths[0] if playlist_paths else None

SUBTITLE_HOSTS = ("dl.opensubtitles.org", "www.opensubtitles.org", "opensubtitles.org")

def install_subtitle(url, media_path, lang="eng", fmt="srt", reload_player=True):
    """Save a downloaded subtitle beside its media file and put it on screen.

    VLC cannot attach an external subtitle over its RC interface, so applying
    one means relaunching at the current position — which is also the only way
    to replace a burned-in choice of embedded track mid-film.
    """
    if not isinstance(url, str) or urlparse(url).scheme != "https" or urlparse(url).hostname not in SUBTITLE_HOSTS:
        raise ValueError("unsupported subtitle source")
    target = (media_path or current_media_path() or "").replace(DATA_PREFIX, HOST_PREFIX, 1)
    if not target.startswith(HOST_PREFIX) or not os.path.isfile(target):
        raise ValueError("the media file for these subtitles is not available")
    request = urllib.request.Request(url, headers={"User-Agent": "TemporaryUserAgent"})
    with urllib.request.urlopen(request, timeout=25) as response:
        payload = response.read(4 * 1024 * 1024)
    if payload[:2] == b"\x1f\x8b":
        import gzip
        payload = gzip.decompress(payload)
    if not payload.strip(): raise ValueError("that subtitle came back empty")
    # OpenSubtitles files are frequently Windows-encoded; VLC reads UTF-8
    # reliably, so normalise once here instead of leaving mojibake on the TV.
    for encoding in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            text = payload.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    suffix = fmt if fmt in ("srt", "ass", "ssa", "sub") else "srt"
    base = os.path.splitext(target)[0]
    destination = f"{base}.{lang}.{suffix}"
    serial = 2
    while os.path.exists(destination):
        destination = f"{base}.{lang}.{serial}.{suffix}"
        serial += 1
    with open(destination, "w", encoding="utf-8") as handle:
        handle.write(text)
    result = {"ok": True, "file": destination, "reloaded": False}
    if not reload_player: return result
    owned = proc and proc.poll() is None
    position, queue = None, []
    if owned and target == current_media_path():
        position = (mpv_props() if player == "mpv" else vlc_props())[0]
        queue = [{"path": path, "item": (playlist_items[index] if index < len(playlist_items) else None)}
                 for index, path in enumerate(playlist_paths)]
    elif not owned:
        # A VLC that outlived an agent restart is still ours to reload: MPRIS
        # knows both the file and the position.
        external = external_vlc()
        state = external_vlc_state(external) if external else {}
        if (state.get("item") or {}).get("path") == target:
            position = state.get("position")
            queue = [{"path": target, "item": item}]
    if position is None: return result
    result["position"] = position
    # Resume a few seconds early: relaunching mid-sentence is disorienting.
    globals()["proc"] = restart_with_subtitle(target, max(0, int(position) - 3),
                                              queue or [{"path": target, "item": item}], destination)
    result["reloaded"] = True
    return result

def select_external_subtitle(timeout=20):
    """Switch to the subtitle we just added once VLC has parsed it.

    An external file is appended after the embedded tracks, so the highest id
    is the new one.  VLC offers no way to request that at launch, hence this
    short wait-and-select after the relaunch.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        time.sleep(1)
        try:
            tracks = [int(t["id"]) for t in player_tracks("sub")["items"] if int(t["id"]) > 0]
        except Exception:
            continue
        if not tracks: continue
        vlc_command(f"strack {max(tracks)}")
        return True
    return False

def restart_with_subtitle(target, start, queue, subtitle):
    stop_for_replacement()
    # Start from the file that was on screen so a relaunch never jumps back to
    # the first episode of a queued season.
    ordered = sorted(queue, key=lambda entry: entry.get("path") != target)
    fresh = spawn(target, start, ordered, sub_file=subtitle)
    threading.Thread(target=place_on_tv, args=(fresh,), daemon=True).start()
    if player == "vlc": threading.Thread(target=select_external_subtitle, daemon=True).start()
    sync_inhibitor(True)
    return fresh

def player_state():
    playing = proc is not None and proc.poll() is None
    out = {"playing": playing, "player": player if playing else None,
           "item": item if playing else None, "position": None, "duration": None,
           "paused": False}
    if not playing:
        ext = external_vlc()
        state = external_vlc_state(ext) if ext else out
        sync_inhibitor(bool(state.get("playing") and not state.get("paused")))
        state["noSleep"] = bool(inhibitor and inhibitor.poll() is None)
        state["systemVolume"] = system_volume()
        return state
    try:
        if player == "mpv":
            out["position"], out["duration"] = mpv_props()
            out["paused"] = bool(mpv_command(["get_property", "pause"]).get("data"))
        else:
            out["position"], out["duration"] = vlc_props()
    except Exception: pass
    if player == "vlc" and buffer_guard["ratio"] is not None:
        out["buffered"] = buffer_guard["ratio"]
        out["bufferedUntil"] = buffer_guard["until"]
    if player == "vlc" and buffer_guard["warning"]:
        out["bufferWarning"] = True
    out["external"] = False
    out["controllable"] = True
    out["path"] = current_media_path()
    sync_inhibitor(not out.get("paused"))
    out["noSleep"] = bool(inhibitor and inhibitor.poll() is None)
    out["systemVolume"] = system_volume()
    return out

def persist_laptop_progress():
    """Write the player-owned position to the catalog before it can be lost."""
    if not (proc and proc.poll() is None and item): return None, None
    try:
        pos, dur = mpv_props() if player == "mpv" else vlc_props()
        if pos is None or dur is None: return pos, dur
        body = json.dumps({**item, "position": pos, "duration": dur}).encode()
        urllib.request.urlopen(urllib.request.Request(
            CATALOG + "/api/progress", data=body,
            headers={"Content-Type": "application/json"}), timeout=3).close()
        return pos, dur
    except Exception:
        return None, None

def control(action, value=None):
    global proc, item, player, playlist_items
    if action == "system-volume":
        volume = system_volume(value)
        return {"ok": volume["available"], "error": None if volume["available"] else "Laptop volume service is unavailable", "systemVolume": volume}
    if action == "audio-output": return select_audio_output(value)
    if action == "bt-connect": return bluetooth_connect(value, True)
    if action == "bt-disconnect": return bluetooth_connect(value, False)
    if action == "bt-power": return bluetooth_power(str(value).lower() in ("1", "on", "true"))
    if action == "display-select":
        # Window placement is independent of who launched the player, so this
        # works for a recovered or desktop VLC exactly as it does for ours.
        return move_player_to_display(value)
    if action == "kill-vlc":
        result = force_close_players()
        proc, item, player = None, None, None; clear_session()
        sync_inhibitor(False)
        subprocess.run(["pkill", "-x", "caffeine"], check=False,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return result
    owned = proc and proc.poll() is None
    if not owned:
        ext = external_vlc()
        if not ext: return {"ok": False, "error": "No player is open"}
        try:
            commands = {"toggle": ["play-pause"], "pause": ["pause"], "resume": ["play"],
                        "next": ["next"], "prev": ["previous"], "stop": ["stop"]}
            if action in ("back", "forward"):
                commands[action] = (["position", "-10" if action == "back" else "+10"] if shutil.which("playerctl")
                                    else ["seek", -10_000_000 if action == "back" else 10_000_000])
            if action == "seek" and value is not None:
                commands[action] = (["position", str(float(value))] if shutil.which("playerctl")
                                    else ["set-position", float(value)])
            if action in ("subtitle-select", "audio-select") and value is not None and vlc_rc_available():
                vlc_command(f"{'strack' if action == 'subtitle-select' else 'atrack'} {int(value)}")
                return {"ok": True, **player_state()}
            if action == "add" and value and vlc_rc_available():
                vlc_command("enqueue " + str(value).replace("\n", ""))
                return {"ok": True, **player_state()}
            if action not in commands: return {"ok": False, "error": "Fullscreen is available for VLC started by TV"}
            mpris(commands[action])
            return {"ok": True, **player_state()}
        except Exception: return {"ok": False, "error": "VLC was found, but its desktop controls are unavailable"}
    if action == "stop":
        stop_current()
    elif player == "mpv":
        commands = {"toggle": ["cycle", "pause"], "pause": ["set_property", "pause", True],
                    "resume": ["set_property", "pause", False], "back": ["seek", -10, "relative"],
                    "forward": ["seek", 10, "relative"], "fullscreen": ["cycle", "fullscreen"], "next": ["playlist-next", "force"],
                    "prev": ["playlist-prev", "force"]}
        if action == "seek" and value is not None: commands[action] = ["set_property", "time-pos", float(value)]
        if action == "subtitle-select" and value is not None: commands[action] = ["set_property", "sid", value]
        if action == "audio-select" and value is not None: commands[action] = ["set_property", "aid", value]
        if action not in commands: return {"ok": False, "error": "Unknown control"}
        mpv_command(commands[action])
    else:
        # VLC RC's pause command is a toggle; the UI therefore exposes one clear
        # toggle button when VLC is in use. seek accepts an absolute number of seconds.
        if action in ("toggle", "pause", "resume"):
            vlc_command("pause")
        elif action in ("back", "forward", "next", "prev", "fullscreen"):
            vlc_command({"back": "seek -10", "forward": "seek +10", "fullscreen": "fullscreen", "next": "next", "prev": "prev"}[action])
        elif action == "add" and value:
            vlc_command("enqueue " + value.replace("\n", ""))
        elif action == "seek" and value is not None:
            vlc_command(f"seek {int(float(value))}")
        elif action == "subtitle-select" and value is not None:
            vlc_command(f"strack {int(value)}")
        elif action == "audio-select" and value is not None:
            vlc_command(f"atrack {int(value)}")
        else: return {"ok": False, "error": "Unknown control"}
    # Acknowledge as soon as VLC accepted the command. The next normal poll
    # refreshes time/pause state without making the button feel laggy.
    return {"ok": True}

def post_progress(payload, ended=False):
    body = dict(payload)
    if ended: body["ended"] = True
    try:
        urllib.request.urlopen(urllib.request.Request(
            CATALOG + "/api/progress", data=json.dumps(body).encode(),
            headers={"Content-Type": "application/json"}), timeout=3).close()
        return True
    except Exception:
        return False

# The last position we reported, kept so the *outgoing* file can be closed off
# when VLC advances or exits — by then its own position is no longer readable.
last_report = {"item": None, "position": None, "duration": None}

def close_watch_session(entry, position, duration):
    """Record how a file ended: watched to the end, or stopped part-way."""
    if not entry or position is None or duration is None or duration <= 0: return
    # VLC advances a queue only at end of file, but the user can also press
    # Next. Claiming "finished" is only honest near the end of the file.
    ended = position >= duration * 0.9
    post_progress({**entry, "position": duration if ended else position, "duration": duration}, ended=ended)

def report_loop():
    global buffer_guard, last_report
    while True:
        time.sleep(2)
        if not (proc and proc.poll() is None and item):
            # VLC exits at the end of its queue (--play-and-exit): the file that
            # was on screen finished, and this is the only moment left to say so.
            if last_report["item"] is not None:
                close_watch_session(last_report["item"], last_report["position"], last_report["duration"])
                last_report = {"item": None, "position": None, "duration": None}
            # The browser is not required for the sleep guard: keep external
            # desktop VLC covered too, and release it shortly after VLC closes.
            ext = external_vlc()
            if ext:
                try:
                    ext_state = external_vlc_state(ext)
                    sync_inhibitor(bool(ext_state.get("playing") and not ext_state.get("paused")))
                    if ext_state.get("playing"): persist_external_progress(ext_state)
                except Exception:
                    sync_inhibitor(False)
            else:
                sync_inhibitor(False)
            continue
        try:
            previous = sync_playlist_item()
            if previous is not None and previous is last_report["item"]:
                # The queue moved on. Close the episode that just played with the
                # position it actually reached, so every episode of an evening
                # lands in the log rather than only the one VLC ends on.
                close_watch_session(previous, last_report["position"], last_report["duration"])
                last_report = {"item": None, "position": None, "duration": None}
            pos, dur = mpv_props() if player == "mpv" else vlc_props()
            # A qBittorrent partial file is sparse. Warn before VLC reaches an
            # un-downloaded hole, but leave the user in control of pausing.
            download_hash = item.get("downloadHash") if isinstance(item, dict) else None
            if player == "vlc" and download_hash and pos is not None and dur:
                try:
                    with urllib.request.urlopen(f"{CATALOG}/api/download-buffer?hash={download_hash}", timeout=2) as r:
                        buffer = json.load(r)
                    ratio = float(buffer.get("ratio") or 0)
                    safe_until = max(0, dur * ratio - 8)
                    buffer_guard.update({"ratio": ratio, "until": safe_until})
                    buffer_guard["warning"] = bool(buffer.get("playable") and pos >= safe_until)
                except Exception:
                    pass
            if pos and dur:
                # Laptop playback is authoritative. Persist at the same short
                # cadence as the guard, independent of browser refreshes.
                post_progress({**item, "position": pos, "duration": dur})
                last_report = {"item": item, "position": pos, "duration": dur}
        except Exception:
            pass  # player closing / socket not up yet — try again next tick

def rpc_error(req_id, code, message, data=None):
    error = {"code": code, "message": message}
    if data is not None: error["data"] = data
    return {"jsonrpc": "2.0", "id": req_id, "error": error}

def rpc_dispatch(request):
    """JSON-RPC 2.0 control surface used by TV Hub v2."""
    global proc, item
    req_id = request.get("id")
    if request.get("jsonrpc") != "2.0" or not isinstance(req_id, str) or not req_id:
        return rpc_error(req_id, -32600, "Invalid Request")
    method, params = request.get("method"), request.get("params") or {}
    if not isinstance(params, dict): return rpc_error(req_id, -32602, "params must be an object")
    try:
        if method == "player.getState": result = player_state()
        elif method == "player.getPlaylist":
            if (proc and proc.poll() is None and player == "mpv"):
                result = {"items": []}
            elif vlc_rc_available():
                entries = vlc_playlist()
                # Preserve the catalog identity alongside VLC's display name.
                # This makes the current queue saveable/restorable, not merely
                # visible, when TV launched it.
                if playlist_items and len(entries) == len(playlist_items):
                    for entry in entries:
                        idx = entry.get("index")
                        if isinstance(idx, int) and 0 <= idx < len(playlist_items):
                            entry["item"] = playlist_items[idx]
                result = {"items": entries}
            else: result = {"items": [], "external": bool(external_vlc()),
                            "message": "Playlist details require a VLC session started by TV."}
        elif method == "player.getSubtitles": result = subtitle_tracks()
        elif method == "player.getAudioTracks": result = audio_tracks()
        elif method == "player.getDisplays": result = display_options()
        elif method == "system.getAudioOutputs": result = audio_outputs()
        elif method == "system.getBluetooth": result = bluetooth_state()
        elif method == "web.open":
            result = web_open(params.get("url"), params.get("site"), params.get("search"), params.get("display"))
        elif method == "web.command": result = web_control(params.get("action"), params.get("value"))
        elif method == "web.getState": result = web_page_state()
        elif method == "web.getSites": result = {"sites": web_sites()}
        elif method == "web.results": result = drive_call("results")
        elif method == "web.keys": result = web_command(params.get("action"), params.get("value"))
        elif method == "subtitles.install":
            result = install_subtitle(params.get("url"), params.get("path"), params.get("lang") or "eng",
                                      params.get("format") or "srt", params.get("reload") is not False)
        elif method == "system.getHealth": result = {"ok": True, "player": player_state(), "version": "2"}
        elif method == "system.redshiftOff":
            r = subprocess.run(["pkill", "-x", "redshift"], check=False)
            result = {"ok": True, "killed": r.returncode == 0}
        elif method == "library.delete":
            result = delete_library_files([params.get("file")])
        elif method == "library.deleteMany":
            result = delete_library_files(params.get("files"))
        elif method == "library.prune":
            result = {"ok": True, "pruned": prune_empty_media_parents(params.get("path"))}
        elif method == "library.move":
            result = {"ok": True, "file": move_library_file(params.get("file"), params.get("destination"))}
        elif method == "player.command":
            aliases = {"subtitle.select": "subtitle-select", "audio.select": "audio-select",
                       "display.select": "display-select", "playlist.add": "add", "system.volume.set": "system-volume",
                       "audio.output.select": "audio-output", "bluetooth.connect": "bt-connect",
                       "bluetooth.disconnect": "bt-disconnect", "bluetooth.power": "bt-power"}
            command = aliases.get(params.get("command"), params.get("command"))
            if not isinstance(command, str): return rpc_error(req_id, -32602, "command is required")
            result = control(command, params.get("value"))
            if not result.get("ok"): return rpc_error(req_id, -32010, result.get("error", "Player command failed"))
        elif method == "player.play":
            raw_path = params.get("path")
            if not isinstance(raw_path, str) or not raw_path: return rpc_error(req_id, -32602, "path is required")
            path = raw_path.replace(DATA_PREFIX, HOST_PREFIX, 1)
            if not (path.startswith(HOST_PREFIX) and os.path.exists(path)): return rpc_error(req_id, -32004, "Media file is unavailable")
            start = max(0, float(params.get("start") or 0))
            stop_for_replacement()
            item = params.get("item") if isinstance(params.get("item"), dict) else {"name": os.path.basename(path)}
            proc = spawn(path, start, params.get("playlist"))
            threading.Thread(target=place_on_tv, args=(proc,), daemon=True).start()
            sync_inhibitor(True)
            result = {"ok": True, "player": player, "start": start}
        else: return rpc_error(req_id, -32601, "Method not found")
        return {"jsonrpc": "2.0", "id": req_id, "result": result}
    except (ValueError, TypeError) as e: return rpc_error(req_id, -32602, str(e))
    except Exception as e: return rpc_error(req_id, -32000, "Player agent failure", str(e))

class H(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def _json(self, code, obj):
        self.send_response(code)
        self.send_header("Content-Type", "application/json"); self.end_headers()
        self.wfile.write(json.dumps(obj).encode())
    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/thumbnail":
            try:
                path = parse_qs(parsed.query).get("path", [""])[0]
                out = thumbnail(path)
                self.send_response(200); self.send_header("Content-Type", "image/jpeg")
                self.send_header("Cache-Control", "public, max-age=31536000, immutable")
                self.send_header("Content-Length", str(os.path.getsize(out))); self.end_headers()
                with open(out, "rb") as image: shutil.copyfileobj(image, self.wfile)
            except Exception as e:
                return self._json(404, {"error": str(e)})
            return
        if self.path == "/playlist":
            if not (proc and proc.poll() is None):
                return self._json(200, {"items": [], "external": bool(external_vlc()),
                                        "message": "Playlist details are available for VLC started by TV."})
            try:
                items = vlc_playlist() if player == "vlc" else []
                return self._json(200, {"items": items})
            except Exception as e: return self._json(200, {"items": [], "error": str(e)})
        if self.path == "/subtitles":
            try: return self._json(200, subtitle_tracks())
            except Exception as e: return self._json(200, {"items": [], "error": str(e)})
        if self.path == "/audio":
            try: return self._json(200, audio_tracks())
            except Exception as e: return self._json(200, {"items": [], "error": str(e)})
        if self.path == "/displays":
            try: return self._json(200, display_options())
            except Exception as e: return self._json(200, {"items": [], "error": str(e)})
        if self.path == "/audio-outputs":
            try: return self._json(200, audio_outputs())
            except Exception as e: return self._json(200, {"items": [], "error": str(e)})
        if self.path == "/web":
            try: return self._json(200, web_state())
            except Exception as e: return self._json(200, {"available": False, "error": str(e)})
        if self.path == "/bluetooth":
            try: return self._json(200, bluetooth_state())
            except Exception as e: return self._json(200, {"items": [], "error": str(e)})
        self._json(200, player_state())
    def do_POST(self):
        global proc, item
        raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        try: b = json.loads(raw) if raw else {}
        except json.JSONDecodeError: return self._json(400, {"error": "invalid JSON"})
        if self.path == "/rpc": return self._json(200, rpc_dispatch(b))
        if self.path == "/redshift-off":
            r = subprocess.run(["pkill", "-x", "redshift"])
            return self._json(200, {"ok": True, "killed": r.returncode == 0})
        if self.path == "/stop":
            if proc and proc.poll() is None: proc.terminate()
            return self._json(200, {"ok": True})
        if self.path.startswith("/control"):
            q = parse_qs(urlparse(self.path).query)
            result = control(q.get("action", [""])[0], q.get("value", [None])[0])
            return self._json(200 if result.get("ok") else 400, result)
        path = b["path"].replace(DATA_PREFIX, HOST_PREFIX, 1)
        if not os.path.exists(path):
            return self._json(404, {"error": f"not on host: {path}"})
        stop_for_replacement()
        item = b.get("item")
        proc = spawn(path, int(b.get("start", 0)), b.get("playlist"))
        threading.Thread(target=place_on_tv, args=(proc,), daemon=True).start()
        sync_inhibitor(True)
        self._json(200, {"ok": True, "player": player})

clear_stale_playback_helpers()
restore_session()
restore_web_window()
threading.Thread(target=report_loop, daemon=True).start()
print(f"play-agent on :{PORT} (player: {'mpv' if shutil.which('mpv') else 'vlc'})", flush=True)
ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
