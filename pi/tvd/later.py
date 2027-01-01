"""For later: the watchlist, and new episodes of the shows that someone here follows."""
import os, threading, time
from datetime import datetime, timedelta, timezone

from .base import box, event, live, now, read_json, write_json
from .network import online
from .text import clean, EPISODE_RE
from .library import library, show_dir
from .titles import lib_id, lib_refs_for
from .catalog import title_card


_lock = threading.Lock()
ago = lambda **t: (datetime.now(timezone.utc) - timedelta(**t)).isoformat(timespec="seconds")


def watchlist():
    """The newest first. A film is off it once it's watched, a show once an episode is, if that was after it was put here."""
    marks = [(k, m) for k, m in box.player.marks.items() if m.get("finished")]

    def watched(c):
        name, year = clean(c["name"]), str(c.get("year") or "")[:4]
        mine = {*lib_refs_for(c["id"]), f"Shows/{name}", f"Movies/{name} ({year})", f"Movies/{name}"}
        return any(m.get("updatedAt", "") > c["at"] and mine & {k, show_dir(k), os.path.splitext(k[5:])[0]} for k, m in marks)
    return [c for c in read_json("watchlist.json", []) if not watched(c)]


def remember(card, on=True):
    """Put a title on the watchlist, or take it off."""
    if not card.get("id") or on and not card.get("name"):
        raise ValueError("which title?")
    with _lock:
        rest = [c for c in watchlist() if c["id"] != card["id"]]
        new = [{**{k: card.get(k) for k in ("id", "type", "name", "year", "poster", "rating")}, "at": now()}] if on else []
        write_json("watchlist.json", new + rest)
    event("watchlist.added" if on else "watchlist.removed", id=card["id"], title=card.get("name"))
    return {"ok": True, "on": bool(on)}


# ---------------------------------------------------------------- new episodes

NEW, FOLLOWED = {"days": 30}, {"days": 365}      # out for no longer than; an episode watched within


def followed():
    """{title id: the last (season, episode) that is here or was watched, None for none}, of the shows with an episode
    watched in the last year, and those on the watchlist."""
    last, yes, out = {}, set(), {}
    done = {k: m for k, m in box.player.marks.items() if m.get("finished")}
    for key in {i["key"] for i in library()} | set(done):
        d, ep = show_dir(key), EPISODE_RE.search(os.path.basename(key))
        if d and ep:
            last[d] = max(last.get(d, ((0, 0), "")), ((int(ep[1]), int(ep[2])), key))
            if (done.get(key) or {}).get("updatedAt", "") > ago(**FOLLOWED):
                yes.add(d)
    for d in yes:
        at, key = last[d]
        if tid := lib_id(d, key):
            out[tid] = max(out.get(tid, at), at)
    for c in watchlist():
        if c.get("type") == "series":
            out.setdefault(c["id"], None)
    return out


def look_for_new():
    """What came out since, for which there is a source. Kept in state/new-episodes.json."""
    was, found = {s["id"]: s for s in read_json("new-episodes.json", [])}, []
    for tid, at in followed().items():
        try:
            m = box.catalog.meta(tid, "series")
            out = {(v["season"], v.get("episode") or v.get("number") or 0): v["released"] for v in m.get("videos", [])
                   if v.get("season") and (v.get("released") or "~") <= now()}
            eps = sorted(e for e in out if (e > at if at else out[e] > ago(**NEW)))
            fresh = lambda: eps and max(out[e] for e in eps) > ago(**NEW)
            for _ in range(2):                   # the newest may be out, and nobody shares it yet
                if not fresh() or list(eps[-1]) in was.get(tid, {}).get("eps", []) or box.catalog.sources(tid, *eps[-1], save=False)["sources"]:
                    break
                eps.pop()
            if fresh():
                found.append({**title_card(m), "id": tid, "type": "series", "eps": [list(e) for e in eps], "out": max(out[e] for e in eps)})
        except Exception as e:  # noqa: BLE001 — offline, or an answer of another kind: what was known of it stays
            event("new.failed", id=tid, error=f"{type(e).__name__}: {e}"[:200])
            found += [was[tid]] if tid in was else []
    found.sort(key=lambda s: s["out"], reverse=True)
    if found != list(was.values()):
        write_json("new-episodes.json", found)
        event("new.episodes", shows={s["name"]: len(s["eps"]) for s in found})


def new_episodes():
    """The same, without what was fetched or watched since."""
    found = read_json("new-episodes.json", [])
    at = followed() if found else {}
    left = [{**s, "eps": [e for e in s["eps"] if tuple(e) > (at[s["id"]] or (0, 0))]} for s in found if s["id"] in at]
    return [s for s in left if s["eps"]]


def new_text(s):
    first, last = (f"S{a}E{b:02d}" for a, b in (s["eps"][0], s["eps"][-1]))
    return f"New: {first}" if first == last else f"{len(s['eps'])} new: {first} – {last}"


def watch_new():
    """Background: soon after the start, then every 6 hours. Twice each time: the first look gets what the catalog said
    last time, and has it asked again (kept_json)."""
    time.sleep(90)
    while True:
        for _ in range(2):
            if online():
                look_for_new()
            time.sleep(60)
        time.sleep(6 * 3600)
