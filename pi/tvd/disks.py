"""Plug-in disks: each is its own library while it's in (mounted by /opt/tv/disk-mount)."""
import os, threading, time

from .base import DISKS, event
from .text import pretty_name, VIDEO_EXT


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
