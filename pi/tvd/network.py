"""Is there internet, over which Wi-Fi, and where the box listens."""
import json, re, socket, subprocess, threading, time
from fnmatch import fnmatch
from ipaddress import ip_address, ip_network

from .base import box, event, now, read_json, run, sudo, write_json


NET = {"ok": None}
# Ours on our own Wi-Fi (hotspot.py), where any name is us. Not a private address (10.…, 192.168.…): a phone whose check for
# the internet leads to one of those says "no internet" and never offers "Sign in to Wi-Fi" (Android's NetworkMonitor,
# hasPrivateIpAddress). This range is for documentation: nobody has it.
OWN_IP, OWN_NAME = "203.0.113.1", "tv.lan"


def online():
    for host in ("1.1.1.1", "9.9.9.9"):              # two operators: one being down isn't "offline"
        try:
            socket.create_connection((host, 443), timeout=4).close()
            return True
        except OSError:
            pass
    return False


def iwctl(*args, timeout=20):
    try:
        out = run("sudo", "-n", "iwctl", *args, timeout=timeout)
    except subprocess.TimeoutExpired:
        return ""
    out = re.sub(r"\x1b\[[0-9;]*90m\*+", "", out)      # grey stars are the bars a signal *lacks*
    return re.sub(r"\x1b\[[0-9;]*m", "", out)


def wifi_networks(in_range=True):
    """Networks in range, with which are saved (known) and which we're on; or just all the saved ones. Names come
    from iwd itself, never from this file."""
    known = set()
    for line in iwctl("known-networks", "list").splitlines():
        m = re.match(r"^\s*(.+?)\s{2,}(psk|open|8021x|wep)\b", line)
        if m:
            known.add(m[1].strip())
    if not in_range:
        return [{"name": n, "known": True} for n in known]
    seen = []
    for line in iwctl("station", "wlan0", "get-networks").splitlines():
        m = re.match(r"^\s*(>)?\s*(.+?)\s{2,}(psk|open|8021x|wep)\s+(\*+)", line)
        if m:
            name = m[2].strip()
            seen.append({"name": name, "current": bool(m[1]), "known": name in known, "signal": len(m[4]), "kind": m[3]})
    return seen


def wifi_wanted(name):
    """Not one that's only to be joined when somebody picks it (AutoConnect=false)."""
    return not re.search(r"AutoConnect\s+no\b", iwctl("known-networks", name, "show"), re.I)


def wifi_scan():
    """Look around; wifi_networks() knows what's there now."""
    iwctl("station", "wlan0", "scan")
    time.sleep(4)


def iwd_save(path, text):
    """A file of iwd's (it sees the change by itself)."""
    sudo("mkdir", "-p", "-m700", "/var/lib/iwd/ap")
    sudo("install", "-m600", "/dev/stdin", f"/var/lib/iwd/{path}", stdin=text)


def wifi_join(name, password=None, tries=3, told=lambda i: None):
    """Onto this network, True once we have an address there; told(i) before each try. A password that doesn't work
    leaves the one that was saved."""
    path, old = (name if re.fullmatch(r"[\w -]+", name, re.A) else "=" + name.encode().hex()) + ".psk", ""
    seen = lambda: any(n["name"] == name for n in wifi_networks())
    here = seen() or wifi_scan() or seen()       # fresh from our own Wi-Fi: nothing seen yet
    if password:
        old = sudo("cat", f"/var/lib/iwd/{path}").stdout
        escaped = re.sub(r"^ ", r"\\s", password.replace("\\", "\\\\"))
        # SendHostname: the router learns our name (tv.fritz.box). What else was set for this network stays
        rest = (re.sub(r"(?ms)^\[Security\]$.*?(?=^\[|\Z)", "", old).strip()
                or "[IPv4]\nSendHostname=true" + ("" if here else "\n\n[Settings]\nHidden=true"))
        iwd_save(path, f"{rest}\n\n[Security]\nPassphrase={escaped}\n")
        time.sleep(1)
    for i in range(1, tries + 1):
        told(i)
        if not here:                             # hidden, or only just there
            wifi_scan()
        iwctl("station", "wlan0", "connect", name, timeout=30)       # back when it's on, or has failed
        for _ in range(30):
            on, state = wifi_name(), wifi_state()
            if on == name and any(net.version == 4 for net in addresses(["wlan0"]).values()):
                return True
            if state == "disconnected":
                break
            time.sleep(0.5)
        time.sleep(0.5)
    if password:
        iwd_save(path, old) if old else iwctl("known-networks", name, "forget")
    return False


def wifi_failover():
    """The Wi-Fi we're on has no internet: try the other saved networks in range,
    strongest first, and stay on the first that has it. None do: back where we were."""
    if box.pc or box.hotspot and box.hotspot.stage:
        return False
    nets = wifi_networks()
    cur = next((n["name"] for n in nets if n["current"]), None)
    others = sorted((n for n in nets if n["known"] and not n["current"]), key=lambda n: -n["signal"])
    for n in others:
        iwctl("station", "wlan0", "connect", n["name"], timeout=30)
        for _ in range(10):                          # association + iwd's DHCP
            time.sleep(3)
            if online():
                event("net.switched", was=cur, now=n["name"], why="no internet for 2 minutes")
                return True
    if cur and others:
        iwctl("station", "wlan0", "connect", cur, timeout=30)
    event("net.no_internet_anywhere", current=cur, tried=[n["name"] for n in others])
    return False


def wifi_state():
    """connected, connecting, disconnected, …"""
    m = re.search(r"State\s+(\w+)", iwctl("station", "wlan0", "show"))
    return m and m[1]


def wifi_name():
    for line in iwctl("station", "wlan0", "show").splitlines():
        m = re.match(r"\s*Connected network\s+(.+?)\s*$", line)
        if m:
            return m[1]
    return None


def addresses(patterns):
    """{address: its network} of the interfaces that count (config `bind`: names, or addresses)."""
    found = {}
    for link in json.loads(run("ip", "-j", "addr") or "[]"):
        for a in link.get("addr_info", []):
            if "local" in a and any(p == a["local"] or fnmatch(link["ifname"], p) for p in patterns):
                # iwd gives an IPv6 address no network of its own (/128): a home's is always /64
                found[a["local"]] = ip_network(f"{a['local']}/{a['prefixlen'] if a['family'] == 'inet' else 64}", strict=False)
    return found


_mine = {}


def lets_in(conn, client, patterns):
    """Who may talk to us (there's no login): a device that came in on one of our own interfaces, from a home
    network. An IPv6 address is reachable from all of the internet: then from the same network only."""
    def plain(addr):
        ip = ip_address(addr.split("%")[0])
        return getattr(ip, "ipv4_mapped", None) or ip
    here, there = plain(conn.getsockname()[0]), plain(client[0])
    if here.is_loopback:
        return there.is_loopback
    if str(here) not in _mine:
        _mine.clear()
        _mine.update(addresses(patterns))
    return str(here) in _mine and (not there.is_global or there in _mine[str(here)])


moved = threading.Event()                            # another address: look at once whether there's internet


def watch_addresses(fn):
    """fn() now, and whenever an address of ours comes or goes: the kernel says so (rtnetlink)."""
    with socket.socket(socket.AF_NETLINK, socket.SOCK_RAW, socket.NETLINK_ROUTE) as s:
        s.bind((0, 0x10))                            # RTMGRP_IPV4_IFADDR
        while True:
            moved.set()
            fn()
            s.recv(65536)


def announce_address(patterns, port):
    """The phone page's address, for the menu and the black screen's QR code; over a film, a line when it changes:
    on the phone's hotspot there is no tv.local, so the number on screen is the way in."""
    lan = [a for a, net in addresses(patterns).items() if net.version == 4 and not net.is_loopback and a != OWN_IP]    # Wi-Fi before a VPN
    addr, wifi = f"http://{lan[0]}{port}" if lan else None, wifi_name() if lan else None
    news = addr != NET.get("addr")
    NET.update(addr=addr, wifi=wifi)
    if news:
        event("net.address", addresses=lan)
    if not lan or read_json("net.json", {}).get("addr") == addr:
        return                                       # same as last time: a restart, not a move
    if box.player.session.get("state") in ("playing", "paused") or box.apps and box.apps.active:
        box.player.say(f"Phone remote: {addr}" + (f"\nWi-Fi: {wifi}" if wifi else ""), 5000)
    write_json("net.json", {"addr": addr, "wifi": wifi, "at": now()})


def watch_internet():
    """Background: can the box reach the internet? (subtitles, catalogs, links need it)
    If the Wi-Fi we're on has had none for 2 minutes, move to another saved network
    that has (2026-10-10: the home router lost its internet and the box sat offline
    with a working network in range). iwd alone only moves when the signal goes."""
    down_since, retry_at = None, 0
    while True:
        moved.clear()
        NET["ok"] = online()
        t = time.time()
        if NET["ok"]:
            down_since = None
        else:
            down_since = down_since or t
            if t - down_since >= 120 and t >= retry_at:
                try:
                    NET["ok"] = wifi_failover()
                except Exception as e:  # noqa: BLE001 — the watcher must outlive a bad iwctl
                    event("net.error", error=f"{type(e).__name__}: {e}")
                down_since = None if NET["ok"] else down_since
                retry_at = time.time() + 600             # all failed: don't hop every 2 minutes
        moved.wait(60 if NET["ok"] else 30 if down_since and t - down_since > 30 else 3)
