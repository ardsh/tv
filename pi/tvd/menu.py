"""The menu on the TV, for the remote: drawn by mpv over the black screen or the film."""
import os, re, threading, time

from .base import box, event, live, read_json, ROOT
from .text import ass_text, ep_code, fmt_size, fmt_time, LANG_NAMES, natural
from .network import NET, online, wifi_join, wifi_name, wifi_networks, wifi_scan
from .system import health, power
from .disks import disk_of
from .library import item_name, library_groups, playlist, show_dir
from .titles import lib_id
from .subs import find_subs, install_sub
from .later import new_episodes, new_text, remember, watchlist
from .files import delete_item, free_up, spare
from .sound import audio_outputs, bluetooth_devices, bt_connect, set_output, sink_volume
from .qr import draw
from .posters import cached_shelves, fetch_shelves, poster_file, POSTER_H, POSTER_Q, POSTER_W, SHELF_FRESH


KEYBOARDS = {
    "abc": ["abcdefghij", "klmnopqrst", "uvwxyz.-_@"],
    "ABC": ["ABCDEFGHIJ", "KLMNOPQRST", "UVWXYZ.-_@"],
    "#+=": ["1234567890", "!#$%&*()+=", "?/\\:;'\",<>", "[]{}^~|`"],
}
KB_CONTROLS = ["Shift", "#+=", "Space", "Delete", "Done"]
KB_COLS = 10                                    # one grid: a letter is 1 column, a control 2
# The remote's media keys on every keyboard (2026-10-29, asked: deleting meant Back or a trip to
# the bottom row): ⏪ delete (held: on), ⏩ space, ■ clear, ▶/⏸ Done. Back always leaves.
KB_MEDIA = ("rewind", "fastforward", "stop", "play", "pause")


def kb_rows(kb):
    """The keyboard as rows of (key, first column, span) on the shared 10-column grid."""
    rows = [[(ch, c, 1) for c, ch in enumerate(r)] for r in KEYBOARDS[kb]]
    return rows + [[(k, 2 * c, 2) for c, k in enumerate(KB_CONTROLS)]]


def kb_at(row, col):
    """The key in row covering grid column col (a short row: its last key)."""
    return next((k for k in row if k[1] <= col < k[1] + k[2]), row[-1])


def cont_right(c):
    """A Continue Watching row's right side: where you are, or that it's the next one."""
    if c.get("next"):
        return "next episode"
    return fmt_time(c["position"]) + (f" / {fmt_time(c['duration'])}" if c.get("duration") else "")


class Screen:
    """One menu page: a list of items (label, right-hand text, action) or a keyboard."""

    def __init__(self, title, items=None, hint=None, note=None, kind="list", on_text=None, text="", secret=False):
        self.title, self.items, self.hint, self.note = title, items or [], hint, note
        self.kind, self.on_text, self.text, self.secret = kind, on_text, text, secret
        self.sel, self.top = 0, 0
        self.kb, self.row, self.col = "abc", 0, 0
        self.suggest, self.results, self.rsel, self.in_results, self.gen = None, None, 0, False, 0
        self.done_label = "Done"
        self.on_lr = None                       # left/right do this instead of paging
        self.on_stop = None                     # ■ does this here (else it stops the film)
        self.private = False                    # a password: the phones don't show it
        self.rebuild = None                     # fn() redrawing this page after a change under it


def item(label, action=None, right="", header=False, more=None):
    """A menu row. more: what holding OK on it opens (its options page)."""
    return {"label": label, "action": action, "right": right, "header": header, "more": more}


class TvMenu:
    ROWS = 11                                   # list rows on screen
    IDLE_CLOSE = 180                            # seconds without a key

    def __init__(self, player, cec):
        self.player, self.cec = player, cec
        self.stack = []
        self.lock = threading.RLock()
        self.last_key = 0
        self.told = None                        # what the phones know of typing()
        threading.Thread(target=self._idle, daemon=True, name="menu-idle").start()

    @property
    def is_open(self):
        return bool(self.stack)

    # -- drawing
    def typing(self):
        """What the TV asks a person to type now, for a phone that wants to do it; None: nothing."""
        s = self.stack[-1] if self.stack else None
        return {"title": s.title, "text": "" if s.private else s.text, "private": s.private} if s and s.kind == "keyboard" else None

    def type(self, text, done=False):
        """From a phone: what the keyboard holds now; done presses its last key."""
        with self.lock:
            s = self.stack[-1] if self.stack else None
            if not s or s.kind != "keyboard":
                raise ValueError("the TV asks for no text now")
            self.last_key = time.time()
            if text != s.text:
                s.text = text
                self._typed(s)
            self._draw()
            if done:
                s.on_text(s.text)

    def _draw(self):
        if self.typing() != self.told:          # the phones show it
            self.told = self.typing()
            live.changed()
        if not self.stack or self.stack[-1].kind != "posters":
            self._show_posters({})                  # images only belong to the poster screen
        if not self.stack:
            return self._overlay("none", "")
        s = self.stack[-1]
        if s.kind == "posters":
            return self._draw_posters(s)
        x0, x1, y0, y1 = (110, 1810, 90, 990) if s.kind == "keyboard" and s.suggest else (300, 1620, 110, 970)
        ev = [f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H101010&\\1a&H18&\\p1}}m {x0} {y0} l {x1} {y0} {x1} {y1} {x0} {y1}{{\\p0}}",
              f"{{\\an7\\pos({x0 + 40},{y0 + 26})\\fs54\\b1\\bord0\\shad0\\1c&HFFFFFF&}}{ass_text(s.title)}"]
        y = y0 + 110
        if s.note:
            for line in s.note.split("\n"):
                ev.append(f"{{\\an7\\pos({x0 + 40},{y})\\fs32\\bord0\\shad0\\1c&HB0B0B0&}}{ass_text(line)}")
                y += 44
            y += 10
        if s.kind == "keyboard":
            ev += self._draw_keyboard(s, x0, y)
        elif not s.items:
            ev.append(f"{{\\an7\\pos({x0 + 40},{y})\\fs38\\bord0\\shad0\\1c&H909090&}}{ass_text(s.hint or 'Loading…')}")
        else:
            rows = max(3, self.ROWS - (y - (y0 + 110)) // 62)
            s.top = min(max(s.top, s.sel - rows + 1), s.sel)
            for i, it in enumerate(s.items[s.top:s.top + rows], s.top):
                if i == s.sel:
                    ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&HD07A2A&\\p1}}m {x0 + 24} {y - 6} l {x1 - 24} {y - 6} {x1 - 24} {y + 50} {x0 + 24} {y + 50}{{\\p0}}")
                col = "&H3DA3E8&" if it.get("header") else "&HFFFFFF&" if it.get("action") else "&H909090&"
                ev.append(f"{{\\an7\\pos({x0 + 44},{y})\\fs38\\bord0\\shad0\\1c{col}}}{ass_text(it['label'][:62])}")
                if it.get("right"):
                    ev.append(f"{{\\an9\\pos({x1 - 44},{y + 2})\\fs32\\bord0\\shad0\\1c&HD8D8D8&}}{ass_text(it['right'])}")
                y += 62
            if len(s.items) > rows:
                ev.append(f"{{\\an9\\pos({x1 - 40},{y0 + 36})\\fs30\\bord0\\shad0\\1c&H909090&}}{s.sel + 1} / {len(s.items)}")
        hint = ("OK play   ·   Back go back" if s.on_stop else "OK play   ·   ■ Stop for more (Delete…)   ·   Back go back")
        hint = (hint if any(it.get("more") for it in s.items)
                else "OK select   ·   Back go back   ·   5 close") if s.kind == "list" else \
            f"◀◀ delete   ·   ▶▶ space   ·   ■ clear   ·   ▶ {(s.done_label or 'Done').lower()}   ·   Back leaves" \
            + ("   ·   → off the right edge: results" if s.suggest else "")
        ev.append(f"{{\\an1\\pos({x0 + 40},{y1 - 24})\\fs28\\bord0\\shad0\\1c&H909090&}}{hint}")
        self._overlay("ass-events", "\n".join(ev))

    def _draw_keyboard(self, s, x0, y):
        shown = "•" * len(s.text) if s.secret else s.text
        kx0, cw, gap, kh = x0 + 50, 100, 10, 78         # a grid column: 100 px + 10 px gap
        width = KB_COLS * (cw + gap) - gap
        ev = [f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H303030&\\p1}}m {kx0} {y - 6} l {kx0 + width} {y - 6} {kx0 + width} {y + 60} {kx0} {y + 60}{{\\p0}}",
              f"{{\\an7\\pos({kx0 + 16},{y})\\fs44\\bord0\\shad0\\1c&HFFFFFF&}}{ass_text(shown[-44:])}_"]
        y += 96
        top = y
        rows = kb_rows(s.kb)
        cur = kb_at(rows[min(s.row, len(rows) - 1)], s.col)
        for r, row in enumerate(rows):
            ctl = r == len(rows) - 1
            for key in row:
                k, c, span = key
                kx, w = kx0 + c * (cw + gap), span * cw + (span - 1) * gap
                on = not s.in_results and r == s.row and key == cur
                ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c{'&HD07A2A&' if on else '&H4A4A4A&' if ctl else '&H383838&'}\\p1}}"
                          f"m {kx} {y} l {kx + w} {y} {kx + w} {y + kh} {kx} {y + kh}{{\\p0}}")
                label = {"Shift": "abc" if s.kb == "ABC" else "ABC", "#+=": "abc" if s.kb == "#+=" else "#+=",
                         "Delete": "⌫ Delete", "Done": s.done_label}.get(k, k) if ctl else k
                ev.append(f"{{\\an5\\pos({kx + w // 2},{y + kh // 2})\\fs{34 if ctl else 44}\\bord0\\shad0\\1c&HFFFFFF&}}{ass_text(label)}")
            y += kh + 12
        if NET.get("addr"):                             # or on a phone: the page opens with this text field
            mid, qy = (1410, 800) if s.suggest else (1770, 420)
            ev.append(draw("", ((f"{NET['addr']}/?type", mid),), None, 150, qy))
            words = [(4, mid + 120, qy + 75, "Or type on your phone")] if s.suggest else [(8, mid, qy + 190, "Or type on"), (8, mid, qy + 232, "your phone")]
            ev += [f"{{\\an{an}\\pos({x},{wy})\\fs34\\bord0\\shad0\\1c&HB0B0B0&}}{w}" for an, x, wy, w in words]
        if s.suggest:                                   # live results, right of the keyboard
            rx, rw = kx0 + width + 40, 1810 - 40 - (kx0 + width + 40)
            ev.append(f"{{\\an7\\pos({rx},{top - 96})\\fs30\\bord0\\shad0\\1c&H909090&}}Results")
            if s.results is None:
                msg = "Type a few letters" if len(s.text.strip()) < 2 else "Searching…"
                ev.append(f"{{\\an7\\pos({rx},{top})\\fs34\\bord0\\shad0\\1c&H909090&}}{msg}")
            elif not s.results:
                ev.append(f"{{\\an7\\pos({rx},{top})\\fs34\\bord0\\shad0\\1c&H909090&}}Nothing found yet")
            for i, res in enumerate((s.results or [])[:7]):
                ry = top + i * 64
                if s.in_results and i == s.rsel:
                    ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&HD07A2A&\\p1}}m {rx - 12} {ry - 6} l {rx + rw} {ry - 6} {rx + rw} {ry + 54} {rx - 12} {ry + 54}{{\\p0}}")
                ev.append(f"{{\\an7\\pos({rx},{ry})\\fs34\\bord0\\shad0\\1c&HFFFFFF&}}{ass_text(res['label'][:24])}")
                if res.get("right"):
                    ev.append(f"{{\\an9\\pos({rx + rw - 8},{ry + 4})\\fs26\\bord0\\shad0\\1c&HB0B0B0&}}{ass_text(res['right'])}")
        return ev

    # -- poster rows (Browse): 3 rows of 10 on screen, ▲▼ rows, ◀▶ along a row, OK opens
    P_COLS, P_ROWS, P_X0, P_Y0, P_STEP, P_ROW_H = 7, 2, 54, 160, 262, 422

    def _show_posters(self, want):
        """want: {overlay id: (file, x, y)}. Sends only what changed."""
        shown = getattr(self, "shown_posters", {})
        try:
            for oid in [o for o in shown if o not in want]:
                self.player.mpv.cmd("overlay-remove", oid)
            for oid, spec in want.items():
                if shown.get(oid) != spec:
                    f, x, y = spec
                    self.player.mpv.cmd("overlay-add", oid, x, y, f, 0, "bgra", POSTER_W, POSTER_H, POSTER_W * 4)
        except Exception:  # noqa: BLE001 — mpv restarting: the next draw puts them back
            want = {}
        self.shown_posters = dict(want)

    def _draw_posters(self, s):
        x0, x1, y0, y1 = 20, 1900, 30, 1050      # nearly full width: 7 posters a row (2026-10-23)
        ev = [f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H101010&\\1a&H10&\\p1}}m {x0} {y0} l {x1} {y0} {x1} {y1} {x0} {y1}{{\\p0}}",
              f"{{\\an7\\pos({self.P_X0},{y0 + 22})\\fs46\\b1\\bord0\\shad0\\1c&HFFFFFF&}}{ass_text(s.title)}"]
        want = {}
        if not s.rows:
            ev.append(f"{{\\an7\\pos({self.P_X0},{self.P_Y0})\\fs38\\bord0\\shad0\\1c&H909090&}}{ass_text(s.hint or 'Nothing here')}")
        else:
            card = s.rows[s.pr]["cards"][s.pc]
            bits = [str(card.get("year") or "")[:9], "Series" if card.get("type") == "series" else "Film",
                    f"★ {card['rating']}" if card.get("rating") else ""]
            ev.append(f"{{\\an7\\pos({self.P_X0},{y0 + 82})\\fs34\\bord0\\shad0\\1c&HFFFFFF&}}{ass_text((card.get('name') or '')[:60])}"
                      f"{{\\1c&HB0B0B0&}}   {ass_text('  ·  '.join(b for b in bits if b))}")
            urls = []
            for vi, ri in enumerate(range(s.ptop, min(len(s.rows), s.ptop + self.P_ROWS))):
                row = s.rows[ri]
                ry = self.P_Y0 + vi * self.P_ROW_H
                ev.append(f"{{\\an7\\pos({self.P_X0},{ry})\\fs30\\b1\\bord0\\shad0\\1c{'&H3DA3E8&' if ri == s.pr else '&HD0D0D0&'}}}"
                          f"{ass_text(row['name'])}{{\\b0\\1c&H909090&}}  ·  {len(row['cards'])}")
                py = ry + 42
                for vj, ci in enumerate(range(row["off"], min(len(row["cards"]), row["off"] + self.P_COLS))):
                    c = row["cards"][ci]
                    px = self.P_X0 + vj * self.P_STEP
                    if ri == s.pr and ci == s.pc:          # a frame around the chosen one (outside the image)
                        b, t = 7, 5
                        for (ax, ay, bx, by) in ((px - b, py - b, px + POSTER_W + b, py - b + t), (px - b, py + POSTER_H + b - t, px + POSTER_W + b, py + POSTER_H + b),
                                                 (px - b, py - b, px - b + t, py + POSTER_H + b), (px + POSTER_W + b - t, py - b, px + POSTER_W + b, py + POSTER_H + b)):
                            ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H2A7AD0&\\p1}}m {ax} {ay} l {bx} {ay} {bx} {by} {ax} {by}{{\\p0}}")
                    f = poster_file(c["poster"]) if c.get("poster") else None
                    if f and os.path.exists(f):
                        want[1 + vi * self.P_COLS + vj] = (f, px, py)
                    else:                                  # until the poster lands: its name in a box
                        if c.get("poster"):
                            urls.append(c["poster"])
                        ev.append(f"{{\\an7\\pos(0,0)\\bord0\\shad0\\1c&H303030&\\p1}}m {px} {py} l {px + POSTER_W} {py} {px + POSTER_W} {py + POSTER_H} {px} {py + POSTER_H}{{\\p0}}")
                        ev.append(f"{{\\an8\\pos({px + POSTER_W // 2},{py + 80})\\fs24\\q0\\bord0\\shad0\\1c&HD0D0D0&}}{ass_text((c.get('name') or '')[:40])}")
            # what's on screen now, then the next row and the next page along this one
            nxt = [c.get("poster") for ri in range(s.ptop + self.P_ROWS, min(len(s.rows), s.ptop + self.P_ROWS + 1))
                   for c in s.rows[ri]["cards"][:self.P_COLS]]
            row = s.rows[s.pr]
            nxt += [c.get("poster") for c in row["cards"][row["off"] + self.P_COLS:row["off"] + 2 * self.P_COLS]]
            POSTER_Q.ask(urls + [u for u in nxt if u])
        ev.append(f"{{\\an1\\pos({x0 + 60},{y1 - 18})\\fs28\\bord0\\shad0\\1c&H909090&}}"
                  "◀ ▶ along a row   ·   ▲ ▼ rows   ·   OK open   ·   Back go back")
        self._overlay("ass-events", "\n".join(ev))
        self._show_posters(want)

    def _poster_key(self, s, name):
        if name == "back":
            self.pop()
            return True
        if name == "5":
            self.close()
            return True
        if not s.rows:
            return True
        row = s.rows[s.pr]
        if name in ("left", "right"):
            s.pc = max(0, min(len(row["cards"]) - 1, s.pc + (1 if name == "right" else -1)))
        elif name in ("up", "down"):
            col = s.pc - row["off"]                        # keep the column on screen
            s.pr = max(0, min(len(s.rows) - 1, s.pr + (1 if name == "down" else -1)))
            row = s.rows[s.pr]
            s.pc = min(len(row["cards"]) - 1, row["off"] + col)
        elif name in ("ok", "ok_held"):
            if name == "ok":
                self.title_page(row["cards"][s.pc])
            return True
        else:
            return True
        row["off"] = min(max(row["off"], s.pc - self.P_COLS + 1), s.pc)
        s.ptop = min(max(s.ptop, s.pr - self.P_ROWS + 1), s.pr)
        self._draw()
        return True

    def posters_landed(self):
        """A poster finished downloading: redraw the poster screen (at most ~3 times a second)."""
        with self.lock:
            if not self.stack or self.stack[-1].kind != "posters" or getattr(self, "redraw_due", False):
                return
            self.redraw_due = True

        def later():
            time.sleep(0.35)
            with self.lock:
                self.redraw_due = False
                if self.stack and self.stack[-1].kind == "posters":
                    self._draw()
        threading.Thread(target=later, daemon=True).start()

    def browse_page(self, genre=None):
        title = f"Browse · {genre}" if genre else "Browse"

        def screen(shelves):
            s = Screen(title, kind="posters", hint="The catalogs didn't answer — try again in a moment")
            own = [] if genre else [{"shelf": "New episodes", "titles": [{**c, "name": f"{c['name']}   {new_text(c)}"} for c in new_episodes()]},
                                    {"shelf": "Watchlist", "titles": watchlist()}]
            s.rows = [{"name": sh["shelf"], "cards": sh["titles"], "off": 0} for sh in own + shelves if sh.get("titles")]
            s.pr = s.pc = s.ptop = 0
            return s
        rows, age = cached_shelves(genre)
        if rows is None:                         # never fetched: wait for the catalogs once
            return self.load(title, lambda: screen(fetch_shelves(genre)), note="Asking the catalogs…")
        s = screen(rows)
        self.push(s)
        if age > SHELF_FRESH:                    # shown at once; newer rows slot in when they come

            def refresh():
                try:
                    fresh = screen(fetch_shelves(genre))
                except Exception:  # noqa: BLE001 — offline: the saved rows stay
                    return
                with self.lock:
                    if not fresh.rows:
                        return
                    cur = s.rows[s.pr]["cards"][s.pc].get("id") if s.rows else None
                    s.rows = fresh.rows          # keep the place: same row, same title if still there
                    s.pr = min(s.pr, len(s.rows) - 1)
                    ids = [c.get("id") for c in s.rows[s.pr]["cards"]]
                    s.pc = ids.index(cur) if cur in ids else min(s.pc, len(ids) - 1)
                    s.rows[s.pr]["off"] = max(0, s.pc - self.P_COLS + 1)
                    s.ptop = min(s.ptop, s.pr)
                    if self.stack and self.stack[-1] is s:
                        self._draw()
            threading.Thread(target=refresh, daemon=True, name="browse-refresh").start()

    def genres_page(self):
        def page():
            return Screen("Browse by genre", [item(g, lambda g=g: self.browse_page(g)) for g in box.catalog.genres()],
                          hint="No genres listed")
        self.load("Browse by genre", page)

    def _overlay(self, fmt, data):
        try:
            self.player.mpv.cmd("osd-overlay", 61, fmt, data, 1920, 1080, 5)
        except Exception:  # noqa: BLE001 — mpv restarting: the next key redraws
            pass

    # -- navigation
    def open(self):
        with self.lock:
            self.last_key = time.time()
            self.stack = [self._main()]
            event("menu.open")
            self._draw()

    def open_to(self, page):
        """A shortcut key: straight to a page, with the main menu under it (Back goes there)."""
        with self.lock:
            self.open()
            page()

    def search_keyboard(self):
        self.push(self.keyboard("Search", self.search, suggest=self._suggest, done="Search"))

    def close(self):
        with self.lock:
            self.stack = []
            self._draw()

    def push(self, screen):
        with self.lock:
            self.stack.append(screen)
            self._draw()

    def replace(self, old, screen):
        with self.lock:
            if old in self.stack:
                self.stack[self.stack.index(old)] = screen
                self._draw()

    def pop(self):
        with self.lock:
            self.stack.pop()
            self._draw()

    def load(self, title, fn, note=None):
        """Push a 'Loading…' page and fill it from a thread (catalog, scans, connects)."""
        placeholder = Screen(title, note=note)
        self.push(placeholder)

        def work():
            try:
                screen = fn()
            except Exception as e:  # noqa: BLE001 — show it, don't die
                screen = Screen(title, [item("Back", self.pop)], note=f"Couldn't: {e}")
            self.replace(placeholder, screen)
        threading.Thread(target=work, daemon=True, name="menu-load").start()

    def _idle(self):
        while True:
            time.sleep(5)
            if self.stack and time.time() - self.last_key > self.IDLE_CLOSE:
                self.close()

    def key(self, name):
        """Returns True if the menu used the key (the caller then does nothing else)."""
        with self.lock:
            if not self.stack:
                return False
            if name == "stop" and self.stack[-1].on_stop:
                self.last_key = time.time()
                self.stack[-1].on_stop()
                return True
            top = self.stack[-1]
            if name == "stop" and top.kind == "list" and top.items and top.items[top.sel].get("more"):
                self.last_key = time.time()         # the TV sends no hold: ■ opens a row's options
                top.items[top.sel]["more"]()
                return True
            s = self.stack[-1]
            if s.kind == "keyboard" and name in KB_MEDIA:
                self.last_key = time.time()         # typing: the media keys are the keyboard's
                self._kb_key(s, name)
                return True
            if name not in ("up", "down", "left", "right", "ok", "ok_held", "back") and not (name or "").isdigit():
                return False                    # colour + media keys keep their jobs
            self.last_key = time.time()
            if s.kind == "posters":
                return self._poster_key(s, name)
            if s.kind == "keyboard":
                self._kb_key(s, name)
            elif name == "5":                   # 5 opens it during a film, so 5 closes it too
                self.close()
                return True
            elif name == "back":
                self.pop()
                return True
            elif name in ("up", "down") and s.items:
                for _ in s.items:                   # headings ("Season 2") are passed over
                    s.sel = (s.sel + (1 if name == "down" else -1)) % len(s.items)
                    if not s.items[s.sel].get("header"):
                        break
            elif name in ("left", "right") and s.on_lr:
                s.on_lr(name)
            elif name in ("left", "right") and s.items:      # page through long lists
                s.sel = max(0, min(len(s.items) - 1, s.sel + (self.ROWS if name == "right" else -self.ROWS)))
            elif name.isdigit() and s.items:
                n = int(name) or 10
                if n <= len(s.items):
                    s.sel = n - 1
            elif name == "ok_held":                 # OK still down: the row's options instead
                pd, self.pending = getattr(self, "pending", None), None
                if pd and pd[0] is s and s.items[pd[1]].get("more"):
                    s.items[pd[1]]["more"]()
                return True
            elif name == "ok" and s.items and s.items[s.sel].get("more"):
                # a tap plays, a hold opens the options: wait to see which (the TV
                # repeats a held key as fresh presses)
                pd = self.pending = (s, s.sel)
                threading.Timer(0.9, self._ok_settled, args=(pd,)).start()
                return True
            elif name == "ok" and s.items:
                act = s.items[s.sel].get("action")
                if act:
                    try:
                        act()
                    except Exception as e:  # noqa: BLE001
                        event("menu.error", error=f"{type(e).__name__}: {e}")
                        self.push(Screen("Something went wrong", [item("Back", self.pop)], note=str(e)))
                    return True
            self._draw()
            return True

    def _ok_settled(self, pd):
        with self.lock:
            if getattr(self, "pending", None) is not pd:
                return                              # held (options opened) or superseded
            self.pending = None
            act = pd[0].items[pd[1]].get("action")
        if act:
            try:
                act()
            except Exception as e:  # noqa: BLE001
                event("menu.error", error=f"{type(e).__name__}: {e}")

    def changed(self, depth, text):
        """Something under the menu changed: drop `depth` pages, redraw the list below, say it."""
        with self.lock:
            for _ in range(depth):
                if self.stack:
                    self.stack.pop()
            top = self.stack[-1] if self.stack else None
        if top and top.rebuild:
            top.rebuild()
        else:
            self._draw()
        self.player.say(text, 2500)

    def item_options(self, key, name):
        """Hold OK on a film or an episode: play / start over / watched / skip / delete."""
        p = self.player
        m = p.marks.get(key) or {}
        pos, done = m.get("position") or 0, bool(m.get("finished"))
        resume = not done and pos > 30
        items = [item(f"▶ Resume from {fmt_time(pos)}" if resume else "▶ Play", lambda: self.play(key))]
        if resume or done:
            items.append(item("Start over", lambda: self.play(key, start=0)))

        def watched():
            p.set_watched(key, not done)
            self.changed(1, f"{name}: {'unwatched' if done else 'watched'}")
        items.append(item("Mark unwatched" if done else "✓ Mark watched", watched))
        v = box.fetcher.by_key(key) if box.fetcher else None
        if v and v.get("pack") and v.get("state") == "fetching" and (box.fetcher.live(v).get("progress") or 0) < 1:
            def skip():
                box.fetcher.set_skip(v["hash"], v["episode"], True, why="remote menu")
                self.changed(1, f"Skipped {name} — Downloads to get it back")
            items.append(item("✕ Skip this episode (stop downloading it)", skip))
        if True:                                 # plug-in disks are writable since 2026-10-22
            def delete():
                try:
                    delete_item(p, key, why="remote menu")
                except Exception as e:  # noqa: BLE001
                    return self.changed(2, f"Couldn't delete: {e}")
                self.changed(2, f"Deleted {name}")
            items.append(item("Delete from the TV…", lambda: self.push(Screen(
                f"Delete {name}?", [item("No, keep it", self.pop), item("Yes, delete it for good", delete)],
                note="The file is removed from the TV box. This can't be undone."))))
        self.push(Screen(name, items, note=f"On the plugged-in drive {disk_of(key)}" if disk_of(key) else None))

    def _kb_key(self, s, name):
        rows = kb_rows(s.kb)
        s.row = min(s.row, len(rows) - 1)
        before = s.text
        if s.in_results:                                # the results column
            n = len(s.results or [])
            if name in ("up", "down") and n:
                s.rsel = (s.rsel + (1 if name == "down" else -1)) % min(n, 7)
            elif name == "left":
                s.in_results = False
            elif name == "ok" and n:
                act = s.results[s.rsel].get("action")
                if act:
                    return act()
            elif name == "back":
                s.in_results = False
            self._draw()
            return
        row = rows[s.row]
        key = kb_at(row, s.col)
        if name == "back":                              # always out (2026-10-29: it deleted first,
            return self.pop()                           # so leaving took a press per letter)
        elif name == "rewind":
            s.text = s.text[:-1]
        elif name == "fastforward":
            s.text += " "
        elif name == "stop":
            s.text = ""
        elif name in ("play", "pause"):
            return s.on_text(s.text)
        elif name.isdigit():
            s.text += name
        elif name in ("up", "down"):                    # straight up/down: the column is kept
            s.row = (s.row + (1 if name == "down" else -1)) % len(rows)
        elif name in ("left", "right"):
            i = row.index(key) + (1 if name == "right" else -1)
            if name == "right" and i >= len(row) and s.suggest and s.results:
                s.in_results, s.rsel = True, min(s.rsel, len(s.results) - 1)
            else:
                k = row[i % len(row)]
                s.col = k[1] + (k[2] - 1 if name == "left" and i < 0 else 0)
        elif name == "ok":
            if s.row < len(rows) - 1:
                s.text += key[0]
            else:
                k = key[0]
                if k == "Shift":
                    s.kb = "abc" if s.kb == "ABC" else "ABC"
                elif k == "#+=":
                    s.kb = "abc" if s.kb == "#+=" else "#+="
                elif k == "Space":
                    s.text += " "
                elif k == "Delete":
                    s.text = s.text[:-1]
                elif k == "Done":
                    return s.on_text(s.text)
                s.row = len(kb_rows(s.kb)) - 1          # stay on the controls row in the new layout
        if s.text != before:
            self._typed(s)
        self._draw()

    # -- pages
    def _main(self):
        p = self.player
        now = []
        if p.session.get("state") in ("playing", "paused"):
            now = [item("Subtitles", self.subs_page, right=self._current_sub()),
                   item("Audio language", self.audio_page),
                   item("Night sound", lambda: (self.close(), p.ctl("night")), right="on" if p.night else "quiet voices louder"),
                   *([item("Sleep timer", self.sleep_page, right=box.sleep.text())] if box.sleep else [])]
            show = show_dir(p.session.get("key") or "")
            if show:                             # an episode: its show's list, right here
                now.insert(0, item("Episodes", lambda: self.episodes_page(show), right=p.session.get("name") or ""))
            elif playlist(p.session.get("key") or ""):   # an album's or a folder's videos (2026-10-23)
                album = (p.session.get("key") or "").startswith("url:")
                now.insert(0, item("This album" if album else "This folder", self.playlist_page,
                                   right=p.session.get("name") or ""))
        # Five things on a blank screen (2026-10-22: thirteen was too many): what's on,
        # then Continue / Search / Browse / Library / Settings; the rest one level down.
        # Back (or 5) on this page closes the menu.
        downloading = sum(1 for r in (box.fetcher.status() if box.fetcher else []) if r["state"] == "fetching" and not r["paused"])
        on = p.session.get("state") in ("playing", "paused")     # which shortcut keys apply right now
        news = ", ".join(s["name"] for s in new_episodes()[:2])[:50]
        key_for = {"search": "8" if on else "◀", "browse": "7" if on else "▶", "library": ""}
        return Screen("Pi TV", now + [
            item("Continue watching", self.continue_page, right=str(len(p.continue_list()) or "")),
            item("Search", self.search_keyboard, right=key_for["search"]),
            item("Browse", right="   ".join(filter(None, [news and f"new episodes: {news}", key_for["browse"]])), action=lambda: self.push(Screen("Browse", [
                item("Popular & new", lambda: self.browse_page(), right="films and series"),
                item("By genre", self.genres_page)]))),
            item("Library", self.library_page, right=f"⬇ {downloading} downloading" if downloading else key_for["library"]),
            *([item("Apps", self.apps_page, right=" · ".join(a["name"] for a in box.apps.available().values()) + "   9")]
              if box.apps and box.apps.available() else []),
            item("Settings", self.settings_page, right=read_json("net.json", {}).get("wifi") or ""),
        ])

    def apps_page(self):
        """Other programs on the screen (2026-10-26). mpv steps aside while one is open."""
        items = []
        for k, a in box.apps.available().items():
            items.append(item(a["name"], lambda k=k: threading.Thread(target=box.apps.open, args=(k,), daemon=True).start(),
                              right="open — back to it at once" if box.apps.running == k else ""))
            if box.apps.running == k:
                items.append(item(f"Close {a['name']}", lambda: (box.apps.close("remote menu"), self.pop()),
                                  right="frees its memory"))
        self.push(Screen("Apps", items, note="9 switches between Pi TV and the app; 5 — or Back on its home screen — comes back too.\n"
                                             "An app you leave stays open for 30 min."))

    def settings_page(self):
        """Wi-Fi, Sound, Restart, Shut down, with the box's vitals as the note (the TV box
        page held only Restart and Shut down; folded in 2026-10-23)."""
        h = health(self.player.mpv.connected.is_set(), self.cec)
        net = read_json("net.json", {})
        note = "\n".join([
            f"Internet: {'yes' if NET.get('ok') else 'no'}   ·   phone remote: {NET.get('addr') or '—'}",
            f"Temperature {h.get('tempC')} °C   ·   {self._free()}",
        ])
        self.push(Screen("Settings", [
            item("Wi-Fi", self.wifi_page, right=net.get("wifi") or ""),
            item("Sound", self.sound_page),
            item("Free up space", self.space_page, right="what you have watched"),
            item("Restart", lambda: self.confirm("Restart the TV box?", "Restart", lambda: power("reboot"))),
            item("Shut down", lambda: self.confirm("Shut down the TV box?", "Shut down", lambda: power("off"),
                                                   note="To turn it back on, press the button on the Pi")),
        ], note=note))

    def sleep_page(self):
        def pick(text, **how):
            box.sleep.set(**how)
            self.close()
            self.player.say(text, 3000)
        last = "episode" if show_dir(self.player.session.get("key") or "") else "film"
        items = [item(f"In {n} minutes", lambda n=n: pick(f"The TV goes off in {n} minutes", minutes=n)) for n in (30, 60, 90)]
        items.append(item(f"At the end of this {last}", lambda: pick(f"The TV goes off at the end of this {last}", end=True)))
        if box.sleep.text():
            items.insert(0, item("No sleep timer", lambda: pick("No sleep timer"), right=f"now: {box.sleep.text()}"))
        self.push(Screen("Sleep timer", items, note="The place is kept. In the last minute the sound fades; any key then gives 30 minutes more."))

    def space_page(self, chosen=None, sel=0):
        """What can go without a loss. OK takes a line out of the choice or back in; the first line deletes the chosen ones."""
        groups = spare(self.player)
        chosen = {g["name"] for g in groups if g["tick"]} if chosen is None else chosen
        pick = [g for g in groups if g["name"] in chosen]

        def toggle(g):
            at = self.stack.pop().sel
            self.space_page(chosen ^ {g["name"]}, at)

        def delete():
            r = free_up(self.player, [k for g in pick for k in g["keys"]], why="remote menu")
            self.close()
            self.player.say(f"Deleted {r['deleted']}  ·  {fmt_size(r['freed'])} freed", 4000)
        size = fmt_size(sum(g["size"] for g in pick))
        items = [item(f"Delete the chosen ones: {size}…", lambda: self.push(Screen(f"Delete {size}?", [
            item("No, keep them", self.pop), item("Yes, delete them for good", delete)],
            note="What you watched stays marked as watched, and subtitles stay.")))] if pick else []
        items += [item(f"{'●' if g in pick else '○'}  {g['name']}", lambda g=g: toggle(g), right=f"{g['why']}  ·  {fmt_size(g['size'])}") for g in groups]
        s = Screen("Free up space", items, note=f"{self._free()}\nOK takes one out ○ or back in ●" if groups else self._free(), hint="Nothing watched to delete")
        s.sel = min(sel, max(0, len(items) - 1))
        self.push(s)

    @staticmethod
    def _free():
        coming = box.fetcher.coming() if box.fetcher else 0
        st = os.statvfs(ROOT)
        return f"{fmt_size(st.f_bavail * st.f_frsize) or 'Nothing'} free" + (f", {fmt_size(coming)} of it for downloads that are running" if coming else "")

    # subtitles + audio language for what's playing
    def _tracks(self, kind):
        return [t for t in self.player.mpv.get("track-list", []) or [] if t.get("type") == kind]

    @staticmethod
    def _track_name(t):
        lang = LANG_NAMES.get((t.get("lang") or "").lower(), t.get("lang") or "")
        bits = [lang, t.get("title") or "", "forced" if t.get("forced") else "", "downloaded" if t.get("external") else ""]
        out, seen = [], set()
        for b in bits:                           # "English · English" → "English"
            if b and b.lower() not in seen:
                out.append(b)
                seen.add(b.lower())
        return " · ".join(out) or f"Track {t['id']}"

    def _current_sub(self):
        try:
            on = [t for t in self._tracks("sub") if t.get("selected")]
        except Exception:  # noqa: BLE001
            return ""
        return self._track_name(on[0]) if on else "off"

    def subs_page(self):
        self.push(self._subs_screen())

    def _subs_screen(self):
        p = self.player
        tracks = self._tracks("sub")
        on = next((t for t in tracks if t.get("selected")), None)
        delay = p.mpv.get("sub-delay", 0) or 0

        def pick(value):
            p.ctl("sub", value)
            self.close()
        items = [item("Off", lambda: pick("no"), right="" if on else "on")]
        items += [item(self._track_name(t), lambda t=t: pick(str(t["id"])), right="on" if t is on else "") for t in tracks]

        def timing(v):
            p.ctl("subdelay", v)
            s = self._subs_screen()
            s.sel = self.stack[-1].sel
            self.stack[-1] = s
            self._draw()
        if delay:
            items.append(item(f"Timing: reset ({delay:+.1f} s → 0)", lambda: timing("0")))
        items.append(item("Download subtitles…", self.subs_download))
        note = (f"Now: {self._track_name(on) if on else 'off'}" + (f"   ·   timing {delay:+.1f} s" if delay else "")
                + "\n◀ ▶  subtitles earlier / later")
        scr = Screen("Subtitles", items, note=note)
        scr.on_lr = lambda name: timing("-0.5" if name == "left" else "+0.5")
        return scr

    def subs_download(self, lang=None):
        key = self.player.session.get("key")

        def page():
            r = find_subs(key, box.catalog.cfg, lang, player=self.player)
            items = [item(f"{LANG_NAMES.get(x['lang'], x['lang'])} · {x.get('release') or ''}",
                          lambda x=x: self._subs_install(key, x), right=x.get("match") or "") for x in r["subs"]]
            if r["langs"]:
                items.insert(0, item("Language…", lambda: self.push(Screen("Subtitle language", [
                    item(x["name"], lambda c=x["lang"]: self.subs_download(c), right=str(x["n"])) for x in r["langs"]])),
                    right=LANG_NAMES.get(lang, lang) if lang else "all"))
            s = Screen("Download subtitles", items, hint="None found for this video",
                       note="Best match for this release first")
            s.sel = 1 if r["subs"] else 0
            return s
        self.load("Download subtitles", page, note="Searching…")

    def _subs_install(self, key, sub):
        def page():
            install_sub(key, sub, self.player)
            self.close()
            self.player.say(f"Subtitles: {LANG_NAMES.get(sub['lang'], sub['lang'])}", 2500)
            return Screen("Subtitles")
        self.load("Download subtitles", page, note="Downloading…")

    def audio_page(self):
        p = self.player

        def pick(t):
            p.ctl("aud", str(t["id"]))
            self.close()
        tracks = self._tracks("audio")
        items = [item(self._track_name(t) + (f" · {t['demux-channel-count']} ch" if t.get("demux-channel-count") else ""),
                      lambda t=t: pick(t), right="on" if t.get("selected") else "") for t in tracks]
        self.push(Screen("Audio language", items, note="Only one audio track" if len(tracks) == 1 else None))

    def keyboard(self, title, on_text, secret=False, note=None, suggest=None, done="Done"):
        """An on-screen keyboard. suggest(text) -> [item] fills a results column as you
        type (OK on one runs its action); done labels the bottom-right key."""
        s = Screen(title, kind="keyboard", on_text=on_text, secret=secret, note=note)
        s.suggest, s.done_label = suggest, done
        return s

    def _typed(self, s):
        """The text changed: look up results after a short pause (newest typing wins)."""
        s.results, s.rsel, s.in_results = None, 0, False
        if not s.suggest:
            return
        s.gen += 1
        gen, q = s.gen, s.text.strip()
        if len(q) < 2:
            return

        def work():
            time.sleep(0.6)
            if s.gen != gen:
                return
            try:
                res = s.suggest(q)
            except Exception:  # noqa: BLE001 — offline: just no results
                res = []
            with self.lock:
                if s.gen == gen:
                    s.results = res
                    if self.stack and self.stack[-1] is s:
                        self._draw()
        threading.Thread(target=work, daemon=True, name="kb-suggest").start()

    def play(self, key, start=None):
        self.close()
        self.player.play(key, why="remote menu", start=start)

    def continue_page(self, sel=0):
        cont = self.player.continue_list()
        items = [item(c["name"], lambda k=c["key"]: self.play(k), right=cont_right(c),
                      more=lambda k=c["key"], n=c["name"]: self.item_options(k, n)) for c in cont]
        dirs = {show_dir(c["key"]) for c in cont} - {None}
        if dirs:                                 # the shows on the list: any episode of them
            def which():
                shows = [sh for sh in library_groups(self.player.marks)[0] if sh["dir"] in dirs]
                self.push(Screen("Which show?", [item(sh["name"], lambda d=sh["dir"]: self.episodes_page(d),
                                                      right=f"{len(sh['episodes'])} ep.") for sh in shows]))
            items.append(item("Pick another episode…", which))
        s = Screen("Continue watching", items, hint="Nothing to continue yet",
                   note="■ Stop takes the selected one off this list" if cont else None)
        s.sel = min(sel, max(0, len(items) - 1))
        s.rebuild = lambda: (self.stack.remove(s) if s in self.stack else None, self.continue_page(s.sel))

        def stop():
            if s.sel < len(cont):
                self.player.hide_continue(cont[s.sel]["key"])
                self.player.say(f"Off Continue watching: {cont[s.sel]['name']}", 2500)
                s.rebuild()
        s.on_stop = stop
        self.push(s)

    def library_page(self, sel=None):
        """The Pi's own files first, then each plugged-in disk (2026-10-21); in each, shows
        A-Z (OK opens the episode list), then films by full path under a heading per folder."""
        shows, films = library_groups(self.player.marks)
        disks = sorted({x["disk"] for x in shows + films if x.get("disk")}, key=str.lower)
        items = []
        dl = [r for r in (box.fetcher.status() if box.fetcher else []) if r["state"] == "fetching" or not r.get("keep")]
        if dl:                                   # what used to be its own menu item
            paused = sum(1 for r in dl if r["paused"])
            active = sum(1 for r in dl if r["state"] == "fetching") - paused
            items.append(item("⬇ Downloads", self.downloads_page,
                              right=f"{active} downloading" if active else f"{paused} paused" if paused else f"{len(dl)} ready"))
        for disk in [None] + disks:
            sh = sorted((x for x in shows if x.get("disk") == disk), key=lambda x: x["name"].lower())
            fi = sorted((x for x in films if x.get("disk") == disk), key=lambda f: natural(f["key"]))
            if not sh and not fi:
                continue
            if disks:
                items.append(item(f"Disk: {disk}" if disk else "On the Pi", header=True,
                                  right=f"{len(sh)} shows · {len(fi)} films"))
            if sh and fi:
                items.append(item(f"Shows · {len(sh)}", header=True))
            for x in sh:
                n = x["next"]
                right = ep_code(n) + (" next" if n["kind"] == "next" else "") if n and x["updatedAt"] else \
                    "all watched" if not n else f"{len(x['episodes'])} ep."
                items.append(item(x["name"], lambda d=x["dir"]: self.episodes_page(d), right=right))
            if sh and fi:
                items.append(item(f"Films · {len(fi)}", header=True))
            folder, many = None, len({f["folder"] for f in fi}) > 1
            for f in fi:
                if many and f["folder"] != folder:
                    folder = f["folder"]
                    items.append(item("/" + re.sub(r"^@[^/]+/?", "", folder).strip("."), header=True))
                m = f["mark"] or {}
                right = "watched" if m.get("finished") else fmt_time(m["position"]) if (m.get("position") or 0) > 30 \
                    else fmt_size(f["size"])
                items.append(item(f["name"], lambda k=f["key"]: self.play(k), right=right,
                                  more=lambda k=f["key"], n=f["name"]: self.item_options(k, n)))
        s = Screen("Library", items, hint="Nothing downloaded yet — use Search")
        s.sel = sel if sel is not None else next((i for i, it in enumerate(items)
                                                  if not it["header"] and it["action"] != self.downloads_page), 0)
        s.sel = min(s.sel, max(0, len(items) - 1))
        s.rebuild = lambda: (self.stack.remove(s) if s in self.stack else None, self.library_page(s.sel))
        self.push(s)

    def downloads_page(self, sel=0):
        """What's downloading; ■ holds one or lets it go on; a season opens its episodes,
        where OK leaves one out or takes it back."""
        def row_text(r):
            if r.get("error"):
                return "error"
            if r["state"] != "fetching":
                return "done" if r.get("keep") else "ready"
            return ("no space · " if r["short"] else "paused · " if r["paused"] else "waiting · " if r["held"] else "") + f"{round(r['progress'] * 100)}%" \
                + (f" · {r.get('wanted', 0)} eps" if r.get("pack") else "") \
                + (" · stuck" if r.get("stalled") else "")

        def hold(r):
            try:
                box.fetcher.pause(r["hash"], not r["paused"], why="remote menu")
            except (FileNotFoundError, ValueError):      # finished or deleted since this was drawn
                return self.changed(0, "That download has finished")
            self.changed(0, f"{'Downloading' if r['paused'] else 'Paused'}: {r['name']}")
        rows = [r for r in (box.fetcher.status() if box.fetcher else []) if r["state"] == "fetching" or not r.get("keep")]
        items = [item(r["name"], (lambda h=r["hash"]: self.season_download_page(h)) if r.get("pack") else
                      (lambda k=r["key"]: self.play(k)) if r.get("key") else None, right=row_text(r),
                      more=(lambda r=r: hold(r)) if r["state"] == "fetching" else None) for r in rows]
        notes = (["■  pause a download, or let it go on"] if any(i["more"] for i in items) else []) \
            + (["A season: OK to choose its episodes"] if any(r.get("pack") for r in rows) else [])
        s = Screen("Downloads", items, note="\n".join(notes) or None, hint="Nothing downloading")
        s.sel = min(sel, max(0, len(items) - 1))
        s.rebuild = lambda: (self.stack.remove(s) if s in self.stack else None, self.downloads_page(s.sel))
        self.push(s)

    def season_download_page(self, h, sel=0):
        r = next((x for x in (box.fetcher.status() if box.fetcher else []) if x["hash"] == h), None)
        if not r:
            return self.push(Screen("Downloads", [item("Back", self.pop)], note="That download is gone."))
        if not r.get("episodes"):
            return self.push(Screen(r["name"], [item("Back", self.pop)], note="Still finding the season's files — try again in a moment."))

        def toggle(e):
            try:
                box.fetcher.set_skip(h, e["episode"], not e["skip"], why="remote menu")
            except ValueError as err:
                return self._note(str(err))
            cur = self.stack[-1].sel
            self.stack.pop()
            self.season_download_page(h, cur)
        items = []
        for e in r["episodes"]:
            right = "skipped" if e["skip"] else "✓ got it" if e["progress"] >= 1 else \
                f"{round(e['progress'] * 100)}%" + (" · playable" if e["playable"] else "")
            items.append(item(f"{'○' if e['skip'] else '●'}  Episode {e['episode']}  ·  {fmt_size(e.get('size'))}",
                              lambda e=e: toggle(e), right=right))
        s = Screen(r["name"], items, note="OK leaves an episode out ○ or takes it back ●")
        s.sel = min(sel, len(items) - 1)
        self.push(s)

    def _note(self, text):
        self.player.say(text, 3000)

    def episodes_page(self, ref, keep_sel=None):
        """One show, every episode we hold under season headings, opened on the one to
        watch (or the one playing). Episode titles come from the catalog when it knows
        the show; OK plays (a watched one from the start)."""
        def page():
            p = self.player
            shows, _ = library_groups(p.marks)
            sh = next((x for x in shows if x["dir"] == ref), None)
            if not sh:
                return Screen("Episodes", [item("Back", self.pop)], note="That show isn't here any more.")
            titles = {}
            tid = lib_id(sh["dir"], sh["episodes"][0]["key"])
            if tid and box.catalog:
                try:
                    for v in box.catalog.meta(tid, "series").get("videos", []):
                        titles[(v.get("season"), v.get("episode") or v.get("number"))] = v.get("name") or v.get("title")
                except Exception:  # noqa: BLE001 — offline: plain episode numbers
                    pass
            now = p.session.get("key") if p.session.get("state") in ("playing", "paused") else None
            n = sh["next"]
            items, sel, season = [], None, None
            if n and n["key"] != now:
                what = {"resume": "Continue", "next": "Next", "start": "Start"}[n["kind"]]
                items.append(item(f"▶ {what} {ep_code(n)}", lambda k=n["key"]: self.play(k),
                                  right=f"from {fmt_time(n['position'])}" if n["kind"] == "resume" else ""))
            items.append(item("⬇ Every season & episode…", lambda: self.all_seasons(sh, tid),
                              right="get the ones not here"))
            for e in sh["episodes"]:
                if e["season"] != season:
                    season = e["season"]
                    items.append(item(f"Season {season}", header=True))
                m = e["mark"] or {}
                pos, dur = m.get("position") or 0, m.get("duration") or 0
                right = "▶ playing" if e["key"] == now else "✓ watched" if m.get("finished") else \
                    f"{fmt_time(dur - pos)} left" if pos > 30 and dur else ""
                title = titles.get((e["season"], e["episode"]))
                label = f"{e['episode']:>2}.  {title or 'Episode ' + str(e['episode'])}"
                items.append(item(label, lambda k=e["key"], done=m.get("finished"): self.play(k, start=0 if done else None),
                                  right=right, more=lambda k=e["key"], n=f"{sh['name']} {ep_code(e)}": self.item_options(k, n)))
                if e["key"] == (now or (n or {}).get("key")) and sel is None:
                    sel = len(items) - 1
            s = Screen(sh["name"], items, note="OK plays  ·  ■ Stop: watched, skip, delete")
            s.sel = keep_sel if keep_sel is not None else 0 if items and items[0]["label"].startswith("▶") and not now else (sel or 0)
            s.sel = min(s.sel, max(0, len(items) - 1))
            s.rebuild = lambda: (self.stack.remove(s) if s in self.stack else None, self.episodes_page(ref, s.sel))
            return s
        self.load("Episodes", page)

    def all_seasons(self, sh, tid):
        """From a show in the library to its catalog page: every season, the episodes not
        here yet one by one or as a season pack. Matched once in the background (lib_id);
        until then (or with no match) it's a search for the show's name."""
        tid = tid or lib_id(sh["dir"], sh["episodes"][0]["key"])
        if tid:
            return self.title_page({"id": tid, "type": "series", "name": sh["name"]})
        self.search(sh["name"])

    def playlist_page(self):
        """What's playing's album / folder, in order, opened on the one playing; OK plays one."""
        p = self.player
        cur = p.session.get("key") or ""
        keys = playlist(cur)
        items = []
        for i, k in enumerate(keys, 1):
            m = p.marks.get(k) or {}
            right = "▶ playing" if k == cur else "✓ watched" if m.get("finished") else \
                fmt_time(m["position"]) if (m.get("position") or 0) > 30 else ""
            items.append(item(f"{i:>2}.  {item_name(k)}", lambda k=k: self.play(k), right=right))
        s = Screen("This album" if cur.startswith("url:") else "This folder", items, hint="Nothing else here",
                   note="Each plays on to the next by itself")
        s.sel = keys.index(cur) if cur in keys else 0
        self.push(s)

    # search → title → (season → episode) → source → play / download
    def _suggest(self, q):
        return [item(c["name"], lambda c=c: self.title_page(c),
                     right=" · ".join(filter(None, [str(c.get("year") or "")[:4], "series" if c.get("type") == "series" else ""])))
                for c in box.catalog.find(q)]

    def search(self, q):
        if not q.strip():
            return                               # the keyboard stays below: Back returns to the text
        def results():
            cards = box.catalog.find(q)
            return Screen(f"“{q}”", [item(c["name"], lambda c=c: self.title_page(c),
                                          right=" · ".join(filter(None, [str(c.get("year") or ""), "series" if c.get("type") == "series" else ""])))
                                     for c in cards], hint="Nothing found")
        self.load(f"“{q}”", results)

    def title_page(self, card):
        tid, kind = card["id"], card.get("type")

        def later(t):
            on = any(c["id"] == tid for c in watchlist())

            def flip():
                remember({**card, **{k: t.get(k) for k in ("name", "poster", "year", "rating")}}, not on)
                self.pop()
                self.player.say(f"{'Off' if on else 'On'} the watchlist: {t['name']}", 2500)
            return item("★ On the watchlist: take it off" if on else "☆ Save for later", flip, right="" if on else "first in Browse")

        def page():
            t = box.catalog.title(tid, kind, self.player.marks)
            if kind == "series":
                seasons = sorted({e["season"] for e in t.get("episodes", [])})
                def count(n):
                    eps = [e for e in t["episodes"] if e["season"] == n]
                    have = sum(bool((e.get("local") or {}).get("key")) and not e["local"].get("skip") for e in eps)
                    return f"{have} of {len(eps)} here" if have else f"{len(eps)} episodes"
                return Screen(t["name"], [*(item(f"Season {n}", lambda n=n, t=t: self.season_page(t, tid, n), right=count(n))
                                            for n in seasons), later(t)], note=(t.get("description") or "")[:150])
            items = []
            if (t.get("local") or {}).get("key"):
                items.append(item("Play (already on the TV)", lambda k=t["local"]["key"]: self.play(k)))
            items.append(item("Choose a source…", lambda: self.sources_page(t["name"], tid)))
            items.append(later(t))
            return Screen(t["name"], items, note=(t.get("description") or "")[:150])
        self.load(card["name"], page)

    def season_page(self, t, tid, n):
        items = [item(f"⬇ Whole season {n}…", lambda: self.sources_page(f"{t['name']} · Season {n}", tid, n, pack=True),
                      right="complete season packs")]
        for e in t["episodes"]:
            if e["season"] != n:
                continue
            local = (e.get("local") or {}).get("key") if not (e.get("local") or {}).get("skip") else None
            label = f"{e['episode']}. {e.get('name') or ''}".strip()
            if local:
                where = "downloading" if (e["local"].get("state") or "done") != "done" else \
                    f"on {local[6:].split('/', 1)[0]}" if local.startswith("file:@") else "on the TV"
                items.append(item(label, lambda k=local: self.play(k), right=where))
            else:
                items.append(item(label, lambda e=e: self.sources_page(f"{t['name']} S{n:02d}E{e['episode']:02d}", tid, n, e["episode"])))
        self.push(Screen(f"{t['name']} · Season {n}", items))

    def sources_page(self, name, tid, season=None, episode=None, pack=False):
        """Sources for a film or an episode, or (pack) complete-season packs."""
        def page():
            r = box.catalog.sources(tid, season, episode, pack=pack)
            items = []
            for src in r["sources"]:
                size = src.get("size") or 0
                if src.get("pack") and (src.get("episodes") or 0) > 1:
                    size_txt = f"≈ {size * src['episodes'] / 1e9:.0f} GB · {src['episodes']} eps"
                else:
                    size_txt = fmt_size(size)
                bits = [size_txt, f"{src['seeders']} seeds" if src.get("seeders") is not None else ""]
                items.append(item(src.get("release") or src.get("quality") or "source",
                                  lambda src=src, ident=r["identity"]: self.source_actions(name, src, ident),
                                  right=" · ".join(filter(None, bits))))
            return Screen(name, items, note="Best first" + ("  ·  whole-season packs" if pack else "") + f"  ·  {self._free()}",
                          hint="No complete-season packs found — pick episodes one by one" if pack else "No sources found")
        self.load(name, page, note="Finding complete season packs…" if pack else None)

    def source_actions(self, name, src, ident):
        pack = bool(src.get("pack"))

        def go(play, keep):
            self.close()
            why = f"remote menu: picked #{src.get('n')}" + (" (season pack)" if pack else "")
            if src.get("kind") == "url":
                return self.player.play("url:" + src["url"], why=why, name=name)
            try:
                box.fetcher.grab(src, ident, why, keep=keep, play=play)
            except (ValueError, OSError) as e:           # the menu is closed: say it on screen
                event("menu.error", error=f"{type(e).__name__}: {e}")
                return self.player.say(str(e), 6000)
            self.player.say(f"Downloading {name}" + (" — the first episode plays at ~5 %" if play else "") if keep
                          else f"Starting {name}…", 4000)
        if pack:                                 # a season is always kept: it's what was asked for
            items = [item("Download the season", lambda: go(False, True)),
                     item("Play episode 1, get the rest", lambda: go(True, True))]
        else:
            items = [item("Play now", lambda: go(True, False))]
        if src.get("kind") != "url" and not pack:
            items.append(item("Download to the TV", lambda: go(False, True)))
        items.append(item("Back", self.pop))
        self.push(Screen(name, items, note=(src.get("release") or "")[:120]))

    # Wi-Fi
    def wifi_page(self):
        def page():
            box.hotspot.end()
            wifi_scan()
            nets = wifi_networks()
            cur = next((n["name"] for n in nets if n["current"]), None)
            items = []
            for n in sorted(nets, key=lambda n: (not n["current"], not n["known"], -n["signal"])):
                right = ("connected · " if n["current"] else "saved · " if n["known"] else "") + "▮" * n["signal"]
                items.append(item(n["name"], lambda n=n: self.wifi_pick(n), right=right))
            items.append(item("Scan again", lambda: (self.pop(), self.wifi_page())))
            items.append(item("Set up with a phone", self.wifi_phone))
            addr = NET.get("addr")
            note = (f"On {cur}" if cur else "Not connected") + (f"   ·   phone remote: {addr}" if addr and cur else "") \
                + ("" if NET.get("ok") else "\nNo internet right now")
            return Screen("Wi-Fi", items, note=note)
        self.load("Wi-Fi", page, note="Looking for networks…")

    def wifi_phone(self):
        """Our own Wi-Fi, now: its QR code is on the black screen, or over the paused film."""
        self.close()
        if self.player.session.get("state") == "playing":
            self.player.ctl("pause", True)
        threading.Thread(target=box.hotspot.begin, args=("menu",), daemon=True, name="hotspot-begin").start()

    def wifi_pick(self, n):
        if n["current"]:
            return
        if n["known"] or n["kind"] == "open":
            return self.wifi_connect(n["name"])
        self.wifi_password(n["name"])

    def wifi_password(self, name):
        s = self.keyboard(f"Password for {name}", lambda pw: (self.pop(), self.wifi_connect(name, pw)), note="Upper case: Shift   ·   symbols: #+=")
        s.private = True
        self.push(s)

    def wifi_connect(self, name, password=None):
        def page():
            wifi_join(name, password)
            now_on, NET["ok"] = wifi_name(), online()
            event("menu.wifi", network=name, connected=now_on == name, internet=NET.get("ok"))
            if now_on != name:
                return Screen("Wi-Fi", [item("Back", self.pop), item("Type the password", lambda: (self.pop(), self.wifi_password(name)))],
                              note=f"Couldn't join {name}" + (" — wrong password?" if password else "") + f"\nStill on {now_on or 'nothing'}")
            return Screen("Wi-Fi", [item("Done", self.close)],
                          note=f"Connected to {name}" + ("" if NET["ok"] else " — but no internet yet")
                          + "\nThe phone remote's address is shown on screen in a moment")
        self.load("Wi-Fi", page, note=f"Joining {name}…")

    # Sound
    def sound_page(self):
        self.push(self._sound_screen())

    def _sound_screen(self):
        items = []
        for o in audio_outputs():
            items.append(item(o["name"], lambda o=o: self._sound_do(lambda: set_output(o["id"])),
                              right="playing here" if o["default"] else ""))
        for d in bluetooth_devices():
            if not d["connected"]:
                items.append(item(f"Connect {d['name']}", lambda d=d: self._sound_do(lambda: bt_connect(d["mac"], True))))
        name, pct, muted = sink_volume()
        return Screen("Sound", items, hint="No speakers found",
                      note=f"{name} · {'muted' if muted else f'{pct}%'}   ·   green / yellow change the volume")

    def _sound_do(self, fn):
        """Do it off the remote thread (a Bluetooth connect takes seconds), then redraw the page."""
        self.stack.pop()
        self.load("Sound", lambda: (fn(), self._sound_screen())[1], note="One moment…")

    def confirm(self, title, verb, fn, note=None):
        def yes():
            self.close()
            self.player.say(f"{verb}…", 8000)
            fn()
        self.push(Screen(title, [item("Cancel", self.pop), item(f"Yes, {verb.lower()}", yes)], note=note))
