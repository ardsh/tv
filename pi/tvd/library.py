"""What's here: files by key, shows and films, and what plays after what."""
import os, re, string
from functools import lru_cache
from urllib.parse import quote

from .base import box, DISKS, LIB
from .text import EPISODE_RE, natural, pretty_name, VIDEO_EXT
from .disks import DISK, disk_of
from .links import album_of, link_how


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
    for v in (box.fetcher.views() if box.fetcher else []):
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


def locate(key):
    """Item key -> what mpv opens. A library file, else a live fetch (through our
    own /stream, which waits for pieces instead of handing mpv zeros), else a URL."""
    if key.startswith("url:"):
        return link_how(key[4:]) or key[4:]
    try:
        return resolve(key)
    except FileNotFoundError:
        if box.fetcher and box.fetcher.by_key(key):
            return f"http://127.0.0.1:{box.port}/stream/{quote(key, safe='')}?wait=1"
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


def prune_dirs(d, stop):
    stop = os.path.realpath(stop)
    d = os.path.realpath(d)
    while d.startswith(stop + os.sep) and os.path.isdir(d) and not os.listdir(d):
        os.rmdir(d)
        d = os.path.dirname(d)


SITE_PREFIX_RE = re.compile(r"(?i)^(www\.)?[\w-]+\.(org|com|net|to|cc|re|me|io|se)\s*-\s*")


@lru_cache(4096)
def disk_show_name(key):
    """'Rick and Morty' for '.../www.UIndex.org - Rick and Morty S08E01 ... .mkv' or
    '.../rick.and.morty.s08e04.1080p.mkv'; '' when the file has no name before SxxEyy."""
    stem = SITE_PREFIX_RE.sub("", os.path.splitext(os.path.basename(key))[0])
    ep = EPISODE_RE.search(stem)
    head = re.sub(r"[._]+", " ", stem[:ep.start()] if ep else "")
    head = re.sub(r"\s+", " ", head).strip(" -[(")
    return string.capwords(head) if head.islower() else head


@lru_cache(4096)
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
    gone = {}                          # watched and deleted: the show still goes on after them
    for key, m in marks.items():
        sh = shows.get(show_dir(key)) if m.get("finished") else None
        ep = sh and EPISODE_RE.search(os.path.basename(key))
        at = sh and {"key": key, "season": int(ep[1]), "episode": int(ep[2]), "mark": m}
        if sh and not any((e["season"], e["episode"]) == (at["season"], at["episode"]) for e in sh["episodes"]):
            gone.setdefault(sh["dir"], []).append(at)
    for sh in shows.values():
        order = lambda e: (e["season"], e["episode"])
        sh["episodes"].sort(key=order)
        every = sorted(sh["episodes"] + gone.get(sh["dir"], []), key=order)
        sh["next"] = next_up(every)
        sh["unwatched"] = sum(1 for e in sh["episodes"] if not (e["mark"] or {}).get("finished"))
        sh["updatedAt"] = max(((e["mark"] or {}).get("updatedAt") or "") for e in every)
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
