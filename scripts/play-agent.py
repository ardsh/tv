#!/usr/bin/env python3
"""play-agent — runs ON THE HOST as a systemd user service (see play-agent.service).

The catalog container POSTs {path, start, item} here; we launch a fullscreen player on
the laptop (HDMI → TV) at that position. While it plays we poll the player for the
current position and report it back to catalog's watch history, so "continue watching"
works the same whether you streamed in the browser or watched on the TV.

Players: mpv if installed (clean JSON IPC), else VLC (RC interface over TCP).
"""
import hashlib, json, os, re, shutil, socket, sqlite3, subprocess, threading, time, urllib.request
import select
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import parse_qs, urlparse

PORT = 7677
VLC_RC = ("127.0.0.1", 7678)
MPV_SOCK = "/tmp/catalog-mpv.sock"
CATALOG = os.environ.get("CATALOG_URL", "http://localhost:7676")
DATA_PREFIX, HOST_PREFIX = "/data/", "/home/ard/"

proc, item, player = None, None, None
THUMB_ROOT = os.environ.get("THUMB_CACHE", "/home/ard/web/tv/catalog/thumbs")
JELLYFIN_DB = "/home/ard/jellyfin/config/data/jellyfin.db"
JELLYFIN_CONFIG = "/home/ard/jellyfin/config"
thumb_slots = threading.BoundedSemaphore(2)
# Keep the desktop awake only while something is actually playing.  This is a
# separate process rather than a VLC flag so it also covers a VLC opened from
# the desktop and disappears automatically when playback ends.
inhibitor = None

def system_volume(value=None):
    """Read/set PipeWire's default sink (the active JBL/TV output)."""
    target = "@DEFAULT_AUDIO_SINK@"
    try:
        if value is not None:
            level = max(0, min(100, round(float(value))))
            subprocess.run(["wpctl", "set-volume", target, f"{level}%"], check=True,
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2)
        raw = subprocess.check_output(["wpctl", "get-volume", target], text=True, timeout=2)
        match = re.search(r"([0-9]+(?:\.[0-9]+)?)", raw)
        return {"available": True, "percent": round(float(match.group(1)) * 100) if match else None,
                "muted": "MUTED" in raw}
    except Exception:
        return {"available": False, "percent": None, "muted": False}

def sync_inhibitor(active):
    global inhibitor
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
           "duration": None, "paused": False, "external": True, "pid": pid}
    try:
        status = mpris(["status"])
        out["paused"] = status.lower() != "playing"
        meta = mpris(["metadata", "--format", "{{xesam:title}}"])
        if shutil.which("playerctl"):
            title, url, length_us = meta, mpris(["metadata", "--format", "{{xesam:url}}"]), mpris(["metadata", "--format", "{{mpris:length}}"])
        else:
            title_m = re.search(r'xesam:title"\s+s\s+"([^"]+)"', meta)
            url_m = re.search(r'xesam:url"\s+s\s+"([^"]+)"', meta)
            len_m = re.search(r'mpris:length"\s+x\s+(\d+)', meta)
            title, url, length_us = (title_m.group(1) if title_m else ""), (url_m.group(1) if url_m else ""), (len_m.group(1) if len_m else "")
        local_path = urllib.request.url2pathname(url.removeprefix("file://")) if url.startswith("file://") else ""
        out["item"] = {"name": title or os.path.basename(local_path) or "VLC", "path": local_path or None}
        # MPRIS positions are microseconds, unlike playerctl's seconds.
        pos = float(mpris(["position"]))
        out["position"] = pos if shutil.which("playerctl") else pos / 1_000_000
        out["duration"] = int(length_us) / 1_000_000 if length_us.isdigit() else None
    except Exception:
        # Detection is still valuable if playerctl/MPRIS is unavailable.
        out["item"] = {"name": "VLC is open"}
        out["controllable"] = False
    return out

def tv_geometry():
    """Return the top-left pixel of a connected HDMI display, if one exists.
    KWin chooses a fullscreen output from the window's initial position.  This
    keeps normal laptop playback untouched while making a connected TV the
    natural destination, regardless of its brand/model.
    """
    try:
        out = subprocess.check_output(["xrandr", "--query"], text=True, stderr=subprocess.DEVNULL)
        for line in out.splitlines():
            m = re.match(r"^(HDMI[^ ]*) connected .*?(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", line)
            if m: return (m.group(1), *map(int, m.groups()[1:])) # output, width, height, x, y
    except Exception: pass
    return None

def place_on_tv(p):
    target = tv_geometry()
    if not target: return
    _output, w, h, x, y = target
    # VLC needs a moment to create its XWayland window. Move before applying
    # fullscreen; KWin then fullscreenes it on the HDMI output.
    # On this system VLC can take several seconds to create its XWayland window.
    # Keep trying long enough that first launch is as reliable as later launches.
    for _ in range(80):
        time.sleep(.15)
        try:
            windows = subprocess.check_output(["wmctrl", "-lp"], text=True, stderr=subprocess.DEVNULL)
            for line in windows.splitlines():
                cols = line.split(None, 3)
                # VLC normally retains our PID, but some builds re-parent it;
                # accept its window class/title as a safe fallback.
                if len(cols) >= 4 and (cols[2] == str(p.pid) or "VLC media player" in cols[3]):
                    wid = cols[0]
                    # XFCE/KWin will ignore moves for a maximized window.  Make
                    # it normal, move it onto HDMI, then request fullscreen.
                    subprocess.run(["wmctrl", "-i", "-r", wid, "-b", "remove,maximized_vert,maximized_horz,fullscreen"], check=False)
                    time.sleep(.12)
                    subprocess.run(["wmctrl", "-i", "-r", wid, "-e", f"0,{x},{y},{w},{h}"], check=False)
                    time.sleep(.12)
                    subprocess.run(["wmctrl", "-i", "-r", wid, "-b", "add,fullscreen"], check=False)
                    return
        except Exception: pass

def spawn(path, start):
    global player
    if shutil.which("mpv"):
        player = "mpv"
        try: os.unlink(MPV_SOCK)
        except FileNotFoundError: pass
        return subprocess.Popen(["mpv", "--fs", "--slang=eng,en", f"--start={start}",
                                 f"--input-ipc-server={MPV_SOCK}", path])
    player = "vlc"
    # --codec avcodec: VLC's native eac3 decoder fails ("too low audio sample frequency (0)")
    # on DDP/Atmos tracks and exits; libavcodec handles them fine.
    target = tv_geometry()
    # Do *not* ask VLC to fullscreen yet.  XFCE/KWin fullscreen a new VLC window
    # on the primary/laptop output before honoring coordinates.  place_on_tv()
    # moves the normal window first, then fullscreenes it on HDMI.
    position = ([f"--video-x={target[3]}", f"--video-y={target[4]}"] if target else [])
    p = subprocess.Popen(["vlc", *position, *( [] if target else ["--fullscreen"] ), "--sub-language=en", "--codec", "avcodec", f"--start-time={start}",
                             "--extraintf", "rc", "--rc-host", f"{VLC_RC[0]}:{VLC_RC[1]}",
                             "--play-and-exit", path])
    if target: threading.Thread(target=place_on_tv, args=(p,), daemon=True).start()
    return p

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
        s.sendall((cmd + "\n").encode()); time.sleep(0.3)
        nums = re.findall(r"\d+", s.recv(8192).decode(errors="ignore"))
        return int(nums[-1]) if nums else None
    try: time.sleep(0.3); s.recv(8192)  # drain banner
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

def subtitle_tracks():
    """Return the real selectable subtitle tracks, including the active one.

    VLC's RC interface reports these as `strack`; mpv exposes the same data
    through JSON IPC.  MPRIS deliberately has no subtitle-track API, so an
    externally opened VLC can be controlled for transport but cannot truthfully
    provide or select its subtitle list.
    """
    if not (proc and proc.poll() is None):
        return {"items": [], "external": bool(external_vlc()),
                "message": "Subtitle tracks are available when VLC is started from TV. VLC opened outside TV does not expose them to MPRIS."}
    if player == "mpv":
        tracks = mpv_command(["get_property", "track-list"]).get("data") or []
        selected = mpv_command(["get_property", "sid"]).get("data")
        items = [{"id": "no", "name": "Off", "current": selected in (False, "no", None)}]
        for t in tracks:
            if t.get("type") == "sub":
                tid = t.get("id")
                label = t.get("title") or t.get("lang") or f"Subtitle {tid}"
                items.append({"id": str(tid), "name": label, "current": tid == selected})
        return {"items": items}
    raw = vlc_text("strack")
    items = []
    for line in raw.splitlines():
        # Typical VLC RC: "| * 1 - English" / "|  -1 - Disable"
        m = re.search(r"\|\s*(\*)?\s*(-?\d+)\s*-\s*(.+)$", line)
        if m:
            tid, name = m.group(2), m.group(3).strip()
            items.append({"id": tid, "name": "Off" if tid == "-1" else name,
                          "current": bool(m.group(1))})
    return {"items": items, "message": "No subtitle tracks are loaded." if not items else None}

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
    out["external"] = False
    out["controllable"] = True
    sync_inhibitor(not out.get("paused"))
    out["noSleep"] = bool(inhibitor and inhibitor.poll() is None)
    out["systemVolume"] = system_volume()
    return out

def control(action, value=None):
    if action == "system-volume":
        volume = system_volume(value)
        return {"ok": volume["available"], "error": None if volume["available"] else "Laptop volume service is unavailable", "systemVolume": volume}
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
            if action not in commands: return {"ok": False, "error": "Fullscreen is available for VLC started by TV"}
            mpris(commands[action])
            return {"ok": True, **player_state()}
        except Exception: return {"ok": False, "error": "VLC was found, but its desktop controls are unavailable"}
    if action == "stop":
        proc.terminate()
    elif player == "mpv":
        commands = {"toggle": ["cycle", "pause"], "pause": ["set_property", "pause", True],
                    "resume": ["set_property", "pause", False], "back": ["seek", -10, "relative"],
                    "forward": ["seek", 10, "relative"], "fullscreen": ["cycle", "fullscreen"], "next": ["playlist-next", "force"],
                    "prev": ["playlist-prev", "force"]}
        if action == "seek" and value is not None: commands[action] = ["set_property", "time-pos", float(value)]
        if action == "subtitle-select" and value is not None: commands[action] = ["set_property", "sid", value]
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
        else: return {"ok": False, "error": "Unknown control"}
    # Acknowledge as soon as VLC accepted the command. The next normal poll
    # refreshes time/pause state without making the button feel laggy.
    return {"ok": True}

def report_loop():
    while True:
        time.sleep(10)
        if not (proc and proc.poll() is None and item):
            # The browser is not required for the sleep guard: keep external
            # desktop VLC covered too, and release it shortly after VLC closes.
            ext = external_vlc()
            if ext:
                try:
                    ext_state = external_vlc_state(ext)
                    sync_inhibitor(bool(ext_state.get("playing") and not ext_state.get("paused")))
                except Exception:
                    sync_inhibitor(False)
            else:
                sync_inhibitor(False)
            continue
        try:
            pos, dur = mpv_props() if player == "mpv" else vlc_props()
            if pos and dur:
                body = json.dumps({**item, "position": pos, "duration": dur}).encode()
                urllib.request.urlopen(urllib.request.Request(
                    CATALOG + "/api/progress", data=body,
                    headers={"Content-Type": "application/json"}), timeout=5)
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
        elif method == "system.getHealth": result = {"ok": True, "player": player_state(), "version": "2"}
        elif method == "player.command":
            aliases = {"subtitle.select": "subtitle-select", "playlist.add": "add", "system.volume.set": "system-volume"}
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
            if proc and proc.poll() is None: proc.terminate(); time.sleep(0.3)
            item = params.get("item") if isinstance(params.get("item"), dict) else {"name": os.path.basename(path)}
            proc = spawn(path, start)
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
        if proc and proc.poll() is None:
            proc.terminate(); time.sleep(0.5)  # one screen, one player
        item = b.get("item")
        proc = spawn(path, int(b.get("start", 0)))
        sync_inhibitor(True)
        self._json(200, {"ok": True, "player": player})

threading.Thread(target=report_loop, daemon=True).start()
print(f"play-agent on :{PORT} (player: {'mpv' if shutil.which('mpv') else 'vlc'})", flush=True)
ThreadingHTTPServer(("0.0.0.0", PORT), H).serve_forever()
