#!/usr/bin/env python3
"""End to end on a computer: the real tvd (API, fetcher, TV menu) and the `tv` CLI, against
torrents seeded on loopback, a stand-in mpv and a stand-in TV. Needs libtorrent, ffmpeg, mpv and zbar; ~1 min, nothing
leaves the machine.

  python3 pi/test_tvd.py [black|downloads|lan|later|priority|screen|setup|sleep|space|subs|type|web]     all at once by default"""
import gzip, http.client, importlib, json, os, re, shutil, socket, subprocess, sys, tempfile, threading, time, types, urllib.error, urllib.request, warnings
from ipaddress import ip_network
from urllib.parse import quote, unquote
from xml.etree import ElementTree
import libtorrent as lt

warnings.simplefilter("ignore", DeprecationWarning)
HERE = os.path.dirname(os.path.abspath(__file__))
FILM = "file:Movies/Loop (2020).mkv"


def global_limits(ses):
    """Loopback peers count against the speed limits, as internet peers do."""
    f = lt.ip_filter()
    f.add_rule("0.0.0.0", "255.255.255.255", 1 << lt.session.global_peer_class_id)
    ses.set_peer_class_filter(f)


class Box:
    def __init__(self, mb=160, seed_rate=4 << 20):
        self.root = tempfile.mkdtemp(prefix="tvtest-")
        self.mpv = {"track-list": [], "paused-for-cache": False, "idle-active": True}   # what the stand-in mpv answers
        self.sent, self.conn, self.refuse = [], None, "\0"             # what it was told; files it can't read
        os.environ.update(TV_ROOT=self.root, TV_MPV_SOCK=f"{self.root}/mpv.sock")
        sys.path.insert(0, HERE)
        names = ("base", "fetcher", "hotspot", "library", "main", "menu", "network", "player", "qr", "screen", "server", "sound", "subs")
        self.base, self.fetcher, self.hotspots, self.library, self.main, self.menus, self.network, self.players, self.qr, self.screen, self.server, self.sound, self.subs = (
            importlib.import_module(f"tvd.{n}") for n in names)
        self.box = self.base.box
        self.fetcher.TRACKERS = []
        self._fake_mpv()
        self.seeder = lt.session({"listen_interfaces": "127.0.0.1:0", "enable_dht": False, "enable_lsd": False,
                                  "enable_upnp": False, "enable_natpmp": False, "upload_rate_limit": seed_rate,
                                  "unchoke_slots_limit": -1, "enable_incoming_utp": False})
        global_limits(self.seeder)
        self.hash = self.seed("Loop.2020", mb)
        os.makedirs(self.base.STATE), os.makedirs(self.base.LIB)
        self.cfg = {**self.base.DEFAULT_CONFIG, "port_forwarding": False, "cec": "none"}
        self.main.assemble(self.cfg, tv=False)
        self.player = self.box.player
        self.menu = self.box.menu = self.menus.TvMenu(self.player, self.box.cec)
        self.menu.last_key = time.time()       # a key was just pressed: it closes itself when idle
        self.start_fetcher()
        self.player.mpv.connected.wait(5)
        sock = socket.create_server(("127.0.0.1", 0))
        self.addr = sock.getsockname()
        self.url = f"http://127.0.0.1:{self.addr[1]}"
        self.conns = []
        self.httpd = self.server.serve(sock, self.let_in)

    def let_in(self, conn, client):
        self.conns.append(conn)
        return True

    def switch_off(self):
        """The Pi without power: no answers, and every line cut."""
        self.httpd.shutdown(), self.httpd.socket.close()
        for conn in self.conns:
            try:
                conn.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _fake_mpv(self):
        srv = socket.socket(socket.AF_UNIX)
        srv.bind(self.box.mpv_sock)
        srv.listen()

        def serve():
            while True:                                                # again after a restart
                conn = self.conn = srv.accept()[0]
                for line in conn.makefile():
                    m = json.loads(line)
                    self.sent.append(m["command"])
                    data = self.mpv.get(m["command"][1]) if m["command"][0] == "get_property" else None
                    error = "error running command" if self.refuse in str(m["command"]) else "success"
                    conn.sendall((json.dumps({"request_id": m["request_id"], "error": error, "data": data}) + "\n").encode())
        threading.Thread(target=serve, daemon=True).start()

    def seed(self, name, mb):
        d = f"{self.root}/seed"
        os.makedirs(d, exist_ok=True)
        with open(f"{d}/{name}.mkv", "wb") as f:
            f.truncate(mb << 20)
        fs = lt.file_storage()
        fs.add_file(f"{name}.mkv", mb << 20)
        ct = lt.create_torrent(fs, 1 << 20)
        lt.set_piece_hashes(ct, d)
        ti = lt.torrent_info(lt.bdecode(lt.bencode(ct.generate())))
        self.seeder.add_torrent({"ti": ti, "save_path": d, "flags": lt.torrent_flags.seed_mode})
        return str(ti.info_hashes().v1)

    def start_fetcher(self):
        """tvd's start (again): what's in the state folder is all it knows."""
        self.main.start_downloads(self.cfg)
        self.box.fetcher.ses.apply_settings({"enable_dht": False, "enable_lsd": False, "listen_interfaces": "127.0.0.1:0",
                                             "enable_outgoing_utp": False, "min_reconnect_time": 1})   # one peer is all there is
        global_limits(self.box.fetcher.ses)

    def meet(self, h=None):
        self.box.fetcher.handles[h or self.hash].connect_peer(("127.0.0.1", self.seeder.listen_port()))

    def call(self, method, path, body=None):
        req = urllib.request.Request(self.url + path, method=method, data=json.dumps(body or {}).encode() if method == "POST" else None)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as e:
            return e.code, json.load(e)

    def grab(self, h=None, name="Loop"):
        self.call("POST", "/fetch", {"source": {"kind": "torrent", "hash": h or self.hash, "release": f"{name} 2020", "file_index": 0},
                                     "identity": {"id": "tt0104431", "type": "movie", "name": name, "year": 2020}, "keep": True})
        self.meet(h)
        until(lambda: self.row(h)["progress"] > 0)

    def row(self, h=None):
        return next((r for r in self.call("GET", "/fetches")[1] if r["hash"] == (h or self.hash)), None)

    def got(self, h=None):
        return self.box.fetcher.handles[h or self.hash].status().total_payload_download

    def speed(self, secs, h=None):
        a = self.got(h)
        time.sleep(secs)
        return (self.got(h) - a) / secs


def until(what, secs=20):
    end = time.time() + secs
    while not what():
        assert time.time() < end, "waited too long"
        time.sleep(0.1)


def check_screen(b):
    """A TV on HDMI-A-1 as the kernel shows it, and mpv taking its size only as it starts."""
    hdmi, scr = f"{b.root}/drm/card1-HDMI-A-1", b.screen
    scr.DRM = f"{b.root}/drm"
    b.box.screen = scr.tv_screen
    os.makedirs(hdmi)
    tv, restarts = {}, []

    def show():                                    # what the kernel knows since it last looked
        for name, text in {"status": tv["status"], "edid": tv["edid"], "modes": "\n".join(tv["modes"])}.items():
            with open(f"{hdmi}/{name}", "w") as f:
                f.write(text)

    def mpv_starts():
        if tv.get("stuck"):
            return
        with open(f"{hdmi}/modes") as f:
            b.mpv["display-width"], b.mpv["display-height"] = map(int, f.readline().split("x"))

    def sudo(*cmd):
        if cmd[0] == "sh":
            assert cmd[2] == f"echo detect > {hdmi}/status", cmd
            show()
        else:
            assert cmd == ("systemctl", "restart", "mpv"), cmd
            restarts.append(time.time())
            mpv_starts()
            b.conn.shutdown(socket.SHUT_RDWR)
        return subprocess.CompletedProcess(cmd, 0)
    scr.sudo = sudo
    b.mpv.update({"aid": False, "track-list": [{"id": 1, "type": "audio"}]})     # a film begun without an output
    outs, sound = [], []                           # no TV as the sound system started: no HDMI output

    def run(*cmd, timeout=15):
        if "wireplumber" in cmd:
            sound.append(cmd)
            outs.append({"kind": "tv"})
        return ""
    scr.run, scr.audio_outputs = run, lambda: outs
    hint = lambda: any(c[0] == "show-text" and c[2] == 60000 for c in b.sent)
    size = lambda: (b.mpv["display-width"], b.mpv["display-height"])
    film = f"{b.base.LIB}/Movies/On (2021).mkv"
    os.makedirs(os.path.dirname(film), exist_ok=True)
    open(film, "wb").close()

    tv.update(status="connected", edid="", modes=["1024x768", "800x600"])       # started before the TV sent its EDID
    show(), mpv_starts()
    b.player.play("file:Movies/On (2021).mkv", wake=False)
    b.player.session.update(position=600.0, duration=7200.0)
    threading.Thread(target=scr.watch_screen, args=(b.player, 0.2), daemon=True).start()
    time.sleep(1.5)
    assert not restarts, "no EDID yet: nothing better to change to"
    assert not sound, "no TV yet: the sound system would find none again"
    b.sent.clear()
    tv.update(edid="A", modes=["1920x1080", "1280x720"])
    until(lambda: size() == (1920, 1080))
    until(lambda: any(c[0] == "loadfile" and "start=595.0" in str(c) for c in b.sent))
    assert ["set", "aid", "1"] in b.sent, "the film stays silent"
    tv.update(status="disconnected"), show(), time.sleep(1)                     # off, and on again: the same TV
    tv.update(status="connected"), show(), time.sleep(1.5)
    assert len(restarts) == 1, restarts
    held, film = ["set_property", "pause", True], "file:Movies/On (2021).mkv"
    assert held not in b.sent, "a blink of the TV mustn't pause the film"

    def paused(on):
        b.conn.sendall((json.dumps({"event": "file-loaded"}) + "\n" + json.dumps({"event": "property-change", "name": "pause", "data": on}) + "\n").encode())
        until(lambda: b.player.session["state"] == ("paused" if on else "playing"))
    tv.update(status="disconnected"), show()                                    # off for good: nobody sees the film
    until(lambda: held in b.sent, 5)
    paused(True)
    b.sent.clear()
    for path, body in (("/play", {"key": film}), ("/ctl", {"cmd": "pause", "value": "toggle"}), ("/ctl", {"cmd": "pause", "value": False}),
                       ("/play", {"key": "file:Movies/Other.mkv"}), ("/play", {"url": "https://example.com/a"}), ("/play", {}),
                       ("/fetch", {"source": {"kind": "torrent", "hash": b.hash}, "play": True})):
        code, r = b.call("POST", path, body)
        assert code == 200 and r["ok"] is False and "TV is off" in r["error"], (path, body, r)
    assert not b.call("GET", "/fetches")[1] and not [c for c in b.sent if c[0] in ("loadfile", "cycle") or c[:2] == ["set_property", "pause"]], b.sent
    tv.update(status="connected"), show()
    assert b.call("POST", "/play", {"key": film, "wake": False})[1]["ok"] and ["set_property", "pause", False] in b.sent
    paused(False)
    tv.update(edid="B", modes=["3840x2160", "1920x1080"])                       # another TV: the kernel has its EDID,
    with open(f"{hdmi}/edid", "w") as f:                                        # its modes only once asked to look
        f.write("B")
    until(lambda: size() == (3840, 2160))
    time.sleep(1)
    assert len(restarts) == 2, restarts
    tv["stuck"], b.mpv["display-width"] = True, 1280                            # an mpv that never takes the size
    time.sleep(4)
    assert len(restarts) == 3, f"{len(restarts)} restarts: it must give up after one more"
    assert len(sound) == 1, f"the sound system restarted {len(sound)} times: only when there's no output for the TV"
    assert not hint(), "no hint over a film"
    b.player.session["state"], tv["stuck"] = "stopped", False
    tv.update(edid="C", modes=["1024x768", "1920x1080"])
    show()
    until(hint)
    on = {"state": "playing", "key": "file:Movies/On (2021).mkv", "position": 600.0, "volume": 80}
    for boot, now in ((b.player.boot, "playing"), ("another start", "stopped"), (None, "stopped")):
        b.base.write_json("session.json", {**on, "boot": boot})
        s = b.players.Player.__new__(b.players.Player)
        b.players.Player.__init__(s, b.box.cec)
        assert s.session["state"] == now and (s.session.get("key") or s.session.get("last")) == on["key"] and s.volume == 80, (boot, s.session)
    print("screen: follows the TV, the film comes back at its place, no restart loop; its sound is found, the hint shown; off: the film pauses and nothing plays; no film by itself after a start")


def check_downloads(b):
    b.grab()
    v = b.speed(5)
    print(f"download with the 10 kB/s upload cap: {v / 1e6:.1f} MB/s (the seeder gives 4)")
    assert v > 2e6, "the upload cap holds the download back"
    pause = lambda on: b.call("POST", f"/fetch/{b.hash}/pause", {"paused": on})
    still = lambda: (time.sleep(1), b.speed(2))[1] == 0

    assert pause(True)[1]["paused"] and b.row()["paused"] and b.row()["rate"] == 0 and still()
    assert b.box.auto_off.waiting_for() is None, "a paused download must not hold up 'shut down when finished'"
    before = b.row()["progress"]
    b.box.fetcher.shutdown()
    b.start_fetcher()
    b.meet()
    assert b.row()["paused"] and still(), "paused must survive a restart"
    until(lambda: b.row()["progress"] >= before)
    print("pause: holds, survives a restart")

    b.menu.downloads_page()
    assert b.menu.stack[-1].items[0]["right"].startswith("paused · ")
    b.menu.key("stop")
    assert not b.row()["paused"] and not b.menu.stack[-1].items[0]["right"].startswith("paused") and len(b.menu.stack) == 1
    b.meet()
    until(lambda: b.speed(1) > 0)
    print("TV menu: ■ lets it go on")

    cli = subprocess.run([sys.executable, f"{HERE}/tv", "fetches", "pause", b.hash], env={**os.environ, "TV_API": b.url}, capture_output=True, text=True)
    assert cli.returncode == 0 and b.row()["paused"], cli.stdout + cli.stderr
    b.call("POST", "/play", {"key": FILM, "wake": False})
    assert not b.row()["paused"], "playing it lets it go on"
    pause(True)
    end = f"/stream/{quote(FILM)}?wait=1"
    reader = threading.Thread(target=lambda: urllib.request.urlopen(b.url + end, timeout=60).read(), daemon=True)
    reader.start()
    assert still() and b.row()["paused"], "mpv reading ahead isn't a reason to go on"
    b.mpv["paused-for-cache"] = True
    until(lambda: not (b.row() or {}).get("paused"))
    print("CLI pauses; playing it, or the film running dry, lets it go on")

    b.meet()
    until(lambda: os.path.exists(f"{b.base.LIB}/{FILM[5:]}"), 60)
    until(lambda: b.box.fetcher.records[b.hash]["state"] == "done")
    reader.join(10)
    assert not reader.is_alive() and pause(True)[0] == 400
    print("finished: in the library, nothing left to pause")


def check_sleep(b):
    """The sleep timer, and a TV that nobody watches. A minute is a second here; the keys come as the remote sends them."""
    sysm, cec = importlib.import_module("tvd.system"), b.box.cec
    told, cec.dev, cec.active = [], "cec", True
    cec._send = lambda to, op, payload=b"": told.append((to, op))
    off = lambda: (0, 0x36) in told
    sysm.Sleep.LAST, sysm.PCM = 3, f"{b.root}/pcm*"
    z = b.box.sleep = sysm.Sleep({"idle_standby_minutes": 0})
    eps = [f"file:Shows/Ex/Season 1/Ex S01E0{n}.mkv" for n in (1, 2)]
    os.makedirs(f"{b.base.LIB}/Shows/Ex/Season 1")
    for key in eps:
        open(f"{b.base.LIB}/{key[5:]}", "wb").close()
    tell = lambda **ev: b.conn.sendall((json.dumps(ev) + "\n").encode())
    gains = lambda: [c[2] for c in b.sent if c[:2] == ["set_property", "volume-gain"]]
    press = lambda name: cec._key({"ok": 352, "5": 517, "down": 108}[name], False)

    def on(key=eps[0]):
        b.player.play(key, wake=False)
        tell(event="file-loaded")
        b.player.session.update(position=1000.0, duration=1500.0)
        told.clear(), b.sent.clear()

    on()
    assert b.call("POST", "/sleep", {"minutes": 0.1})[1]["armed"]                 # 6 s
    time.sleep(2)
    assert not gains(), "the sound fades in the last minute, not before"
    until(lambda: b.call("GET", "/status")[1]["sleep"]["last"] and gains(), 3)
    press("ok")                                                                 # not yet: 30 more, the film plays on
    s = b.call("GET", "/status")[1]
    assert s["sleep"] == {"armed": True, "end": False, "minutes": 30, "last": False} and gains()[-1] == 0, (s["sleep"], gains())
    assert not any(c[0] == "cycle" for c in b.sent) and s["session"]["state"] == "playing", "the key did its usual job too"
    time.sleep(0.7), press("ok")                                                # closer together it's one held key
    until(lambda: any(c[:2] == ["cycle", "pause"] for c in b.sent), 2)
    b.call("POST", "/sleep", {"minutes": 0.05})
    until(off, 6)
    assert min(gains()) < -15 and b.player.session["state"] == "stopped" and b.player.marks[eps[0]]["position"] >= 1000
    until(lambda: gains()[-1] == 0, 2)                                          # the next film isn't silent
    print("sleep: the sound fades, the film stops at its place, the TV goes off; a key in the last minute gives 30 more")

    on()
    b.menu.open(), b.menu.stack[-1].items[[i["label"] for i in b.menu.stack[-1].items].index("Sleep timer")]["action"]()
    next(i for i in b.menu.stack[-1].items if i["label"] == "At the end of this episode")["action"]()
    assert b.call("GET", "/status")[1]["sleep"]["end"] and "goes off at the end" in b.player.info_text()
    b.player.session["position"] = 1499.0
    tell(event="end-file", reason="eof")
    until(off, 3)
    time.sleep(1)
    assert b.player.marks[eps[0]]["finished"] and b.player.session["state"] == "stopped" and not any(c[0] == "loadfile" for c in b.sent), "the next episode began"
    on(), b.call("POST", "/sleep", {"end": True}), b.player.ctl("stop")
    until(lambda: not b.call("GET", "/status")[1]["sleep"]["armed"], 3)
    assert not off() and b.call("POST", "/sleep", {"end": True})[1]["ok"] is False, "nothing is on"
    on(), b.call("POST", "/sleep", {"minutes": 0.02}), setattr(cec, "active", False)      # the TV shows another input
    until(lambda: b.player.session["state"] == "stopped", 5)
    assert not off(), "someone watches something else there"
    print("sleep: at the end of an episode nothing follows; a TV that shows something else stays on")

    film = f"{b.root}/loud.wav"                                                 # a whisper, then an explosion, through the real mpv
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=f=300:d=6:r=48000", "-af", "volume='if(lt(t,3),0.1,4)':eval=frame", film], check=True)
    af = lambda: [c[2] for c in b.sent if c[:2] == ["set_property", "af"]]

    def loud():
        subprocess.run(["mpv", "--no-config", "--ao=pcm", f"--ao-pcm-file={b.root}/out.wav", "--terminal=no", f"--af={af()[-1]}", film], check=True, timeout=30)
        return [float(re.search(r"mean_volume: (\S+) dB", subprocess.run(["ffmpeg", "-ss", str(at), "-t", "1", "-i", f"{b.root}/out.wav", "-af", "volumedetect", "-f", "null", "-"],
                                                                         capture_output=True, text=True).stderr)[1]) for at in (1, 4)]
    b.call("POST", "/ctl", {"cmd": "night", "value": False})
    quiet, bang = loud()
    b.call("POST", "/ctl", {"cmd": "night"})
    quiet2, bang2 = loud()
    assert b.call("GET", "/status")[1]["night"] and quiet2 > quiet + 4 and bang2 < bang + 1, (quiet, quiet2, bang, bang2)
    b.sent.clear(), b.conn.shutdown(socket.SHUT_RDWR)                           # mpv starts again
    until(lambda: af() and "acompressor" in af()[-1])
    assert json.load(open(f"{b.base.STATE}/session.json"))["night"]
    print(f"sleep: night sound lifts a whisper by {quiet2 - quiet:.0f} dB and an explosion by {bang2 - bang:.0f}")

    cec.active, z.idle = True, 5                                                # black, and nobody there
    z.quiet = time.time()
    until(lambda: z.view()["last"], 4)
    press("down")
    assert not z.until and not b.menu.is_open, "the key only says: stay on"
    with open(f"{b.root}/pcm0", "w") as f:
        f.write("state: RUNNING\n")
    time.sleep(6)
    assert not off() and not z.until, "Spotify plays under the black screen"
    with open(f"{b.root}/pcm0", "w") as f:
        f.write("closed\n")
    until(off, 9)
    told.clear(), setattr(b.box, "screen", lambda: None), time.sleep(7)
    assert not off() and not z.until, "the TV is off already"
    b.box.screen = None
    on(), time.sleep(7)
    assert not off(), "a film is on"
    b.player.session.update(state="paused", paused=True)
    until(off, 9)
    assert b.player.session["state"] == "paused"
    print("sleep: a black or paused screen goes off when nobody is there, not under music")


def check_later(b):
    """The watchlist, and new episodes: a catalog and sources stand in for the internet."""
    day = lambda n: time.strftime("%Y-%m-%dT00:00:00.000Z", time.gmtime(time.time() + n * 86400))
    show = lambda tid, name, *out: {"id": tid, "type": "series", "name": name, "videos": [{"season": s, "episode": e, "released": day(at)} for s, e, at in out]}
    cat = {"tt1": show("tt1", "Goes On", (1, 1, -60), (1, 2, -53), (1, 3, -46), (1, 4, -4), (1, 5, -1), (1, 6, 6)),
           "tt2": show("tt2", "Long Ago", (1, 1, -900), (1, 2, -890)), "tt3": show("tt3", "Never Watched", (1, 1, -9), (1, 2, -2)),
           "tt4": show("tt4", "Saved", (1, 1, -400), (2, 1, -3)), "tt5": {"id": "tt5", "type": "movie", "name": "A: Film"}}
    asked, shared = [], {(1, 4), (2, 1)}                                        # S1E5 is out, but nobody shares it yet
    b.box.catalog.meta = lambda tid, kind=None: cat[tid]
    b.box.catalog.sources = lambda tid, s, e, save=True: (asked.append((tid, s, e, save)), {"sources": [1] if (s, e) in shared else []})[1]
    b.base.write_json("library-ids.json", {f"Shows/{c['name']}": tid for tid, c in cat.items()})
    for name, n in (("Goes On", 2), ("Long Ago", 1), ("Never Watched", 1)):
        os.makedirs(f"{b.base.LIB}/Shows/{name}/Season 1")
        for e in range(1, n + 1):
            open(f"{b.base.LIB}/Shows/{name}/Season 1/{name} S01E0{e}.mkv", "wb").close()
    b.player.set_watched("file:Shows/Goes On/Season 1/Goes On S01E01.mkv", True)
    b.player.set_watched("file:Shows/Long Ago/Season 1/Long Ago S01E01.mkv", True)
    later = importlib.import_module("tvd.later")
    shows = lambda: b.call("GET", "/shows")[1]
    save = lambda tid, **more: b.call("POST", "/watchlist", {"id": tid, **{k: cat[tid][k] for k in ("type", "name")}, "year": "2026–", **more})
    assert (r := save("tt4"))[1].get("on"), r
    assert save("tt5")[1]["on"] and save("tt5")[1]["on"] and b.call("POST", "/watchlist", {"on": True})[0] == 400
    assert [c["name"] for c in shows()["watchlist"]] == ["A: Film", "Saved"], "the last one first, each once"

    later.look_for_new()
    assert [(s["name"], s["text"]) for s in shows()["new"]] == [("Saved", "New: S2E01"), ("Goes On", "2 new: S1E03 – S1E04")], shows()["new"]
    assert not any(save for *_, save in asked), "a person picks from that list by number"
    asked.clear(), shared.add((1, 5)), later.look_for_new()
    assert shows()["new"][0]["text"] == "3 new: S1E03 – S1E05" and asked == [("tt1", 1, 5, False)], (shows()["new"], asked)
    b.box.catalog.meta = lambda tid, kind=None: 1 / 0                           # offline: what was known stays
    later.look_for_new()
    b.box.catalog.meta = lambda tid, kind=None: cat[tid]
    assert len(shows()["new"]) == 2
    b.menu.open()
    browse = next(i for i in b.menu.stack[-1].items if i["label"] == "Browse")
    assert browse["right"].startswith("new episodes: Goes On, Saved"), browse
    b.base.write_json("browse.json", {"at": time.time(), "rows": [{"shelf": "Top", "titles": [{"id": "tt9", "name": "X"}]}]})
    b.menu.browse_page()
    rows = [(r["name"], [c["name"] for c in r["cards"]]) for r in b.menu.stack[-1].rows]
    assert [r[0] for r in rows] == ["New episodes", "Watchlist", "Top"] and rows[1][1] == ["A: Film", "Saved"], rows
    for e in (3, 4, 5):
        open(f"{b.base.LIB}/Shows/Goes On/Season 1/Goes On S01E0{e}.mkv", "wb").close()
    assert [s["name"] for s in shows()["new"]] == ["Saved"], "it's here now"
    print("later: new episodes of followed and saved shows, once there is a source; on the phone and in the TV's Browse")

    b.menu.title_page({"id": "tt5", "type": "movie", "name": "A: Film"})
    until(lambda: any("watchlist" in i["label"] for i in b.menu.stack[-1].items))
    star = lambda: next(i for i in b.menu.stack[-1].items if i["label"][0] in "★☆")
    star()["action"]()
    assert [c["name"] for c in shows()["watchlist"]] == ["Saved"]
    b.player.marks["file:Movies/A  Film (2026).mkv"] = {"finished": True, "updatedAt": "2026-01-01T00:00:00+00:00"}      # seen before: saved to see it again
    save("tt5"), time.sleep(1.1)
    assert len(shows()["watchlist"]) == 2
    b.player.set_watched("file:Movies/A  Film (2026).mkv", True), b.player.set_watched("file:Shows/Saved/Season 2/Saved S02E01.mkv", True)
    assert not shows()["watchlist"] and not shows()["new"], "watched"
    print("later: the watchlist, from the phone and the remote; what was watched leaves it")


def check_space(b):
    """A stick with 60 MB to spare and films of 48 MB: what fits, what waits, and what goes when it's watched."""
    MB, fetch, lib = 1 << 20, b.base.FETCH, b.base.LIB
    used = lambda: sum(os.stat(os.path.join(d, f)).st_blocks * 512 for d, _, fs in os.walk(fetch) for f in fs)
    extra = [0]                                                                 # what something else put on it
    shutil.disk_usage = lambda path: types.SimpleNamespace(free=b.fetcher.RESERVE + 60 * MB - used() - extra[0], total=1 << 37)
    other = b.seed("Other.2020", 48)
    source = lambda h, size=None, **more: b.call("POST", "/fetch", {"source": {"kind": "torrent", "hash": h, "release": "Film 2020", "file_index": 0, "size": size},
                                                                    "identity": {"id": "tt1", "type": "movie", "name": "Loop", "year": 2020}, **more})
    assert source(b.hash, 99 * MB)[0] == 400, "it alone is too big"
    assert source(b.hash, 48 * MB)[0] == 200
    code, r = source(other, 48 * MB)
    assert code == 400 and "Not enough space: needs 50 MB" in r["error"] and "for downloads that are running" in r["error"], r
    b.meet()
    until(lambda: b.row()["progress"] > 0)
    assert 20 * MB < b.call("GET", "/status")[1]["disk"]["coming"] < 48 * MB
    assert b.call("POST", "/fetch", {"magnet": f"magnet:?xt=urn:btih:{other}", "keep": False})[0] == 200, "how big a magnet is, nobody knows yet"
    b.meet(other)
    until(lambda: b.row(other)["short"])
    assert b.row(other)["paused"] and b.got(other) == 0 and b.call("POST", f"/fetch/{other}/pause", {"paused": False})[0] == 400
    b.menu.downloads_page()
    assert any(i["right"].startswith("no space") for i in b.menu.stack[-1].items)
    b.seeder.apply_settings({"upload_rate_limit": 0})
    until(lambda: os.path.exists(f"{lib}/{FILM[5:]}"), 60)
    until(lambda: b.box.fetcher.records[b.hash]["state"] == "done")
    menu = lambda text: urllib.request.urlopen(urllib.request.Request(f"{b.url}/share", text.encode(), {"Content-Type": "text/plain"})).read().decode().strip()
    played, b.players.Player.play = [], lambda self, key, *a, **k: played.append(key) or {"ok": True, "key": key}
    assert menu("Look at this: https://youtu.be/abc?si=1 nice") == "Playing on the TV" and played == ["url:https://youtu.be/abc?si=1"]
    assert menu("hello") == "There is no link in that" and b.call("POST", "/share", {"text": "hello"})[0] == 400, "a phone's share menu shows the words"
    grab, b.fetcher.Fetcher.grab = b.fetcher.Fetcher.grab, lambda self, src, ident, why, keep, play: played.append((src["hash"], keep, play)) or {"ok": True}
    b.box.screen = lambda: ("tv",)
    menu(f"magnet:?xt=urn:btih:{other}&dn=Other"), setattr(b.box, "screen", lambda: None)
    assert "downloads into the library" in menu(f"magnet:?xt=urn:btih:{other}&dn=Other") and played[1:] == [(other, False, True), (other, True, False)], played
    b.box.screen, b.fetcher.Fetcher.grab = None, grab
    setup = json.load(urllib.request.urlopen(f"{b.url}/share.json"))
    assert setup["categories"][0]["shortcuts"][0]["url"] == f"{b.url}/share", "the address the phone used"
    print("space: two films that fit one by one don't start together; a magnet waits once its size is known")

    eps = [f"Shows/Ex/Season 1/Ex S01E0{n}.mkv" for n in (1, 2, 3)]
    half = "Movies/Half (2021).mkv"
    for rel in (*eps, half):
        os.makedirs(os.path.dirname(f"{lib}/{rel}"), exist_ok=True)
        with open(f"{lib}/{rel}", "wb") as f:
            f.write(b"x" * 1000)
    b.base.write_json("library-ids.json", {"Shows/Ex": "tt9", FILM: "tt1", "file:" + half: None})
    b.box.catalog.meta = lambda tid, kind=None: {"id": tid, "type": "series", "name": "Ex", "videos": [{"season": 1, "episode": n} for n in (1, 2, 3)]}
    for key in (FILM, "file:" + half):
        os.makedirs(b.subs.subs_dir(key))
        for name in ("sqi-7", "sqi-natural"):
            open(f"{b.subs.subs_dir(key)}/{name}.srt", "w").close()
    here = lambda key: sorted(os.path.basename(f) for f in b.subs.subs_for(key))
    for key in (FILM, f"file:{eps[0]}", f"file:{eps[1]}"):
        b.player.set_watched(key, True)
    b.player.marks["file:" + half] = {"position": 900.0, "duration": 5400.0, "updatedAt": "2026-01-01T00:00:00+00:00"}
    spare = lambda: {g["name"]: g for g in b.call("GET", "/spare")[1]}
    b.player.session.update(state="paused", key=FILM)
    assert list(spare()) == ["Ex · Season 1"], "what's on, and what's half watched, is not for the bin"
    b.player.session.update(state="stopped", key=None)
    assert list(spare()) == ["Loop (2020)", "Ex · Season 1"] and spare()["Ex · Season 1"]["why"] == "2 watched episodes"

    b.menu.space_page()                                                         # with the remote: the show stays, the film goes
    row = lambda text: next(i for i in b.menu.stack[-1].items if text in i["label"])
    row("Ex")["action"]()
    assert row("Ex")["label"][0] == "○" and row("Loop")["label"][0] == "●" and "50 MB" in row("Delete")["label"], b.menu.stack[-1].items
    row("Delete")["action"](), row("Yes")["action"]()
    assert not os.path.exists(f"{lib}/{FILM[5:]}") and used() < MB and os.path.exists(f"{lib}/{eps[0]}")
    assert b.player.marks[FILM]["finished"] and here(FILM) == ["sqi-7.srt", "sqi-natural.srt"], "watched: what we know of it stays"
    assert b.call("POST", "/spare", {"keys": [f"file:{e}" for e in eps] + ["file:" + half]})[1]["deleted"] == 2, "only what's on the list"
    assert os.path.exists(f"{lib}/{eps[2]}") and os.path.exists(f"{lib}/{half}")
    now = b.call("GET", "/status")[1]["continue"]
    assert [(c["key"], c.get("next")) for c in now if "Ex" in c["key"]] == [(f"file:{eps[2]}", True)], "the show goes on after the deleted ones"
    t = b.call("GET", "/title/tt9")[1]["episodes"]
    assert [(bool(e["local"]), bool(e["seen"])) for e in t] == [(False, True), (False, True), (True, False)], t
    b.call("DELETE", "/item/" + quote("file:" + half))
    assert "file:" + half not in b.player.marks and here("file:" + half) == ["sqi-natural.srt"], "subtitles made by hand stay"
    print("space: watched films go, with the remote and the phone; the marks, the show's next episode and the subtitles stay")

    assert b.call("POST", f"/fetch/{other}/pause", {"paused": False})[0] == 200 and not b.row(other)["short"], "there's room now"
    b.meet(other)
    until(lambda: b.row(other)["progress"] > 0)
    extra[0] = b.fetcher.RESERVE
    until(lambda: "full" in (b.row(other)["short"] or ""))                       # not one byte more: the system needs the rest
    extra[0] = 0
    b.call("POST", f"/fetch/{other}/pause", {"paused": False}), b.meet(other)
    until(lambda: b.row(other)["state"] == "done", 60)
    assert not spare(), "played only, and new"
    rec, key = b.box.fetcher.records[other], b.row(other)["key"]
    b.cfg["stream_keep_hours"] = 0
    b.player.marks[key] = {"finished": True, "updatedAt": "2026-01-01T00:00:00+00:00"}       # seen long ago, and here again
    time.sleep(3)
    assert b.row(other), "it went before it was watched"
    b.player.marks.pop(key), rec.update(addedAt="2026-01-01T00:00:00+00:00")
    assert [(g["why"], g["tick"]) for g in spare().values()] == [("never played", False)]
    b.player.set_watched(key, True)
    until(lambda: not b.row(other))
    print("space: a full stick stops a download; what was only played goes after it's watched, and is offered when it's left")


def check_priority(b):
    """Two downloads share 4 MB/s; the film is 4500 s in 300 MB: 10 min ahead = 40 MB, 20 = 80."""
    other = b.seed("Other.2020", 600)
    b.grab(), b.grab(other, "Other")
    assert b.speed(3, other) > 5e5, "nobody is watching: they share"
    on = lambda pos: b.player.session.update(state="playing", key=FILM, name="Loop", position=pos, duration=4500.0, paused=False, queue=[])
    ahead = lambda: b.row()["buffer"] * 4500 - b.player.session["position"]
    on(b.row()["buffer"] * 4500 - 60)                    # a minute in hand
    until(lambda: b.row(other)["held"])
    time.sleep(4)                                        # what was already on its way lands first
    film = b.got()
    rest = b.speed(4, other)
    film = (b.got() - film) / 4
    assert not b.row()["held"] and film > 1e6 and rest < film / 10, (film, rest)
    b.menu.downloads_page()
    assert any(i["right"].startswith("waiting · ") for i in b.menu.stack[-1].items)
    until(lambda: not b.row(other)["held"], 40)
    assert 1150 < ahead() < 1700, ahead()
    t = time.time()
    until(lambda: b.speed(1, other) > 5e5)               # 20 min ahead: the other goes on
    print(f"priority: a download that waited is back at speed after {time.time() - t:.0f} s")
    assert ahead() > 600 and not b.row(other)["held"]    # more than enough in hand: nobody waits
    on(b.row()["buffer"] * 4500 - 60)                    # skipped to a minute before the end of what's here
    until(lambda: b.row(other)["held"])
    b.box.fetcher.shutdown()                             # a restart in the middle of it, nothing on any more
    b.player.session.update(state="stopped", key=None)
    b.start_fetcher()
    b.meet(other)
    until(lambda: b.speed(1, other) > 5e5)               # the wait must not outlive the restart
    assert not b.row(other)["held"]
    print("priority: the others wait for the film, go on once it's 20 min ahead")


def check_subs(b):
    """Subtitle files as people upload them, read back by ffmpeg (what mpv reads them with)."""
    one, two, odd = "00:00:01,000 --> 00:00:02,000", "00:00:03,500 --> 00:00:04,000", "0:00:03.5-->0:00:04.0"
    want = [(one, "Përshëndetje… nJë"), (two, "1984\nend")]        # … and ë hold bytes that look like line ends
    a, z = want[0][1], want[1][1]
    files = {"good": f"1\n{one}\n{a}\n\n2\n{two}\n{z}\n", "no first number": f"{one}\n{a}\n\n2\n{two}\n{z}\n",
             "no numbers": f"{one}\n{a}\n\n{two}\n{z}\n", "no blank lines": f"1\n{one}\n{a}\n2\n{two}\n{z}\n",
             "blank lines, BOM, CRLF": f"\ufeff\n\n1\n{one}\n\n{a}\n\n\n\n2\n{odd}\n{z}".replace("\n", "\r\n")}
    for name, text in files.items():
        with open(f"{b.root}/x.srt", "wb") as f:
            f.write(b.subs.tidy_srt(text.encode()))
        r = subprocess.run(["ffmpeg", "-v", "error", "-i", f"{b.root}/x.srt", "-f", "srt", "-"], capture_output=True, text=True)
        got = [(c.split("\n")[1], "\n".join(c.split("\n")[2:])) for c in r.stdout.strip().split("\n\n") if c]
        assert got == want, (name, got, r.stderr)
    assert b.subs.tidy_srt(b"[Script Info]\n") == b"[Script Info]\n"
    assert b.subs.albanian_letters("VETĖM NĖ SHTĖPI, ē'ėshtė? ĒUN – é".encode()).decode() == "VETËM NË SHTËPI, ç'është? ÇUN – é"
    key = "file:Movies/On (2021).mkv"                              # one damaged file among an item's subtitles
    os.makedirs(b.subs.subs_dir(key))
    for n in ("eng-1", "sqi-bad", "eng-2"):
        open(f"{b.subs.subs_dir(key)}/{n}.srt", "w").close()
    b.refuse = "sqi-bad"
    b.player._attach_subs(key)
    assert {"eng-1", "eng-2"} <= {os.path.basename(c[1])[:-4] for c in b.sent if c[0] == "sub-add"}
    assert {"English (downloaded)", "bad"} == {c[3] for c in b.sent if c[0] == "sub-add"}, "a named file shows its name"
    assert ["set", "sub-delay", "0"] in b.sent
    b.sent.clear()                                                 # picked in a computer, played on the Pi
    b.player.marks[key] = {"sub": {"file": f"/run/media/me/tvroot/media/tv/subs/{os.path.basename(b.subs.subs_dir(key))}/eng-1.srt", "lang": "eng"}}
    b.player._attach_subs(key)
    assert ["eng-1"] == [os.path.basename(c[1])[:-4] for c in b.sent if c[0] == "sub-add" and c[2] == "select"], b.sent
    print("subs: damaged files are repaired, one mpv can't read doesn't stop the others")


def check_web(b):
    """What a phone's browser does: one connection for many requests, compressed, live news; and who may."""
    film = f"{b.base.LIB}/Movies/On (2021).mkv"
    os.makedirs(os.path.dirname(film))
    with open(film, "wb") as f:
        f.write(bytes(range(256)) * 20000)
    key = quote("file:Movies/On (2021).mkv")
    c = http.client.HTTPConnection(*b.addr, timeout=30)

    def ask(method, path, body=None, **headers):
        c.request(method, path, body, {k.replace("_", "-"): v for k, v in headers.items()})
        r = c.getresponse()
        return r.status, r.headers, r.read()
    code, h, packed = ask("GET", "/", Accept_Encoding="gzip")
    line = c.sock.getsockname()
    plain = ask("GET", "/")[2]
    assert gzip.decompress(packed) == plain and len(packed) < len(plain) / 3, (len(packed), len(plain))
    assert ask("GET", "/", If_None_Match=h["ETag"])[0] == 304, "the phone has this page already"
    assert ask("GET", "/nowhere")[0] == 404 and ask("POST", "/ctl", '{"cmd":')[0] == 400 and ask("GET", "/thumb/file:no")[0] == 404
    assert ask("HEAD", f"/stream/{key}")[1]["Content-Length"] == "5120000"
    code, h, part = ask("GET", f"/stream/{key}", Range="bytes=1000-1999")
    assert code == 206 and h["Content-Range"] == "bytes 1000-1999/5120000" and part == (bytes(range(256)) * 9)[232:1232]
    assert len(ask("GET", f"/stream/{key}", Range="bytes=-700")[2]) == 700 and ask("GET", f"/stream/{key}", Range="bytes=5120000-")[0] == 416
    link = ask("GET", f"/open/{key}")[2].decode().splitlines()[-1]           # what the page gives for VLC on a computer
    mac = ask("GET", f"/open/{key}", User_Agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7)")[2]
    assert ElementTree.fromstring(mac).findtext(".//{*}location") == link and link.startswith(f"{b.url}/files/")
    with urllib.request.urlopen(link) as r, open(film, "rb") as f:
        assert r.read() == f.read()
    assert ask("GET", "/open/file:Movies/No.mkv")[0] == 404
    d = b.subs.subs_dir("file:Movies/On (2021).mkv")
    os.makedirs(d, exist_ok=True)
    for name in ("eng-1", "sqi-7", "sqi-natural"):
        with open(f"{d}/{name}.srt", "w") as f:
            f.write(name)
    b.player.marks["file:Movies/On (2021).mkv"] = {"sub": {"file": f"{d}/sqi-7.srt", "lang": "sqi"}}
    folder = link.rpartition("/")[0] + "/"                                  # what MX Player does: reads the folder, takes what has the film's name
    with urllib.request.urlopen(folder) as r:
        beside = [unquote(n) for n in re.findall('href="([^"]+)"', r.read().decode()) if n.startswith("On")]
    assert beside == ["On (2021).Albanian natural.srt", "On (2021).Albanian.srt", "On (2021).mkv", "On (2021).srt"], beside
    got = {x["lang"]: ask("GET", x["url"])[2].decode() for x in json.loads(ask("GET", f"/subfiles/{key}")[2])}
    assert got == {"Albanian": "sqi-7", "Albanian natural": "sqi-natural", "English": "eng-1"}, got
    assert ask("GET", "/files/Movies/On%20(2021).srt")[2] == b"eng-1", "English is what a phone's player shows by itself, whatever the TV shows"
    assert ask("GET", "/files/Nothing/")[0] == ask("GET", "/files/Movies/No.srt")[0] == 404 and ask("GET", "/files/../../etc/x.mkv")[0] == 404
    b.subs.find_subs = lambda key, cfg, lang, **_: {"subs": [{"lang": lang, "id": "9"}] if lang == "eng" else []}      # a stand-in for OpenSubtitles

    def install(key, pick, player, why):
        os.makedirs(b.subs.subs_dir(key), exist_ok=True)
        open(f"{b.subs.subs_dir(key)}/{pick['lang']}-{pick['id']}.srt", "w").close()
    b.subs.install_sub = install
    os.link(film, film.replace("On (2021)", "Bare (2022)"))
    bare = f"/subfiles/{quote('file:Movies/Bare (2022).mkv')}"
    offer = lambda method, body=None: [(x["lang"], x["url"]) for x in json.loads(ask(method, bare, body)[2])]
    assert offer("GET") == [("English", None), ("Albanian", None)], "the preferred languages are offered though there's none here"
    assert offer("POST", '{"lang": "eng"}') == [("English", "/files/Movies/Bare%20%282022%29.srt"), ("Albanian", None)]
    assert ask("POST", bare, '{"lang": "sqi"}')[0] == 404
    with urllib.request.urlopen(folder[:-1]) as r:                          # MX Player asks for the folder without the last /
        assert r.url == folder and "Bare%20%282022%29.srt" in r.read().decode()
    sound, was = {"volume": 0.5, "muted": False}, b.sound.run             # a stand-in for the sound system

    def wpctl(*cmd, **_):
        if cmd[1:2] == ("set-volume",):
            n = float(cmd[-1].strip("%+-")) / (100 if "%" in cmd[-1] else 1)
            sound["volume"] = n if "%" not in cmd[-1] else sound["volume"] + (n if cmd[-1].endswith("+") else -n)
        elif cmd[1:2] == ("set-mute",):
            sound["muted"] = not sound["muted"] if cmd[-1] == "toggle" else cmd[-1] == "1"
        return f"Volume: {sound['volume']:.2f}{' [MUTED]' if sound['muted'] else ''}" if cmd[1:2] == ("get-volume",) else ""
    b.sound.run = wpctl
    loud = lambda body: json.loads(ask("POST", "/audio/volume", json.dumps(body))[2])
    heard = [[v["percent"], v["muted"]] for x in ({"step": 5}, {"set": 30}, {"mute": True}, {"step": -5}, {"step": 5}) if (v := loud(x))]
    assert heard == [[55, False], [30, False], [30, True], [25, True], [30, False]], heard
    assert json.loads(ask("GET", "/audio/volume")[2])["percent"] == 30
    b.sound.run = was
    big = "Movies/Big & Long (2022).mkv"
    with open(f"{b.base.LIB}/{big}", "wb") as f:
        f.truncate(300 << 20)
    vlc = urllib.request.urlopen(ElementTree.fromstring(ask("GET", f"/open/{quote('file:' + big)}", User_Agent="Macintosh")[2]).findtext(".//{*}location"))
    assert b.player.playing_afar() == "file:" + big and b.box.auto_off.waiting_for(), "the Pi would switch itself off under the film"
    vlc.close()
    until(lambda: not b.player.playing_afar(), 5)
    assert ask("DELETE", f"/item/{key}", Origin="http://evil.example")[0] == 403 and os.path.exists(film), "another website deleted a film"
    assert ask("GET", "/status", Origin="http://evil.example")[0] == 200 and c.sock.getsockname() == line, "every request opened a connection"
    b.call("POST", "/play", {"key": "file:Movies/On (2021).mkv", "wake": False})
    live = http.client.HTTPConnection(*b.addr, timeout=10)
    live.request("GET", "/live")
    news = live.getresponse()

    def read():
        while not (text := news.readline()).startswith(b"data: "):
            pass
        return json.loads(text[6:])
    assert read()["session"]["key"] == "file:Movies/On (2021).mkv"
    t = time.time()
    b.call("POST", "/ctl", {"cmd": "stop"})
    while read()["session"]["state"] != "stopped":
        pass
    assert time.time() - t < 0.5, f"the news took {time.time() - t:.1f} s"

    class Conn:
        def __init__(self, here):
            self.here = here

        def getsockname(self):
            return self.here, 80, 0, 0
    b.network.addresses = lambda patterns: {"192.168.1.5": ip_network("192.168.1.0/24"), "2001:db8:1:2::5": ip_network("2001:db8:1:2::/64"),
                                            "fe80::5": ip_network("fe80::/64")}
    may = lambda here, there: b.network.lets_in(Conn(here), (there, 5), [])
    assert may("::ffff:192.168.1.5", "::ffff:192.168.1.9") and may("2001:db8:1:2::5", "2001:db8:1:2::9") and may("::1", "::1")
    assert may("fe80::5%wlan0", "fe80::9%wlan0") and may("::ffff:127.0.0.1", "::ffff:127.0.0.1")
    own = b.network.OWN_IP
    b.network.addresses = lambda patterns, was=b.network.addresses: {**was(patterns), own: ip_network(f"{own}/24", strict=False)}
    b.network._mine.clear()
    assert may(f"::ffff:{own}", "::ffff:203.0.113.9") and not may(f"::ffff:{own}", "::ffff:1.1.1.1"), "a phone on the Pi's own Wi-Fi"
    assert not may("2001:db8:1:2::5", "2606:4700::1"), "the whole internet can reach an IPv6 address"
    assert not may("::ffff:192.168.1.5", "::ffff:1.1.1.1") and not may("::ffff:10.9.9.9", "::ffff:10.9.9.1"), "not one of our interfaces"
    print("web: one connection, compressed, ranges, live news, strangers kept out")


def check_type(b):
    """The TV's keyboard is open: a phone finds it, by the code beside it, and types there."""
    b.network.NET["addr"] = "http://192.168.178.154"
    now = lambda: b.call("GET", "/status")[1]["typing"]
    say = lambda text, **more: b.call("POST", "/type", {"text": text, **more})
    b.box.catalog.find = lambda q: [{"id": "tt1", "type": "movie", "name": f"Found {q}", "year": 2020}]
    assert now() is None and say("x")[0] == 400, "nothing to type into"
    live = http.client.HTTPConnection(*b.addr, timeout=10)
    live.request("GET", "/live")
    news = live.getresponse()

    def heard():
        while not (line := news.readline()).startswith(b"data: "):
            pass
        return json.loads(line[6:])["typing"]
    assert heard() is None
    t = time.time()
    b.menu.open_to(b.menu.search_keyboard)
    while heard() is None:
        pass
    assert time.time() - t < 0.5 and now() == {"title": "Search", "text": "", "private": False}, now()
    assert scan(b, 61) == "http://192.168.178.154/?type" and b"typing" in urllib.request.urlopen(b.url + "/?type").read()
    for text in ("d", "du", "dune"):
        say(text)
    until(lambda: [r["label"] for r in b.menu.stack[-1].results or []] == ["Found dune"], 3)     # as if typed there
    b.menu.key("rewind")
    assert now()["text"] == "dun", "the remote types on"
    say("dune two", done=True)
    until(lambda: b.menu.stack[-1].items, 3)
    assert b.menu.stack[-1].items[0]["label"] == "Found dune two" and now() is None
    joined, b.menu.wifi_connect = [], lambda *a: joined.append(a)
    b.menu.wifi_password("Home")
    until(lambda: scan(b, 61) == "http://192.168.178.154/?type", 2)
    say("secret")
    assert b.menu.stack[-1].text == "secret" and now() == {"title": "Password for Home", "text": "", "private": True}, "every phone would see the password"
    say("secret 2", done=True)
    assert joined == [("Home", "secret 2")]
    b.menu.close()

    web = importlib.import_module("tvd.apps")                                   # a page of the Web app stands in
    page, a = {"text": None}, web.Apps.__new__(web.Apps)

    def evaluate(js):
        if ".get()" in js:
            return page["text"] and {"title": "Search", "text": page["text"], "private": False}
        if page["text"] is None:
            return False
        text, done = json.loads("[" + re.search(r"set\((.*)\)$", js)[1] + "]")
        page["text"] = None if done else text
        return True
    web.cdp_eval = evaluate
    a.active, a.running, a.asks, a.looks, a.kb, a.busy, a.cfg, b.box.apps = "web", "web", None, 0, None, 0, {"web": {"web": "webapp://home/"}}, a
    page["text"] = "ab"
    a.key("up", False)                                                          # only a key opens it: looked at then
    until(lambda: now() == {"title": "Search", "text": "ab", "private": False}, 2)
    assert say('a "b" \\ c')[0] == 200 and now()["text"] == 'a "b" \\ c'
    assert say("done", done=True)[0] == 200 and now() is None and say("x")[0] == 400
    b.box.apps = None
    print("type: a phone types on the TV's keyboards, live; a password stays on the TV")


def on_tv(b, layer=62):
    """What the QR code's overlay on the TV (61: the menu's) says now, as it was sent; None without one."""
    now = next((c for c in reversed(b.sent) if c[0] == "osd-overlay" and c[1] == layer), None)
    return None if not now or now[2] == "none" else now[3]


def scan(b, layer=62):
    """The TV painted, and given to a QR reader: what a phone gets from it. "" without a code, None with nothing there."""
    if not (now := on_tv(b, layer)):
        return None
    tv = [bytearray(1920) for _ in range(1080)]
    for grey, path in re.findall(r"1c&H(..)\1{2}&\\p1}([^{]*)", now):
        for x0, y0, x1, y1 in re.findall(r"m (\d+) (\d+) l \d+ \d+ (\d+) (\d+)", path):
            for y in range(int(y0), int(y1)):
                tv[y][int(x0):int(x1)] = bytes([int(grey, 16)]) * (int(x1) - int(x0))
    with open(f"{b.root}/tv.pgm", "wb") as f:
        f.write(b"P5 1920 1080 255\n" + b"".join(tv))
    return subprocess.run(["zbarimg", "-q", "--raw", f.name], capture_output=True, text=True).stdout.strip()


def check_black(b):
    """On the black screen, and over a paused film: the page's address as a QR code, read here as a phone reads it."""
    scanned = lambda: scan(b)

    def moves_to(ip, port=""):
        b.network.addresses = lambda patterns: {"127.0.0.1": ip_network("127.0.0.0/8"), ip: ip_network(f"{ip}/24", strict=False)} if ip else {}
        b.network.announce_address([], port)
    b.network.wifi_name = lambda: "Home {\\p1}"
    film = f"{b.base.LIB}/Movies/On (2021).mkv"
    os.makedirs(os.path.dirname(film))
    open(film, "wb").close()
    threading.Thread(target=b.qr.watch_idle, args=(b.player,), daemon=True).start()
    time.sleep(2)
    assert scanned() is None, "no address yet: nothing to scan"
    moves_to("192.168.178.154")
    until(lambda: scanned() == "http://192.168.178.154", 1)
    moves_to("172.20.10.11", ":7676")                                           # a phone's hotspot; not port 80
    until(lambda: scanned() == "http://172.20.10.11:7676", 2)
    b.menu.open()
    until(lambda: scanned() is None, 1)
    b.menu.close()
    until(lambda: scanned())
    b.player.play("file:Movies/On (2021).mkv", wake=False)
    until(lambda: scanned() is None, 1)
    b.player.session = {"state": "stopped"}                                     # between two episodes
    time.sleep(0.7)
    b.player.play("file:Movies/On (2021).mkv", wake=False)
    time.sleep(1.5)
    assert scanned() is None, "the code is over the film"

    def pause(on):
        b.conn.sendall((json.dumps({"event": "property-change", "name": "pause", "data": on}) + "\n").encode())
    b.conn.sendall(b'{"event": "file-loaded"}\n')
    pause(True), time.sleep(2)
    assert scanned() is None, "a short pause: the picture stays as it is"
    b.menu.open(), time.sleep(2)
    assert scanned() is None, "the code is over the menu"
    b.menu.close(), time.sleep(0.7)
    assert scanned() is None, "picked in the menu, the next film may be starting"
    until(lambda: scanned() == "http://172.20.10.11:7676", 3)
    pause(False)
    until(lambda: scanned() is None, 1)
    pause(True), time.sleep(2)
    assert scanned() is None, "every pause counts from its own start"
    until(lambda: scanned(), 2.5)                                               # within 5 s (asked)
    b.player.ctl("stop")
    until(lambda: scanned())
    b.sent.clear()
    b.conn.shutdown(socket.SHUT_RDWR)                                           # mpv restarts: its screen is empty
    until(lambda: scanned())
    was, b.qr.IDLE = b.qr.IDLE, 0                                               # nobody there for 10 min
    until(lambda: re.search(r"}\d\d:\d\d(\n|$)", on_tv(b) or ""), 3)
    assert scanned() == "http://172.20.10.11:7676" and "D8D8D8" not in on_tv(b), "dim, with the time, and a phone still reads it"
    b.menu.open(), b.menu.close(), setattr(b.qr, "IDLE", was)
    until(lambda: "D8D8D8" in (on_tv(b) or ""), 5)
    moves_to(None)
    until(lambda: scanned() is None, 2)
    print("black: the code leads to the page, follows the address, makes way for the menu and a film, and is over a paused film within 5 s")


class Iwd:
    """Stands in for iwd and the radio: one mode at a time; what's saved are files, as with iwd."""
    def __init__(self, b, air):
        self.b, self.air, self.mode, self.on, self.files, self.log = b, air, "station", None, {}, []
        self.bad = 0                                                            # so many joins fail, as the chip's first ones do
        b.network.run = self.run
        b.network.sudo = self.sudo

    def moved(self):
        self.b.network.announce_address(["wlan0"], "")

    def run(self, *cmd, timeout=15):
        self.log.append(" ".join(cmd))
        if cmd[:2] == ("ip", "-j"):
            ip = self.b.network.OWN_IP if self.mode == "ap" else "192.168.5.20" if self.on else None
            return json.dumps([{"ifname": "wlan0", "addr_info": [{"family": "inet", "local": ip, "prefixlen": 24}] if ip else []}])
        known = [f[:-4] for f in self.files if f.endswith(".psk")]
        what, *args = cmd[3:]                                                   # sudo -n iwctl …
        if what == "known-networks":
            if args[-1] == "forget":
                self.files.pop(args[0] + ".psk", None)
            if args[-1] == "show":
                return "            AutoConnect           yes  \n"
            return "".join(f"  {n}             psk          Jan  1,  9:14 AM\n" for n in known)
        if what == "device":
            if "set-property" in args and args[-1] != self.mode:
                self.mode, self.on = args[-1], None
                if self.mode == "station":                                      # a saved one in range is taken by itself
                    self.on = next((n for n in known if self.opens(n)), None)
                self.moved()
            return f"         *  Mode                  {self.mode}   \n"
        if what == "ap":
            assert self.mode == "ap" or args[1] in ("show", "stop"), "no access point in station mode"
            return "            Started               yes  \n" if self.mode == "ap" else ""
        if args[1] in ("scan", "get-networks", "connect") and self.mode != "station":
            return "No station on device: 'wlan0'\n"
        if args[1] == "get-networks":
            return "".join(f"  {'>' if n == self.on else ' '}   {n}             psk      ****  \n" for n in self.air)
        if args[1] == "connect" and self.opens(args[2]):
            self.bad -= 1
            if self.bad < 0:
                self.on = args[2]
                self.moved()
        return (f"            State                 {'connected' if self.on else 'disconnected'}   \n"
                + (f"            Connected network     {self.on}   \n" if self.on else "")) if args[1] == "show" else ""

    def opens(self, name):
        return name in self.air and f"Passphrase={self.air[name]}\n" in self.files.get(name + ".psk", "")

    def sudo(self, *cmd, stdin=None):
        self.log.append(" ".join(cmd))
        path = cmd[-1].removeprefix("/var/lib/iwd/")
        if cmd[0] == "install":
            self.files[path] = stdin
        return subprocess.CompletedProcess(cmd, 0, self.files.get(path, "") if cmd[0] == "cat" else "")


def check_setup(b):
    """A new place, where the Pi knows no Wi-Fi: from the black screen to the household's Wi-Fi, by phone."""
    hot = b.hotspots
    hot.MAC = f"{b.root}/mac"
    with open(hot.MAC, "w") as f:
        f.write("88:a2:9e:12:ab:cd\n")
    hot.Hotspot.AFTER, hot.Hotspot.AGAIN, h = 2, 5, hot.Hotspot()
    hot.wifi_scan = b.network.wifi_scan = lambda: time.sleep(0.3)
    film = f"{b.base.LIB}/Movies/On (2021).mkv"
    os.makedirs(os.path.dirname(film)), open(film, "wb").close()
    b.box.hotspot, iwd = h, Iwd(b, {"Home": r"right\\one", "Neighbour": "?"})
    iwd.files["Home.psk"] = old = "[IPv4]\nSendHostname=true\n\n[Security]\nPassphrase=the one before\n\n[Settings]\nAutoConnect=true\n"       # the router has a new password
    for fn in (h.watch, lambda: b.qr.watch_idle(b.player)):
        threading.Thread(target=fn, daemon=True).start()

    until(lambda: "Joining Home" in (on_tv(b) or ""), 8)                         # not just black meanwhile
    until(lambda: "try 3 of 5" in (on_tv(b) or ""), 8)
    until(lambda: (scan(b) or "").startswith("WIFI:") and "Couldn't join Home" in on_tv(b), 15)
    join = scan(b)
    name, password = re.fullmatch(r"WIFI:T:WPA;S:(.+);P:([a-zA-Z]{12,});;", join).groups()
    assert name == "WLAN-12ABCD" and f"Passphrase={password}\n" in iwd.files[f"ap/{name}.ap"]
    assert name in on_tv(b) and password in on_tv(b), "a phone that can't scan needs them to read"
    c = http.client.HTTPConnection(*b.addr, timeout=5)

    def get(path, host="203.0.113.1"):
        c.close()
        c.request("GET", path, headers={"Host": host})
        r = c.getresponse()
        return r.status, r.getheader("Location"), r.read()
    assert get("/generate_204", "connectivitycheck.gstatic.com")[:2] == (302, "http://tv.lan/"), "the phone thinks it has internet"
    assert b"Wi-Fi for the TV" in get("/")[2]
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as free:
        free.bind(("127.0.0.1", 0))
        dns = free.getsockname()
    threading.Thread(target=hot.names, args=(dns,), daemon=True).start()
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(3)
        time.sleep(0.2)
        for junk in (b"", b"\0" * 5, b"\xff" * 40):
            s.sendto(junk, dns)
        for kind, end in ((1, socket.inet_aton("203.0.113.1")), (28, bytes([0, kind := 28, 0, 1]))):
            s.sendto(b"\x12\x34\1\0\0\1\0\0\0\0\0\0\7captive\5apple\3com\0" + bytes([0, kind, 0, 1]), dns)
            a = s.recv(500)
            assert a[:2] == b"\x12\x34" and a.endswith(end) and a[7] == (kind == 1), a

    seen = b.call("GET", "/setup")[1]
    assert [(n["name"], n["known"]) for n in seen["networks"]] == [("Home", True), ("Neighbour", False)], seen
    assert b.call("POST", "/setup", {"name": "Home", "password": "short"})[0] == 400
    assert b.call("POST", "/setup", {"name": "Home", "password": "the wrong one"})[0] == 200
    until(lambda: scan(b) == "" and "Joining Home" in on_tv(b), 3)
    until(lambda: h.stage == "on", 40)
    until(lambda: scan(b) == join and "Couldn't join Home" in on_tv(b), 3)
    assert iwd.files["Home.psk"] == old, "a typing mistake cost the password that was saved"
    assert "Couldn't join" in b.call("GET", "/setup")[1]["error"]
    b.call("POST", "/setup", {"name": "Home", "password": r"right\one"})
    until(lambda: scan(b) == "http://192.168.5.20", 20)
    new = iwd.files["Home.psk"]
    assert "SendHostname=true" in new and "AutoConnect=true" in new and "the one before" not in new, "the other settings of that Wi-Fi are lost"
    assert h.stage is None and get("/generate_204")[0] == 404 and b"/live" in get("/")[2]
    assert not any(w in line for line in iwd.log for w in ("right", "the wrong one", password)), "a password on a command line: it's in the system's log"

    iwd.air.pop("Home"), setattr(iwd, "on", None), iwd.moved()                   # the power was away: the router is slower than us
    b.player.session = {"state": "playing"}
    time.sleep(4)
    assert h.stage is None, "the radio is taken during a film"
    b.player.session = {"state": "stopped"}
    until(lambda: h.stage == "on", 12)
    iwd.air["Home"] = r"right\\one"
    until(lambda: scan(b) == "http://192.168.5.20", 15)
    setattr(iwd, "on", None), iwd.moved(), iwd.log.clear()                       # the first tries fail (1 start in 3)
    iwd.bad = 3
    until(lambda: scan(b) == "http://192.168.5.20", 15)
    assert not any("Mode ap" in line for line in iwd.log), "our own Wi-Fi came on next to the known one"
    b.menu.wifi_phone()                                                         # asked for in the menu, with Wi-Fi
    until(lambda: scan(b) == join, 12)
    b.call("POST", "/setup", {"alone": True})                                   # taken along, to a place without Wi-Fi
    time.sleep(h.AGAIN + 2)
    assert h.stage == "on" and "still the remote" in on_tv(b) and b"/live" in get("/")[2] and b.call("GET", "/status")[1]["alone"]
    assert b.call("POST", "/play", {"key": "file:Movies/On (2021).mkv", "wake": False})[0] == 200 and not get("/")[2].count(b"Wi-Fi for the TV")
    b.player.ctl("stop")
    b.call("POST", "/setup", {"alone": False})
    assert b"Wi-Fi for the TV" in get("/")[2]
    until(lambda: scan(b) == "http://192.168.5.20", 20)
    print("setup: a phone gives the TV its Wi-Fi; a mistake costs nothing; the known Wi-Fi comes back by itself; without any, the remote works")


def check_lan(b):
    """The Pi's films on a computer over the network: the real pc.py there, without the stick; mpv without a picture."""
    show = [f"Shows/Lan/Season 1/Lan S01E0{n}.mkv" for n in (1, 2)]
    os.makedirs(os.path.dirname(f"{b.base.LIB}/{show[0]}"))
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=s=160x90:r=5:d=600", "-f", "lavfi", "-i", "anullsrc=d=600",
                    "-c:v", "libx264", "-preset", "ultrafast", "-c:a", "aac", "-shortest", f"{b.base.LIB}/{show[0]}"], check=True)
    os.link(f"{b.base.LIB}/{show[0]}", f"{b.base.LIB}/{show[1]}")
    one, two = (f"file:{rel}" for rel in show)
    d = b.subs.subs_dir(one)
    os.makedirs(d)
    for name, text in (("eng-1.srt", "Hello"), ("sqi-Natural.srt", "Tungjatjeta")):
        with open(f"{d}/{name}", "w") as f:
            f.write(f"1\n00:00:01,000 --> 00:09:50,000\n{text}\n")
    b.player.marks[one] = {"position": 300.0, "duration": 600.0, "updatedAt": "2026-01-01T00:00:00+00:00", "sub": {"file": f"{d}/sqi-Natural.srt", "lang": "sqi"}, "sub_delay": 1.5}
    home, run = f"{b.root}/pc", f"{b.root}/run"
    os.makedirs(f"{home}/bin"), os.makedirs(run, mode=0o700)
    for name, what in (("google-chrome-stable", "sleep 300"), ("mpv", '/usr/bin/env PATH=/usr/bin:/usr/local/bin mpv "$@" --vo=null --ao=null')):
        with open(f"{home}/bin/{name}", "w") as f:
            f.write(f"#!/bin/sh\nexec {what}\n")
        os.chmod(f.name, 0o755)
    env = {k: v for k, v in os.environ.items() if k not in ("TV_ROOT", "TV_MPV_SOCK", "DISPLAY", "WAYLAND_DISPLAY")}
    pc = subprocess.Popen([sys.executable, f"{HERE}/pc.py"], env={**env, "HOME": home, "XDG_RUNTIME_DIR": run, "PATH": f"{home}/bin:{env['PATH']}",
                                                                    "TV_PI": b.url, "PC_PORT": "0"}, stdout=subprocess.PIPE, text=True)
    try:
        port = int(pc.stdout.readline().split()[-1])

        def ask(method, path, body=None, host=f"127.0.0.1:{port}"):
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            c.request(method, path, body and json.dumps(body), {"Host": host})
            r = c.getresponse()
            return r.status, r.read()
        assert b"/live" in ask("GET", "/")[1] and json.loads(ask("GET", "/status")[1])["session"]["state"] == "stopped", "the window shows the Pi's page"
        assert ask("GET", "/status", host="evil.example")[0] == 403 and ask("POST", "/here", {"key": one}, host="evil.example")[0] == 403
        s = socket.socket(socket.AF_UNIX)
        until(lambda: os.path.exists(f"{run}/pi-tv/mpv.sock"))
        s.connect(f"{run}/pi-tv/mpv.sock")
        lines = s.makefile()

        def mpv(*cmd):
            s.sendall((json.dumps({"command": cmd, "request_id": 5}) + "\n").encode())
            while (a := json.loads(lines.readline())).get("request_id") != 5:
                pass
            return a.get("data")
        get, place = lambda prop: mpv("get_property", prop), lambda key: b.player.marks.get(key) or {}
        t = time.time()
        assert ask("POST", "/here", {"key": one})[0] == 200
        until(lambda: (get("time-pos") or 0) >= 295, 5)
        print(f"lan: the film is on after {time.time() - t:.1f} s, at its place")
        until(lambda: (get("current-tracks/sub") or {}).get("title") == "Natural" and get("sub-delay") == 1.5, 5)
        until(lambda: get("sub-text") == "Tungjatjeta", 5)
        assert len([t for t in get("track-list") if t["type"] == "sub"]) == 2
        assert b.box.auto_off.waiting_for() and b.player.session["state"] == "stopped", "the Pi would switch itself off under the film"
        mpv("seek", 400, "absolute")
        until(lambda: place(one).get("position", 0) >= 400, 15)
        mpv("script-message", "tv-stop")                                         # its window is closed
        until(lambda: get("idle-active") and not b.player.playing_afar(), 5)
        b.player.set_watched(two, False)
        ask("POST", "/here", {"key": one, "start": 595})
        until(lambda: "E02" in (get("path") or "") and (get("time-pos") or 0) > 0, 15)      # the next episode by itself
        assert place(one)["finished"], place(one)
        mpv("seek", 200, "absolute"), time.sleep(1.5)
        b.switch_off()                                                           # it plays on from memory
        time.sleep(1)
        assert get("time-pos") > 200 and ask("GET", "/")[0] == 200 and ask("GET", "/status")[0] == 503
        mpv("script-message", "tv-stop")
        until(lambda: os.path.exists(f"{home}/.local/share/pi-tv/places.json"), 10)
        assert place(two).get("position", 0) < 200
        sock = socket.create_server(b.addr)
        b.server.serve(sock)                                                     # and on again
        until(lambda: 200 <= place(two).get("position", 0) < 220, 15)
        print("lan: place, subtitles and the next episode as on the TV; with the Pi off the place is kept here, and told later")
    finally:
        pc.terminate()
        pc.wait(10)


CHECKS = {"web": check_web, "lan": check_lan, "later": check_later, "setup": check_setup, "black": check_black, "subs": check_subs, "downloads": check_downloads, "priority": check_priority, "screen": check_screen, "sleep": check_sleep, "space": check_space, "type": check_type}
SIZE_MB = {"priority": 300, "space": 48}

if __name__ == "__main__":
    if not sys.argv[1:]:
        runs = [subprocess.Popen([sys.executable, __file__, c]) for c in CHECKS]
        sys.exit(any([r.wait() for r in runs]))
    code = 1
    try:
        CHECKS[sys.argv[1]](Box(SIZE_MB.get(sys.argv[1], 160)))
        print(f"{sys.argv[1]}: OK")
        code = 0
    except Exception:
        import traceback
        traceback.print_exc()
    finally:
        sys.stdout.flush()
        root = os.environ.get("TV_ROOT", "")
        if "tvtest-" in root:
            shutil.rmtree(root, ignore_errors=True)
        os._exit(code)
