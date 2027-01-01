"""Puts tvd together. First what a person waits for: the phone page, the remote, the menu. Then the rest."""
import os, signal, socket, threading

from .base import box, event, LIB, live, load_config, STATE
from .hotspot import Hotspot
from .network import announce_address, lets_in, watch_addresses, watch_internet
from .disks import DISK
from .catalog import Catalog
from .later import watch_new
from .files import Mover
from .player import Player
from .posters import POSTER_Q, warm_browse
from .menu import TvMenu
from .apps import Apps
from .qr import watch_idle
from .screen import tv_screen, watch_screen
from .cec import Cec
from .system import AutoOff, Sleep
from .server import serve
from . import api  # noqa: F401 — its routes


def assemble(cfg, tv=True):
    """The parts, into `box`, where they find each other. tv: with a menu and apps on a TV (not on a computer)."""
    box.catalog = Catalog(cfg)
    box.cec = Cec(cfg)
    box.screen = tv_screen if tv else None
    box.player = Player(box.cec)
    box.auto_off, box.mover = AutoOff(), Mover()
    if tv:
        box.menu = TvMenu(box.player, box.cec)
        POSTER_Q.on_ready = box.menu.posters_landed
        box.apps = Apps(cfg, box.player, box.cec, box.menu)
        box.hotspot = Hotspot()
        box.sleep = Sleep(cfg)


def start_downloads(cfg):
    """libtorrent takes seconds to load from the stick: nothing else waits for it."""
    try:
        from .fetcher import Fetcher
        box.fetcher = Fetcher(cfg)
    except ImportError as e:                     # the box still plays its library without it
        event("fetch.unavailable", error=str(e))
    finally:
        box.downloads_ready.set()
        live.changed()


def save():
    """Everything that's only in memory, onto the stick."""
    if box.fetcher:
        box.fetcher.shutdown()                   # with what it has of each torrent: the next start needn't check them
    with box.player.lock:
        if box.player.dirty:
            box.player._save_marks()


def sockets():
    """Open already: systemd holds them (tvd.socket), so a phone that asks while tvd starts waits instead of
    failing. Started by hand: our own."""
    given = int(os.environ.pop("LISTEN_FDS", 0)) if os.environ.pop("LISTEN_PID", "") == str(os.getpid()) else 0
    return ([socket.socket(fileno=3 + i) for i in range(given)]
            or [socket.create_server(("::", box.port), family=socket.AF_INET6, backlog=64, dualstack_ipv6=True)])


def ready():
    """Tells systemd: what waits for tvd may start."""
    if os.environ.get("NOTIFY_SOCKET"):
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.sendto(b"READY=1", os.environ["NOTIFY_SOCKET"].replace("@", "\0", 1))


def main():
    os.makedirs(STATE, exist_ok=True)
    os.makedirs(LIB, exist_ok=True)
    cfg = load_config()
    done = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: done.set())
    assemble(cfg)
    socks = sockets()
    for s in socks:
        serve(s, lambda conn, client: lets_in(conn, client, cfg["bind"]))
    ready()
    port = "" if 80 in [s.getsockname()[1] for s in socks] else f":{box.port}"
    event("tvd.started", cec=box.cec.dev)
    for name, fn in {"downloads": lambda: start_downloads(cfg), "disks": DISK.loop, "net": watch_internet,
                     "address": lambda: watch_addresses(lambda: announce_address(cfg["bind"], port)),
                     "screen": lambda: watch_screen(box.player), "qr": lambda: watch_idle(box.player),
                     "hotspot": box.hotspot.watch,
                     "new-episodes": watch_new, "browse-warm": lambda: warm_browse(TvMenu.P_COLS * 2)}.items():
        threading.Thread(target=fn, daemon=True, name=name).start()
    done.wait()
    save()
    event("tvd.stopped")
    os._exit(0)                                  # the threads are daemons: nothing left to do
