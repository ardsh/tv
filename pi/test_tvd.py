#!/usr/bin/env python3
"""End to end on a computer: the real tvd (API, fetcher, TV menu) and the `tv` CLI, against
torrents seeded on loopback, a stand-in mpv and a stand-in TV. Needs libtorrent, ffmpeg and zbar; ~1 min, nothing
leaves the machine.

  python3 pi/test_tvd.py [black|downloads|priority|screen|subs|web]     all at once by default"""
import gzip, http.client, importlib, json, os, re, socket, subprocess, sys, tempfile, threading, time, urllib.error, urllib.request, warnings
from ipaddress import ip_network
from urllib.parse import quote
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
        names = ("base", "fetcher", "library", "main", "menu", "network", "player", "qr", "screen", "server", "subs")
        self.base, self.fetcher, self.library, self.main, self.menus, self.network, self.players, self.qr, self.screen, self.server, self.subs = (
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
        self.server.serve(sock)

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
    print("screen: follows the TV, the film comes back at its place, no restart loop; its sound is found, the hint shown")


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
    c = http.client.HTTPConnection(*b.addr, timeout=10)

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
    assert not may("2001:db8:1:2::5", "2606:4700::1"), "the whole internet can reach an IPv6 address"
    assert not may("::ffff:192.168.1.5", "::ffff:1.1.1.1") and not may("::ffff:10.9.9.9", "::ffff:10.9.9.1"), "not one of our interfaces"
    print("web: one connection, compressed, ranges, live news, strangers kept out")


def check_black(b):
    """On the black screen, and over a long pause: the page's address as a QR code, read here as a phone reads it."""
    def scanned():
        """What's on the TV now, painted and given to a QR reader."""
        now = next((c for c in reversed(b.sent) if c[0] == "osd-overlay" and c[1] == 62), None)
        if not now or now[2] == "none":
            return None
        tv = [bytearray(1920) for _ in range(1080)]
        for grey, path in re.findall(r"1c&H(..)\1{2}&\\p1}([^{]*)", now[3]):
            for x0, y0, x1, y1 in re.findall(r"m (\d+) (\d+) l \d+ \d+ (\d+) (\d+)", path):
                for y in range(int(y0), int(y1)):
                    tv[y][int(x0):int(x1)] = bytes([int(grey, 16)]) * (int(x1) - int(x0))
        with open(f"{b.root}/tv.pgm", "wb") as f:
            f.write(b"P5 1920 1080 255\n" + b"".join(tv))
        return subprocess.run(["zbarimg", "-q", "--raw", f.name], capture_output=True, text=True).stdout.strip()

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
    b.qr.PAUSED = (3, *b.qr.PAUSED[1:])                                         # minutes, for a person

    def pause(on):
        b.conn.sendall((json.dumps({"event": "property-change", "name": "pause", "data": on}) + "\n").encode())
    b.conn.sendall(b'{"event": "file-loaded"}\n')
    pause(True), time.sleep(2)
    assert scanned() is None, "a short pause: the picture stays as it is"
    b.menu.open(), time.sleep(2)
    assert scanned() is None, "the code is over the menu"
    b.menu.close(), time.sleep(0.7)
    assert scanned() is None, "picked in the menu, the next film may be starting"
    until(lambda: scanned() == "http://172.20.10.11:7676", 2)
    pause(False)
    until(lambda: scanned() is None, 1)
    pause(True), time.sleep(2)
    assert scanned() is None, "every pause counts from its own start"
    until(lambda: scanned(), 3)
    b.player.ctl("stop")
    until(lambda: scanned())
    b.sent.clear()
    b.conn.shutdown(socket.SHUT_RDWR)                                           # mpv restarts: its screen is empty
    until(lambda: scanned())
    moves_to(None)
    until(lambda: scanned() is None, 2)
    print("black: the code leads to the page, follows the address, makes way for the menu and a film, and comes back in a long pause")


CHECKS = {"web": check_web, "black": check_black, "subs": check_subs, "downloads": check_downloads, "priority": check_priority, "screen": check_screen}
SIZE_MB = {"priority": 300}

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
            import shutil
            shutil.rmtree(root, ignore_errors=True)
        os._exit(code)
