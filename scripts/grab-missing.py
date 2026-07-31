#!/usr/bin/env python3
"""Search Sonarr/Radarr for monitored items that have AIRED/RELEASED but still have no
file — the gap left by unreliable public-indexer RSS feeds (newly-aired episodes scroll off
the RSS before Sonarr's sync catches them). Run on a timer (see grab-missing.timer).

Safe + idempotent: only items already aired, within a recent window, not already in the
download queue. Capped per run so we never hammer indexers.
"""
import os, urllib.request, json, datetime, xml.etree.ElementTree as ET

WINDOW_DAYS = 21     # don't keep chasing very old missing items
MAX_PER_RUN = 60     # cap searches per run

ARR = os.path.expanduser("~/arr/config")

def apikey(app, env_var):
    """$SONARR_API_KEY / $RADARR_API_KEY, else read it out of the app's own config.xml."""
    return os.environ.get(env_var) or ET.parse(f"{ARR}/{app}/config.xml").getroot().findtext("ApiKey")

SONARR = (os.environ.get("SONARR_URL", "http://localhost:8989"), apikey("sonarr", "SONARR_API_KEY"))
RADARR = (os.environ.get("RADARR_URL", "http://localhost:7878"), apikey("radarr", "RADARR_API_KEY"))
now = datetime.datetime.now(datetime.timezone.utc)

def api(base, key, path, method="GET", body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(base + path, data=data, method=method,
        headers={"X-Api-Key": key, "Content-Type": "application/json"})
    raw = urllib.request.urlopen(req, timeout=30).read().decode()
    return json.loads(raw) if raw.strip() else None

def aired(dt_str):
    if not dt_str:
        return None
    try:
        return datetime.datetime.fromisoformat(dt_str.replace("Z", "+00:00"))
    except Exception:
        return None

# ---- Sonarr: recently-aired monitored episodes with no file ----
base, key = SONARR
in_queue = {r.get("episodeId") for r in (api(base, key, "/api/v3/queue?pageSize=500") or {}).get("records", [])}
ep_ids = []
for s in api(base, key, "/api/v3/series"):
    if not s.get("monitored"):
        continue
    for e in api(base, key, f"/api/v3/episode?seriesId={s['id']}"):
        if not e["monitored"] or e["hasFile"] or e["id"] in in_queue:
            continue
        ad = aired(e.get("airDateUtc"))
        if ad and ad <= now and (now - ad).days <= WINDOW_DAYS:
            ep_ids.append(e["id"])
ep_ids = ep_ids[:MAX_PER_RUN]
if ep_ids:
    api(base, key, "/api/v3/command", "POST", {"name": "EpisodeSearch", "episodeIds": ep_ids})
print(f"[{now:%Y-%m-%d %H:%M}] sonarr: searched {len(ep_ids)} missing aired episode(s)")

# ---- Radarr: released monitored movies with no file ----
base, key = RADARR
in_queue = {r.get("movieId") for r in (api(base, key, "/api/v3/queue?pageSize=500") or {}).get("records", [])}
mov_ids = [m["id"] for m in api(base, key, "/api/v3/movie")
           if m.get("monitored") and not m.get("hasFile") and m.get("isAvailable") and m["id"] not in in_queue]
mov_ids = mov_ids[:MAX_PER_RUN]
if mov_ids:
    api(base, key, "/api/v3/command", "POST", {"name": "MoviesSearch", "movieIds": mov_ids})
print(f"[{now:%Y-%m-%d %H:%M}] radarr: searched {len(mov_ids)} missing available movie(s)")
