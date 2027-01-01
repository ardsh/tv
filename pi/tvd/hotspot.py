"""The Pi's own Wi-Fi, for giving it yours from a phone: where the Pi knows no Wi-Fi, no phone can reach its page.

It has one radio: with its own Wi-Fi on it can neither look for others nor join one. So it looks first, and every move
ends the one before; `stage` says where it is, and whoever changes it from None or "on" has the radio until it's
back at one of these. The phone is sent to the setup page (setup.html): any name it asks for is this address."""
import re, secrets, socket, threading, time

from .base import box, event, live, read_json, write_json
from .network import iwctl, iwd_save, NET, OWN_IP, wifi_join, wifi_networks, wifi_scan


MAC = "/sys/class/net/wlan0/address"


class Hotspot:
    AFTER, AGAIN = 30, 180         # seconds: without Wi-Fi until ours starts; until we look for the known ones again

    def __init__(self):
        self.lock = threading.Lock()
        self.stage = None          # None (not on) | starting | on | looking | joining
        self.networks, self.target, self.error = [], "", ""
        self.alone = False         # no Wi-Fi to be had here (a holiday): ours stays, for the remote and the library
        self.asked = 0             # when the setup page last asked for something: don't take the Wi-Fi away from it
        self.name = self.password = ""

    def _take(self, stage, *when):
        with self.lock:
            if self.stage not in when:
                return False
            self.stage = stage
        live.changed()
        return True

    def _rest(self, stage):
        self.stage, self.asked = stage, time.monotonic()
        live.changed()

    # -- the radio

    def _ours(self):
        try:
            on = self._start()
        except Exception as e:  # noqa: BLE001 — whatever it was, the radio must not stay taken
            on = False
            event("net.error", error=f"{type(e).__name__}: {e}")
        event("hotspot.on" if on else "hotspot.failed", networks=len(self.networks), error=self.error)
        if not on:
            self._theirs()
        self._rest("on" if on else None)

    def _start(self):
        """Our Wi-Fi on, with what's in range seen just before. Its name is a router's, like any other on the street;
        name and password (state/hotspot.json) stay the same: a phone that was here once comes back by itself."""
        if not self.password:
            with open(MAC) as f:
                self.name = "WLAN-" + f.read().strip().replace(":", "")[-6:].upper()
            self.password = read_json("hotspot.json", {}).get("password") or "".join(
                secrets.choice("bdfgklmnprstvz") + secrets.choice("aeiou") for _ in range(7))     # easy to read and type
            write_json("hotspot.json", {"password": self.password})
        wifi_scan()
        self.networks = [n for n in wifi_networks() if n["kind"] != "8021x"] or self.networks
        # HT (802.11n): with it the Pi's chip refuses on 2.4 GHz (START_AP failed: -22). Only CCMP: phones warn of older ciphers
        iwd_save(f"ap/{self.name}.ap", f"[General]\nDisableHT=true\n\n"
                                       f"[Security]\nPassphrase={self.password}\nPairwiseCiphers=CCMP\nGroupCipher=CCMP\n\n"
                                       f"[IPv4]\nAddress={OWN_IP}\nNetmask=255.255.255.0\nDNSList={OWN_IP}\n")
        iwctl("device", "wlan0", "set-property", "Mode", "ap")
        iwctl("ap", "wlan0", "start-profile", self.name)
        return bool(re.search(r"Started\s+yes", iwctl("ap", "wlan0", "show")))

    def _theirs(self):
        """Back to joining others: iwd takes a known one by itself."""
        iwctl("ap", "wlan0", "stop")
        iwctl("device", "wlan0", "set-property", "Mode", "station")

    def _found(self, secs=25):
        end = time.monotonic() + secs
        while not NET.get("addr") and time.monotonic() < end:
            time.sleep(0.5)
        return bool(NET.get("addr"))

    # -- what people do

    def begin(self, why):
        if self._take("starting", None):
            self.error, self.alone = "", False
            event("hotspot.start", why=why)
            self._ours()

    def end(self):
        if self._take("looking", "on"):
            self._theirs()
            self._found()
            self._rest(None)

    def stay(self, alone):
        """Just the remote, without any Wi-Fi: "/" is the remote for every phone that joins. Or setting up after all."""
        if alone != self.alone:
            self.alone, self.error = alone, ""
            event("hotspot.alone", on=alone)

    def join(self, name, password):
        """From the setup page. Answers at once: the phone is about to lose us."""
        if not name or len(name.encode()) > 32:
            raise ValueError("which Wi-Fi?")
        if password and not 8 <= len(password) <= 63:
            raise ValueError("a Wi-Fi password has 8 to 63 characters")
        if not self._take("joining", "on"):
            raise ValueError("the TV is busy with its Wi-Fi: try again in a moment")
        self.target = name
        threading.Thread(target=self._join, args=(name, password), daemon=True, name="wifi-join").start()

    def _join(self, name, password):
        time.sleep(1.5)                          # the answer gets to the phone first
        try:
            self._theirs()
            ok = wifi_join(name, password)
        except Exception as e:  # noqa: BLE001 — whatever it was, a phone must be able to come back
            ok = False
            event("net.error", error=f"{type(e).__name__}: {e}")
        event("hotspot.joined" if ok else "hotspot.not_joined", network=name)
        if ok:
            self._rest(None)
            box.player.say(f"On the Wi-Fi {name} now", 10000)
        else:
            self.error = f"Couldn't join {name}" + (": is the password right?" if password else "")
            self._ours()

    # -- what it does by itself

    def _free(self):
        """Nobody is watching, or busy in the menu: the radio may be taken."""
        return (box.player.session.get("state") not in ("playing", "paused") and not (box.menu and box.menu.is_open)
                and not (box.apps and box.apps.active))

    def watch(self):
        """Background: our Wi-Fi comes on when the black screen has been without any for a moment. The router may
        only have been slower than us (a power cut): every few minutes we look for the known ones."""
        threading.Thread(target=names, daemon=True, name="hotspot-dns").start()
        if re.search(r"Mode\s+ap\b", iwctl("device", "wlan0", "show")):
            self._theirs()                       # left on by a tvd that was restarted
        lost = None
        while True:
            time.sleep(1)
            try:
                t = time.monotonic()
                if self.stage == "on":
                    if t - self.asked > self.AGAIN and not self.alone and self._free() and wifi_networks(False) \
                            and self._take("looking", "on"):
                        self._theirs()
                        self._rest(None) if self._found() else self._ours()
                elif self.stage is None:
                    lost = None if NET.get("addr") or not self._free() else lost or t
                    if lost and t - lost >= self.AFTER:
                        lost = None
                        self.begin("no Wi-Fi")
            except Exception as e:  # noqa: BLE001 — the watcher must outlive a bad iwctl
                event("net.error", error=f"{type(e).__name__}: {e}")
                time.sleep(10)

    # -- what it shows

    def view(self):
        """For the setup page, which asks every 2 s while it's open."""
        self.asked = time.monotonic()
        return {"stage": self.stage, "networks": self.networks, "target": self.target, "error": self.error}

    def sign(self):
        """For the TV, while the radio is ours: (a heading, the QR codes: what each says, and two lines)."""
        if self.stage in ("starting", "looking", "joining"):
            return f"Joining {self.target}…" if self.stage == "joining" else "Looking for Wi-Fi…", ()
        if self.stage == "on":
            return (f"{self.error} Try again with your phone" if self.error else
                    "No Wi-Fi: your phone is still the remote" if self.alone else "No Wi-Fi yet: with your phone, give the TV yours, or use the TV without",
                    ((f"WIFI:T:WPA;S:{self.name};P:{self.password};;", "1. Scan to join this Wi-Fi", f"{self.name}   ·   password: {self.password}"),
                     (f"http://{OWN_IP}", "2. Scan to open the page", f"on most phones it opens by itself   ·   {OWN_IP}")))


def name_answer(q):
    """The DNS answer to question q: whatever the name, it's us (an IPv4 address; we have no others)."""
    end = 12
    while q[end]:
        end += q[end] + 1
    v4 = q[end + 1:end + 3] == b"\0\1"
    return (q[:2] + b"\x81\x80\0\1" + (b"\0\1" if v4 else b"\0\0") + b"\0\0\0\0" + q[12:end + 5]
            + (b"\xc0\x0c\0\1\0\1\0\0\0\1\0\4" + socket.inet_aton(OWN_IP) if v4 else b""))


def names(addr=(OWN_IP, 53)):
    """Background: the phone looks for the internet, finds us, and opens our page by itself ("sign in to this Wi-Fi").
    Only on our own Wi-Fi's address."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.setsockopt(socket.IPPROTO_IP, 15, 1)   # IP_FREEBIND: the address is there only while our Wi-Fi is on
        try:
            s.bind(addr)
        except OSError as e:                     # the page is still there, by its number
            return event("hotspot.no_dns", error=str(e))
        while True:
            try:
                q, who = s.recvfrom(1500)
                s.sendto(name_answer(q), who)
            except (OSError, IndexError):        # not a question, or the phone has gone
                pass
