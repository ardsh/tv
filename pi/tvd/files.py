"""Deleting and moving films."""
import hashlib, os, shutil, subprocess, threading, time

from .base import _fsync_dir, box, DISKS, event, HERE, LIB, now
from .disks import DISK, disk_of
from .library import item_name, resolve
from .subs import subs_dir


def delete_item(p, key, why="request"):
    """Delete one library item for good: a downloaded file leaves its download (the whole
    download when it was the only file), a library file or a plug-in disk's file is unlinked."""
    if box.fetcher and box.fetcher.by_key(key):
        return box.fetcher.remove_file(key, why=f"item deleted ({why})")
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
    if box.mover.busy(names):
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
        p, key, disk = box.player, j["key"], j["disk"]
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
