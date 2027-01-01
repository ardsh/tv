"""Pasted addresses: a video behind a web page, albums on file-sharing sites, and the relay that plays
streams which only answer their own page."""
import hashlib, html, json, os, re, shutil, subprocess, time
import urllib.error, urllib.parse, urllib.request
from urllib.parse import quote, unquote, urlparse

from .base import box, event, HERE, now, read_json, STATE, write_json
from .system import mem_available_mb


# A pasted link that isn't a video file and that yt-dlp can't read (2026-10-21: a streaming
# site's /watch page) is opened in headless Chromium (sniff.js) until it asks for its video
# stream; mpv then plays that through /relay/, which sends the page's Referer/Origin and
# peels off the fake image header some hosts wrap video pieces in. Nothing is decrypted:
# DRM-protected video just isn't found.
MEDIA_URL_RE = re.compile(r"(?i)\.(m3u8|mpd|mp4|m4v|mkv|webm|mov|ts|mp3|m4a)(\?|#|$)")
YTDL_HOSTS_RE = re.compile(r"(?i)^https?://([^/]*\.)?(youtube\.com|youtu\.be|twitch\.tv|vimeo\.com|dailymotion\.com|"
                           r"soundcloud\.com|archive\.org|reddit\.com|x\.com|twitter\.com|instagram\.com|tiktok\.com)/")


LINKS = {}                              # page url -> {"how": "direct"|"relay", "rid", "media", "at"}
RELAYS = {}                             # relay id -> {"headers": {...}, "page": url}
LINK_TTL = 3 * 3600                     # stream addresses expire: look again after this


def link_how(url):
    """What mpv should open for a pasted link, if already known (None = has to be found)."""
    if MEDIA_URL_RE.search(urlparse(url).path) or YTDL_HOSTS_RE.match(url):
        return url
    k = LINKS.get(url)
    if not k or time.time() - k["at"] > k.get("ttl", LINK_TTL):
        return None
    if k["how"] == "file":                # a whole file: mpv itself, with the page's Referer (it can seek)
        return k["media"]
    return url if k["how"] == "direct" else f"http://127.0.0.1:{box.port}/relay/{k['rid']}/pl/0.m3u8?u={quote(k['media'], safe='')}"


def find_link(url, before_browser=None):
    """Work out how to play a page (slow: seconds to a minute). yt-dlp first (a file-sharing
    site's page: the address in the page instead); else the browser."""
    site, _ = file_host(url)
    if site:
        try:
            found = page_media(url)
        except (OSError, ValueError, KeyError):
            found = None
        if found:
            LINKS[url] = {"how": "file", **found, "at": time.time()}
            event("link.found", page=url, media=found["media"][:200], host=urlparse(found["media"]).netloc, via="page")
            return
    try:
        if site:
            raise OSError("yt-dlp doesn't know it")
        r = subprocess.run([shutil.which("yt-dlp") or "/usr/local/bin/yt-dlp", "--simulate", "--quiet", "--no-warnings", "--no-playlist",
                            "--socket-timeout", "10", url], capture_output=True, text=True, timeout=40)
        if r.returncode == 0:
            LINKS[url] = {"how": "direct", "at": time.time()}
            return
    except (OSError, subprocess.TimeoutExpired):
        pass
    if before_browser:
        before_browser()
    if mem_available_mb() < SNIFF_MIN_MB:
        raise LookupError("not enough free memory for the browser right now — stop what's playing and try again")
    env = {**os.environ, "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{os.getuid()}/bus",
           "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}"}
    # Its own scope with a hard cap and no swap (2026-10-21: an uncapped run filled RAM and
    # zram and took the box down); sniff.js keeps Chromium inside it. tvd also watches the
    # whole board's free memory and stops the scope before the board itself runs short.
    unit = f"tv-sniff-{os.getpid()}-{int(time.time())}"
    cmd = ["systemd-run", "--user", "--scope", "--quiet", f"--unit={unit}", "--collect",
           "-p", f"MemoryMax={SNIFF_CAP_MB}M", "-p", "MemorySwapMax=0", "-p", "CPUWeight=20",
           "/usr/local/bin/deno", "run", "-A", "--quiet", os.path.join(HERE, "sniff.js"), url, "45"]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env)
    t0, killed = time.time(), None
    while proc.poll() is None:
        time.sleep(0.5)
        low = mem_available_mb() < SNIFF_ABORT_MB
        if low or time.time() - t0 > 100:
            killed = "the board ran low on memory" if low else "the page took too long"
            subprocess.run(["systemctl", "--user", "kill", "-s", "KILL", f"{unit}.scope"], env=env, capture_output=True, timeout=10)
            proc.kill()
            break
    out, err = proc.communicate(timeout=10)
    shutil.rmtree(f"{STATE}/sniff", ignore_errors=True)     # its scratch, also after a kill
    if killed:
        event("link.aborted", page=url, why=killed, mem_mb=mem_available_mb())
        raise LookupError(f"stopped looking: {killed}")
    lines = [ln for ln in out.splitlines() if ln.startswith("{")]
    found = json.loads(lines[-1]) if lines else {"error": (err or "the browser failed").strip()[-200:]}
    if found.get("error"):
        raise LookupError(found["error"])
    if not re.search(r"(?i)\.(m3u8|mpd)(\?|#|$)", found["media"]):    # a whole file: the relay holds pieces, not films
        LINKS[url] = {"how": "file", "media": found["media"], "headers": found.get("headers") or {}, "at": time.time(),
                      **({"ttl": 3600} if site else {})}    # file hosts sign their addresses for a while (bunkr: ~2 h)
        event("link.found", page=url, media=found["media"][:200], host=urlparse(found["media"]).netloc)
        return
    rid = hashlib.sha1(f"{url}{time.time()}{os.urandom(8)}".encode()).hexdigest()[:20]
    RELAYS[rid] = {"headers": found.get("headers") or {}, "page": url}
    LINKS[url] = {"how": "relay", "rid": rid, "media": found["media"], "at": time.time()}
    event("link.found", page=url, media=found["media"][:200], host=urlparse(found["media"]).netloc)


# A streaming site's page needs ~450-550 MB in Chromium (measured 2026-10-21): the browser gets
# a hard cap (no swap), needs this much free to start, and is killed if the board runs low.
SNIFF_CAP_MB, SNIFF_MIN_MB, SNIFF_ABORT_MB = 480, 380, 150


def relay_fetch(rid, url):
    """GET url as the page did (its Referer/Origin/User-Agent). -> (bytes, content type)."""
    rel = RELAYS.get(rid)
    if not rel or not re.match(r"https?://", url):
        raise FileNotFoundError("unknown relay")
    hdrs = {"User-Agent": "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36",
            **rel["headers"]}
    req = urllib.request.Request(url, headers=hdrs)
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read(64 << 20), r.headers.get("Content-Type") or ""


def relay_playlist(rid, base, text):
    """Point every address in an HLS playlist back through the relay."""
    fmp4 = "#EXT-X-MAP" in text
    out, n, nxt_is_pl = [], 0, False

    def via(uri, kind):
        nonlocal n
        n += 1
        absu = urllib.parse.urljoin(base, uri.strip())
        ext = {"pl": "m3u8", "seg": "m4s" if fmp4 else "ts", "key": "key", "map": "mp4"}[kind]
        return f"/relay/{rid}/{kind}/{n}.{ext}?u={quote(absu, safe='')}"
    for line in text.splitlines():
        if line.startswith("#"):
            nxt_is_pl = nxt_is_pl or line.startswith("#EXT-X-STREAM-INF")
            kind = "key" if line.startswith(("#EXT-X-KEY", "#EXT-X-SESSION-KEY")) else "map" if line.startswith("#EXT-X-MAP") \
                else "pl" if line.startswith(("#EXT-X-MEDIA", "#EXT-X-I-FRAME-STREAM-INF")) else None
            if kind:
                line = re.sub(r'URI="([^"]+)"', lambda m: f'URI="{via(m[1], kind)}"', line)
            out.append(line)
        elif line.strip():
            out.append(via(line, "pl" if nxt_is_pl or ".m3u8" in line else "seg"))
            nxt_is_pl = False
        else:
            out.append(line)
    return "\n".join(out) + "\n"


def undisguise(data):
    """Video pieces some hosts dress up as images: a tiny PNG/JPEG/GIF header glued in front
    of the real MPEG-TS (or fMP4). Cut everything before the video starts."""
    if data[:1] == b"\x47" or data[4:8] in (b"ftyp", b"moof", b"styp", b"sidx"):
        return data
    head = data[: 1 << 16]
    for off in range(len(head)):
        if head[off] == 0x47 and all(off + 188 * k < len(data) and data[off + 188 * k] == 0x47 for k in range(1, 6)):
            return data[off:]
    for start in (b"ftyp", b"styp", b"moof"):
        i = head.find(start)
        if i >= 4:
            return data[i - 4:]
    return data


# File-sharing sites (2026-10-23: bunkr, filester): a file's page names one file, an album's
# page lists file pages. An album plays as a playlist of its videos (ALBUMS, kept in
# state/albums.json so a resumed one still knows what's next); a file's address is read
# from its page when it's there (cheap), else the browser finds it like any page's video.
FILE_HOSTS = {   # name: (host, a file page's path, a link to one in a page)
    # NAME_BEFORE: the site writes a file's name and picture before its link (bunkr: the
    # link closes each item's box, 2026-10-23 — after it comes the next file's name)
    "bunkr": (re.compile(r"(?i)^https?://([^/]*\.)?bunkr+[a-z0-9-]*\.[a-z]{2,}/"), re.compile(r"^/(f|v)/[^/]+/?$"),
              re.compile(r'href="((?:https?://[^"/]+)?/(?:f|v)/[\w.-]+)"')),     # not the page script's '/f/' + file.slug
    # filester (.me, .gg): /d/<slug> a file, /f/<id> a folder — read by filester_folder (2026-11-21)
    "filester": (re.compile(r"(?i)^https?://([^/]*\.)?filester\.[a-z]{2,}/"), re.compile(r"^/d/[^/]+/?$"),
                 re.compile(r"""(?:href="|location\.href=')((?:https?://[^"'/]+)?/d/[\w.-]+)""")),
}
NAME_BEFORE = {"bunkr"}
VIDEO_EXTS = ("mp4", "mkv", "webm", "mov", "m4v", "avi", "ts", "wmv", "flv", "mpg", "mpeg", "3gp")
NAME_RE = re.compile(r">\s*([^<>]{1,200}?\.([A-Za-z0-9]{2,4}))\s*<")
BROWSER_UA = "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140 Safari/537.36"
ALBUMS = None                           # album page -> {"at", "items": [{"url", "name", "thumb"}], "title", "v"}
ALBUM_V = 3                             # how album_files reads a page; an album saved by an older one is read again


def file_host(url):
    """(site, is a single file's page) for a file-sharing site's link, else (None, False)."""
    if MEDIA_URL_RE.search(urlparse(url).path):
        return None, False                  # the video file itself, not a page
    for site, (host, file_path, _) in FILE_HOSTS.items():
        if host.match(url):
            return site, bool(file_path.match(urlparse(url).path))
    return None, False


BUNKR_MIRROR = "bunkr.cr"                # same paths on every bunkr domain; bunkrr.su's certificate


                                         # chain is incomplete (2026-10-23), which browsers repair and Python doesn't


def fetch_page(url):
    req = urllib.request.Request(url, headers={"User-Agent": BROWSER_UA, "Accept": "text/html,*/*"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read(4 << 20).decode("utf-8", "replace"), r.geturl()
    except urllib.error.URLError as e:
        u = urlparse(url)
        if file_host(url)[0] != "bunkr" or u.netloc == BUNKR_MIRROR or "CERTIFICATE" not in str(e):
            raise
        return fetch_page(u._replace(netloc=BUNKR_MIRROR).geturl())


def filester_folder(url):
    """A filester folder (/f/<id>; 2026-11-21 its links had become this, and "no videos in it"):
    each file is a <div class="file-item" data-type="videos" data-name="…" onclick="…'/d/<slug>'">
    with a /t/ thumbnail — no links. Long folders come in pages: its own "Load all" button
    (data-total) fetches ?page=2…N, and so do we (at most 40)."""
    page, final = fetch_page(url)
    m = re.search(r'id="loadAllPagesBtn"[^>]*?data-total="(\d+)"', page) or re.search(r'data-total="(\d+)"[^>]*?id="loadAllPagesBtn"', page)
    pages = [page] + [fetch_page(f"{final.split('?')[0]}?page={n}")[0] for n in range(2, min(int(m[1]) if m else 1, 40) + 1)]
    out, seen = [], set()
    for p in pages:
        for chunk in p.split('<div class="file-item"')[1:]:
            d = re.search(r"location\.href='(/d/[\w.-]+)'", chunk)
            if not d:
                continue
            u = urllib.parse.urljoin(final, d[1])
            name = re.search(r'data-name="([^"]*)"', chunk)
            name = html.unescape(name[1]).strip() if name else d[1].rsplit("/", 1)[-1]
            kind = re.search(r'data-type="([^"]*)"', chunk)
            ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
            if u in seen or (kind[1] != "videos" if kind else ext and ext not in VIDEO_EXTS):
                continue
            seen.add(u)
            img = re.search(r'<img\b[^>]*?\ssrc="([^"]+)"', chunk)
            out.append({"url": u, "name": name, "thumb": urllib.parse.urljoin(final, html.unescape(img[1])) if img else None})
    t = re.search(r'<meta\b[^>]*property="og:title"[^>]*content="([^"]+)"', page) or re.search(r"<title>([^<]+)</title>", page)
    title = re.sub(r"\s*[|·–-]\s*Filester\b.*$", "", html.unescape(t[1]).strip(), flags=re.I) if t else ""
    return out, title or urlparse(final).path.rstrip("/").rsplit("/", 1)[-1]


def album_files(url):
    """The videos an album page lists, in its order: [{"url", "name", "thumb"}], and the album's
    title. A file whose name says it's a picture or an archive is left out; one without a name is kept."""
    site, _ = file_host(url)
    if site == "filester":
        return filester_folder(url)
    page, final = fetch_page(url)
    links = list(FILE_HOSTS[site][2].finditer(page))
    out, seen = [], set()
    for i, m in enumerate(links):
        u = urllib.parse.urljoin(final, html.unescape(m[1]))
        if u in seen:
            continue
        seen.add(u)
        if site in NAME_BEFORE:                 # from the last link (or 3000 chars) up to this one; the nearest wins
            chunk = page[max(links[i - 1].end() if i else 0, m.start() - 3000): m.start()]
            n = ([None] + list(NAME_RE.finditer(chunk)))[-1]
            img = ([None] + list(re.finditer(r'<img\b[^>]*?\ssrc="(https?://[^"]+)"', chunk)))[-1]
        else:
            chunk = page[m.end(): links[i + 1].start() if i + 1 < len(links) else m.end() + 3000]
            n = NAME_RE.search(chunk)
            img = re.search(r'<img\b[^>]*?\ssrc="(https?://[^"]+)"', chunk)
        if n and n[2].lower() not in VIDEO_EXTS:
            continue
        out.append({"url": u, "name": html.unescape(n[1]).strip() if n else urlparse(u).path.rstrip("/").rsplit("/", 1)[-1],
                    "thumb": html.unescape(img[1]) if img else None})
    t = re.search(r'<meta\b[^>]*property="og:title"[^>]*content="([^"]+)"', page) or re.search(r"<title>([^<]+)</title>", page)
    title = re.sub(r"\s*[|·–-]\s*(Bunkr|Filester)\b.*$", "", html.unescape(t[1]).strip(), flags=re.I) if t else ""
    return out, title or urlparse(final).path.rstrip("/").rsplit("/", 1)[-1]


def albums():
    global ALBUMS
    if ALBUMS is None:
        ALBUMS = read_json("albums.json", {})
    return ALBUMS


def remember_album(url, items, title=None, at=None):
    a = albums()
    a[url] = {"at": at or now(), "items": items, "title": title or (a.get(url) or {}).get("title"), "v": ALBUM_V}
    for old in sorted(a, key=lambda k: a[k]["at"])[:-30]:      # the last 30 albums
        a.pop(old)
    write_json("albums.json", a)


def album_url_of(url):
    """The album page a file page was played from (the newest that lists it), else None."""
    for page, al in sorted(albums().items(), key=lambda kv: kv[1]["at"], reverse=True):
        if any(it["url"] == url for it in al["items"]):
            return page
    return None


def album_of(url):
    """The album (its items) a file page was played from, else []."""
    page = album_url_of(url)
    return albums()[page]["items"] if page else []


def filester_media(url):
    """filester's own player asks POST /v2/api/public/view {file_slug} for a 30-minute token,
    then plays <server>/v2/<file>?token=… (file_dl.js, 2026-10-23); so do we."""
    u = urlparse(url)
    slug = u.path.rstrip("/").rsplit("/", 1)[-1]
    req = urllib.request.Request(f"{u.scheme}://{u.netloc}/v2/api/public/view", data=json.dumps({"file_slug": slug}).encode(),
                                 headers={"User-Agent": BROWSER_UA, "Content-Type": "application/json", "Referer": url})
    with urllib.request.urlopen(req, timeout=20) as r:
        d = json.load(r)
    if not d.get("token") or not d.get("file"):
        return None
    base = d.get("server") or "https://cn1.filester.me"
    return {"media": f"{base}/v2/{d['file']}?token={quote(d['token'], safe='')}",
            "headers": {"Referer": url, "User-Agent": BROWSER_UA}, "ttl": max(60, (d.get("expires_in") or 1800) - 120)}


def bunkr_media(url):
    """bunkr's file page names its video (`var jsCDN = "…/storage/media/<uuid>.mp4"`) and the
    signing service (`var signUrl`); its own player asks signUrl?path=<path> for {token, ex}
    and adds both to the address (2026-10-23). Two small requests: no browser (~260 MB, 14 s)."""
    page, final = fetch_page(url)
    v = {k: json.loads(f'"{m}"') for k, m in re.findall(r'var\s+(jsCDN|signUrl|jsType)\s*=\s*"((?:[^"\\]|\\.)*)"', page)}
    if not v.get("jsCDN") or not v.get("jsType", "video/").startswith("video/"):
        return None
    media = urlparse(v["jsCDN"])
    hdrs = {"User-Agent": BROWSER_UA, "Referer": final}
    if v.get("signUrl"):
        req = urllib.request.Request(f"{v['signUrl']}?path={quote(unquote(media.path), safe='')}", headers=hdrs)
        with urllib.request.urlopen(req, timeout=20) as r:
            d = json.load(r)
        q = urllib.parse.parse_qs(media.query)
        q.update(token=[str(d["token"])], ex=[str(d["ex"])])
        media = media._replace(query=urllib.parse.urlencode(q, doseq=True))
        ttl = max(60, min(3600, int(d["ex"]) - int(time.time()) - 300))
    else:
        ttl = 3600
    return {"media": media.geturl(), "headers": {"Referer": final, "User-Agent": BROWSER_UA}, "ttl": ttl}


def page_media(url):
    """A file page's video address, if the page itself says it (a <video>/<source>, og:video,
    or a link to a video file), checked by asking the host for its first byte."""
    site = file_host(url)[0]
    if site == "filester":
        return filester_media(url)
    if site == "bunkr":
        found = bunkr_media(url)
        if found:
            return found
    page, final = fetch_page(url)
    found = re.findall(r'<(?:video|source)\b[^>]*?\ssrc="([^"]+)"', page)
    for tag in re.findall(r"<meta\b[^>]*>", page):
        if re.search(r'(?:property|name)="og:video(?::url|:secure_url)?"', tag):
            found += re.findall(r'content="([^"]+)"', tag)
    found += [m[0] for m in re.finditer(r'["\'](https?://[^"\'\s<>]+?\.(?:%s)(?:\?[^"\'\s<>]*)?)["\']' % "|".join(VIDEO_EXTS), page)]
    for u in dict.fromkeys(urllib.parse.urljoin(final, html.unescape(x)) for x in found):
        if not u.startswith("http"):
            continue
        req = urllib.request.Request(u, headers={"User-Agent": BROWSER_UA, "Referer": final, "Range": "bytes=0-0"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                ctype = r.headers.get("Content-Type") or ""
                if ctype.startswith("video/") or (ctype.startswith(("application/octet-stream", "binary/"))
                                                  and urlparse(r.geturl()).path.lower().endswith(VIDEO_EXTS)):
                    return {"media": r.geturl(), "headers": {"Referer": final, "User-Agent": BROWSER_UA}}
        except (OSError, ValueError):
            continue
    return None
