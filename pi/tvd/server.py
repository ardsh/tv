"""HTTP, apart from what the TV can do with it: connections, routes, compression. The routes are in api.py."""
import hashlib, json, re, threading, zlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

IDLE = 30                          # seconds a connection may wait for its next request
SMALL = 1400                       # bytes: one network packet, not worth compressing
TEXT = ("text/", "application/json", "application/manifest+json", "image/svg+xml")
KINDS = {None: r"[^/]+", "rest": r".+", "hash": r"[0-9a-f]{40}", "relay": r"[0-9a-f]{20}", "piece": r"pl|seg|key|map"}
ROUTES = []                        # (method, compiled path, function)


def route(method, path):
    """`{name}` is one part of the path, `{name:rest}` all that's left. The function gets the request
    and those, and returns what to send: anything JSON, a Reply, or None when it has answered itself."""
    rx = re.compile("".join(f"(?P<{m[1]}>{KINDS[m[2]]})" if (m := re.fullmatch(r"\{(\w+)(?::(\w+))?\}", part)) else re.escape(part)
                            for part in re.split(r"(\{[^}]+\})", path)))

    def add(fn):
        ROUTES.append((method, rx, fn))
        return fn
    return add


class Reply:
    def __init__(self, data, ctype="application/json", code=200, cache="no-cache", headers=None):
        self.data = data if isinstance(data, bytes) else (json.dumps(data, ensure_ascii=False) + "\n").encode()
        self.ctype, self.code, self.cache, self.headers = ctype, code, cache, headers or {}


def problem(code, error):
    return Reply({"ok": False, "error": str(error)}, code=code)


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, sock, lets_in):
        super().__init__(sock.getsockname(), Request, bind_and_activate=False)
        self.socket.close()
        self.socket, self.lets_in = sock, lets_in

    def verify_request(self, conn, client):
        return self.lets_in(conn, client)


class Request(BaseHTTPRequestHandler):
    """One connection, many requests. Every answer says how long it is, or ends the connection."""
    server_version = "tvd/2"
    protocol_version = "HTTP/1.1"
    disable_nagle_algorithm = True           # else a short answer waits for the phone's last "got it" (40 ms)
    gzipped = {}                             # etag -> compressed, for the page itself

    def log_message(self, *a):
        pass

    def handle_one_request(self):
        self.connection.settimeout(IDLE)
        try:
            super().handle_one_request()
        except ConnectionResetError:         # a player that only wanted the first part
            self.close_connection = True

    def _handle(self):
        self.connection.settimeout(None)     # an answer takes as long as it takes: a paused film holds it
        self.begun = False
        u = urlparse(self.path)
        self.q = {k: v[0] for k, v in parse_qs(u.query).items()}
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""        # always read: what's left would be the next request
            reply = self._call(u.path, raw)
            if reply is not None:
                self.reply(reply if isinstance(reply, Reply) else Reply(reply))
        except (BrokenPipeError, ConnectionResetError, TimeoutError):
            self.close_connection = True     # the phone went away mid-answer

    def _call(self, path, raw):
        """The route's answer. Every error is a JSON answer too."""
        method = "GET" if self.command == "HEAD" else self.command
        try:
            if method != "GET" and not self._same_origin():
                return problem(403, "another website may not control the TV")
            plain = self.headers.get_content_type() == "text/plain" and raw[:1] != b"{"       # as a phone's share menu sends it
            self.body = {"text": raw.decode("utf-8", "replace")} if plain else json.loads(raw or b"{}")
            for m, rx, fn in ROUTES:
                if m == method and (hit := rx.fullmatch(path)):
                    return fn(self, **{k: unquote(v) for k, v in hit.groupdict().items()})
            return problem(404, "no such endpoint")
        except (BrokenPipeError, ConnectionResetError):
            raise
        except FileNotFoundError as e:
            err = problem(404, f"not found: {e}")
        except (ValueError, KeyError) as e:
            err = problem(400, e)
        except ConnectionError as e:
            err = problem(503, e)
        except Exception as e:  # noqa: BLE001
            err = problem(500, f"{type(e).__name__}: {e}")
        if self.begun:                       # too late for an error: an answer cut short is the only honest one
            self.close_connection = True
            return None
        return err

    def _same_origin(self):
        origin = self.headers.get("Origin")
        return not origin or urlparse(origin).netloc == self.headers.get("Host")

    def start(self, code, headers):
        self.begun = True
        self.send_response(code)
        for k, v in headers.items():
            self.send_header(k, str(v))
        self.end_headers()

    def reply(self, r):
        data, h = r.data, {"Content-Type": r.ctype, "Cache-Control": r.cache, **r.headers}
        if r.code == 200 and len(data) > SMALL:
            h["ETag"] = tag = f'"{hashlib.sha1(data).hexdigest()[:20]}"'
            if self.headers.get("If-None-Match") == tag:      # the phone has exactly this already
                return self.start(304, {"ETag": tag, "Cache-Control": r.cache})
            if r.ctype.startswith(TEXT) and "gzip" in self.headers.get("Accept-Encoding", ""):
                data = self._gzip(data, tag, keep=r.ctype.startswith("text/html"))
                h.update({"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
        h["Content-Length"] = len(data)
        self.start(r.code, h)
        if self.command != "HEAD":
            self.wfile.write(data)

    def _gzip(self, data, tag, keep):
        if tag in self.gzipped:
            return self.gzipped[tag]
        z = zlib.compressobj(5, wbits=31)
        out = z.compress(data) + z.flush()
        if keep:
            self.gzipped.clear()
            self.gzipped[tag] = out
        return out

    def endless(self, ctype):
        """An answer without an end (live news): it ends with the connection."""
        self.close_connection = True
        self.start(200, {"Content-Type": ctype, "Cache-Control": "no-store", "Connection": "close"})
        self.connection.settimeout(20)       # a phone that's gone doesn't keep its thread

    do_GET = do_HEAD = do_POST = do_DELETE = _handle


def serve(sock, lets_in=lambda conn, client: True):
    """Answers on a listening socket, in the background, whoever `lets_in` lets in."""
    srv = Server(sock, lets_in)
    threading.Thread(target=srv.serve_forever, daemon=True, name=f"http-{sock.getsockname()[1]}").start()
    return srv
