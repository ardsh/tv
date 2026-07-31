#!/usr/bin/env python3
"""Set ONE login — $AUTH_USER/$AUTH_PASS from .env — on every service that has its own auth.

- Sonarr/Radarr/Prowlarr: Forms auth, but 'disabled for local addresses' so the LAN
  and ZeroTier (10.x) never get nagged and API keys keep working. Creds apply when
  accessed remotely / once SSO (Authelia) fronts them.
- qBittorrent: WebUI username+password.
- Jellyfin: password for the 'ardeshir' user (printed steps if API key unknown).
Run again any time; it's idempotent.
"""
import os, urllib.request, urllib.parse, json, http.cookiejar
import xml.etree.ElementTree as ET

# Credentials come from the environment; `set -a; . .env; set +a` before running.
USER, PW = os.environ["AUTH_USER"], os.environ["AUTH_PASS"]
ARR = os.path.expanduser("~/arr/config")

def apikey(app):
    return ET.parse(f"{ARR}/{app}/config.xml").getroot().findtext("ApiKey")

def set_arr(app, port, ver):
    key = apikey(app)
    url = f"http://localhost:{port}/api/{ver}/config/host"
    host = json.load(urllib.request.urlopen(
        urllib.request.Request(url, headers={"X-Api-Key": key})))
    host.update(authenticationMethod="forms",
                authenticationRequired="disabledForLocalAddresses",
                username=USER, password=PW, passwordConfirmation=PW)
    urllib.request.urlopen(urllib.request.Request(
        url, data=json.dumps(host).encode(), method="PUT",
        headers={"X-Api-Key": key, "Content-Type": "application/json"}))
    print(f"  {app}: forms / {USER}:{PW} (disabled for local) — restart applies it")

def set_qbit():
    base = "http://localhost:8081"
    op = urllib.request.build_opener(
        urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
    for u, p in [(USER, PW), ("admin", PW), ("admin", "adminadmin")]:
        try:
            r = op.open(urllib.request.Request(base + "/api/v2/auth/login",
                data=urllib.parse.urlencode({"username": u, "password": p}).encode(),
                headers={"Referer": base}))
            if r.read().decode().strip() == "Ok.":
                break
        except Exception:
            pass
    op.open(urllib.request.Request(base + "/api/v2/app/setPreferences",
        data=urllib.parse.urlencode({"json": json.dumps(
            {"web_ui_username": USER, "web_ui_password": PW})}).encode(),
        headers={"Referer": base}))
    print(f"  qbittorrent: {USER}:{PW}")

print(f"Unifying auth -> {USER}:{PW}")
for app, port, ver in [("sonarr", 8989, "v3"), ("radarr", 7878, "v3"), ("prowlarr", 9696, "v1")]:
    try:
        set_arr(app, port, ver)
    except Exception as e:
        print(f"  {app}: FAILED — {e}")
try:
    set_qbit()
except Exception as e:
    print(f"  qbittorrent: FAILED — {e}")
print(f"  jellyfin: user '{USER}' — set its password in the Jellyfin UI to match")
print("  jellyseerr: signs in WITH the Jellyfin account (already unified)")
print("\nRestart the arr apps for the auth change to take effect:")
print("  docker restart sonarr radarr prowlarr")
