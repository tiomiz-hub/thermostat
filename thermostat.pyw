"""Always-on-top desktop widget for home heating, run through Home Assistant.

Heating: the room's "Rankinė temperatūra" (manual temperature) in Home Assistant. Pick the
temperature and how long, press Įjungti; HA sets the Synco gas setpoint and the AC target, and puts
everything back (Auto, old setpoints) when the time is up. Air conditioner: the room's HA climate entity.

Double-click to run. Click the room name to switch rooms; right-click for options.
Settings live in %APPDATA%\\ThermostatWidget\\config.json; the HA access token is encrypted
with Windows DPAPI so only your Windows account can decrypt it.
"""

import base64
import ctypes
import ctypes.wintypes
import json
import os
import queue
import re
import ssl
import sys
import threading
import time
import colorsys
import hashlib
import subprocess
import unicodedata
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from tkinter import ttk

# Raise this when you push a change: other PCs update when GitHub has a higher number.
__version__ = "2.0.3"

UPDATE_REPO = "tiomiz-hub/thermostat"
UPDATE_BRANCH = "main"

# --- Settings ---------------------------------------------------------------

DEFAULTS = {
    "ha_url": "http://192.168.0.110:8123",
    "ha_token": None,      # long-lived access token, DPAPI-encrypted
    "room": "tomo",        # key from ROOMS below
    "room_icons": {},      # optional {room name: image path}; otherwise icons/<room name>.png is used
    "panel_color": None,   # widget background picked from the menu (None = default dark)
    "refresh_seconds": 15,
    "save_delay_ms": 800,
    "topmost": True,
    "alpha": 0.96,
    "collapsed": {},
    "x": None,
    "y": None,
}

# Rooms that have the Home Assistant "Rankinė temperatūra" controls:
# key (HA helper prefix), name, Synco entity part, climate entity (None = no AC), AC automation switch,
# dashboard view path.
ROOMS = [
    ("svetaine", "Svetainė ir virtuvė", "svetaine_virtuve", "climate.svetaines_kondicionierius",
     "input_boolean.svetaine_kond_automatika", "svetaine"),
    ("miegamasis", "Miegamasis", "miegamasis", "climate.bedroom_1_bedroom_air_conditioner",
     "input_boolean.miegamasis_ac_automatika", "miegamasis"),
    ("tomo", "Tomo kambarys", "tomo_kambarys", "climate.tomo_darbo_kambarys_room_air_conditioner",
     "input_boolean.tomo_ac_automatika", "tomo"),
    ("gabriele", "Gabrielės Cozy Place", "gabrieles_cozy_place",
     "climate.gabriele_cozy_space_gabriele_air_conditioner", "input_boolean.gabriele_ac_automatika", "gabriele"),
    ("vonia", "Vonia", "vonia", None, None, "vonia"),
]
ROOM_BY_KEY = {r[0]: r for r in ROOMS}
DASHBOARD = "namu-sildymas"
DURATIONS = ("1 h", "2 h", "4 h", "8 h", "Iki laiko")
SLOT_AC = {"komforto": "comfort", "precomforto": "precomfort", "ekonomijos": "economy"}
EMPTY = ("", "unknown", "unavailable", None)

CONFIG_DIR = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")), "ThermostatWidget")
CONFIG_PATH = os.path.join(CONFIG_DIR, "config.json")
STARTUP_DIR = os.path.join(os.environ.get("APPDATA", ""), r"Microsoft\Windows\Start Menu\Programs\Startup")
STARTUP_FILE = os.path.join(STARTUP_DIR, "ThermostatWidget.cmd")


def _icon_key(name):
    """'Gabrielės Cozy Place' -> 'gabrieles_cozy_place' (accents dropped, case and spacing ignored)."""
    plain = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "_", plain.lower()).strip("_")


def load_config():
    cfg = dict(DEFAULTS)
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            cfg.update(json.load(f))
    except (OSError, ValueError):
        pass
    # A saved icon list would otherwise hide icons added to DEFAULTS later; saved entries still win.
    cfg["room_icons"] = {**DEFAULTS["room_icons"], **(cfg.get("room_icons") or {})}
    if cfg.get("room") not in ROOM_BY_KEY:
        # settings from version 1 remember the room by its name
        old = _icon_key(cfg.get("room_name") or "")
        cfg["room"] = next((r[0] for r in ROOMS if _icon_key(r[1]) == old), DEFAULTS["room"])
    return cfg


ICONS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")
ICON_EXTS = (".png", ".gif")  # what tk.PhotoImage can open


def find_room_icon(room_name):
    """Image in the icons folder whose file name matches the room name, or None."""
    key = _icon_key(room_name or "")
    try:
        files = os.listdir(ICONS_DIR)
    except OSError:
        return None
    for fname in files:
        stem, ext = os.path.splitext(fname)
        if ext.lower() in ICON_EXTS and key and _icon_key(stem) == key:
            return os.path.join(ICONS_DIR, fname)
    return None


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    os.replace(tmp, CONFIG_PATH)


# --- Self-update from GitHub ------------------------------------------------
# On start the widget fetches thermostat.pyw from UPDATE_REPO. If its __version__ is higher it
# replaces this file (keeping thermostat.pyw.bak), syncs the icons folder and restarts.
# Offline or any error: it just carries on with the current version.
# Config keys: "auto_update" (default true), "update_token" (only needed for a private repo).

def _version_tuple(text):
    return tuple(int(p) for p in re.findall(r"\d+", text))


def _github_get(path, token, raw=True, timeout=5):
    url = f"https://api.github.com/repos/{UPDATE_REPO}/{path}"
    headers = {"Accept": "application/vnd.github.raw" if raw else "application/vnd.github+json",
               "User-Agent": "ThermostatWidget-updater"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers), timeout=timeout) as r:
        return r.read()


def _git_blob_sha(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def _sync_icons(token):
    """Download icons that are new or changed on GitHub (git's blob hash tells which)."""
    tree = json.loads(_github_get(f"git/trees/{UPDATE_BRANCH}?recursive=1", token, raw=False))
    for item in tree.get("tree", []):
        path = item.get("path", "")
        if item.get("type") != "blob" or not path.startswith("icons/") or ".." in path:
            continue
        local = os.path.join(os.path.dirname(ICONS_DIR), *path.split("/"))
        try:
            with open(local, "rb") as f:
                if _git_blob_sha(f.read()) == item.get("sha"):
                    continue
        except OSError:
            pass
        data = _github_get(f"contents/{urllib.parse.quote(path)}?ref={UPDATE_BRANCH}", token)
        os.makedirs(os.path.dirname(local), exist_ok=True)
        with open(local + ".tmp", "wb") as f:
            f.write(data)
        os.replace(local + ".tmp", local)


def check_for_update(cfg):
    """Returns True if this file was replaced by a newer version (the caller should restart)."""
    if not cfg.get("auto_update", True):
        return False
    token = cfg.get("update_token")
    try:
        new = _github_get(f"contents/thermostat.pyw?ref={UPDATE_BRANCH}", token)
        m = re.search(rb'^__version__ = "([^"]+)"', new, re.M)
        if not m or _version_tuple(m.group(1).decode()) <= _version_tuple(__version__):
            return False
        compile(new, "thermostat.pyw", "exec")  # never install a broken download
        try:
            _sync_icons(token)
        except Exception:
            pass  # icons are a nice-to-have; the script update still goes ahead
        me = os.path.abspath(__file__)
        with open(me, "rb") as f:
            old = f.read()
        with open(me + ".bak", "wb") as f:
            f.write(old)
        with open(me + ".tmp", "wb") as f:
            f.write(new)
        os.replace(me + ".tmp", me)
        return True
    except Exception:
        return False


def restart():
    subprocess.Popen([sys.executable, os.path.abspath(__file__)] + sys.argv[1:],
                     cwd=os.path.dirname(os.path.abspath(__file__)))
    sys.exit(0)


# --- Windows DPAPI (password encryption tied to the Windows user) -----------

class _Blob(ctypes.Structure):
    _fields_ = [("cbData", ctypes.wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]


def _blob(data):
    buf = ctypes.create_string_buffer(data, len(data))
    return _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), buf


def _crypt(fn, data):
    blob_in, _keep = _blob(data)
    blob_out = _Blob()
    if not fn(ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)):
        raise ctypes.WinError()
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def protect(text):
    return base64.b64encode(_crypt(ctypes.windll.crypt32.CryptProtectData, text.encode("utf-8"))).decode()


def unprotect(token):
    return _crypt(ctypes.windll.crypt32.CryptUnprotectData, base64.b64decode(token)).decode("utf-8")



# --- Home Assistant client --------------------------------------------------

class AuthError(Exception):
    pass


class HAError(Exception):
    pass


class OfflineError(HAError):
    """Home Assistant could not be reached at all (network down, timeout, wrong address)."""


_TIME_RE = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


class HA:
    """Minimal Home Assistant REST API client (long-lived access token)."""

    def __init__(self, url, token, timeout=8):
        self.url = url.rstrip("/")
        self.token = token
        self.timeout = timeout
        self._ctx = ssl._create_unverified_context() if self.url.startswith("https") else None

    def _req(self, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + path, data=data, method=method, headers={
            "Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._ctx) as r:
                raw = r.read()
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                raise AuthError("Home Assistant nepriėmė rakto (neteisingas arba ištrintas)") from None
            if e.code == 404:
                return None
            text = e.read().decode("utf-8", "replace").strip()
            raise HAError(f"HA {e.code}: {text[:200]}") from None
        except (urllib.error.URLError, OSError) as e:
            reason = getattr(e, "reason", e)
            raise OfflineError(str(reason)) from None
        return json.loads(raw) if raw else None

    def check(self):
        return self._req("GET", "/api/")

    def state(self, entity_id):
        return self._req("GET", "/api/states/" + entity_id)

    def states(self, entity_ids):
        return {e: self.state(e) for e in entity_ids if e}

    def call(self, domain, service, **data):
        # Service calls can wait for the device (cloud AC, Synco), so they get a longer timeout.
        old, self.timeout = self.timeout, max(self.timeout, 25)
        try:
            return self._req("POST", f"/api/services/{domain}/{service}", data)
        finally:
            self.timeout = old


def room_entities(key):
    _, _, s, climate, ac_auto, _ = ROOM_BY_KEY[key]
    ids = {
        "on": f"input_boolean.{key}_rankine",
        "temp": f"input_number.{key}_rankine_temp",
        "dur": f"input_select.{key}_rankine_trukme",
        "until": f"input_datetime.{key}_rankine_iki",
        "later": f"input_boolean.{key}_rankine_su_pradzia",
        "from": f"input_datetime.{key}_rankine_nuo",
        "start": f"input_datetime.{key}_rankine_pradzia",
        "end": f"input_datetime.{key}_rankine_pabaiga",
        "backup": f"input_text.{key}_rankine_atsarga",
        "room_temp": f"sensor.synco_{s}_temperatura",
        "mode_now": f"sensor.synco_{s}_rezimas_dabar",
        "outdoor": "sensor.synco_lauko_temperatura",
    }
    if climate:
        ids.update(use_ac=f"input_boolean.{key}_rankine_ac", climate=climate, ac_auto=ac_auto)
    return ids


def read_room(ha, key):
    """Everything the widget shows for one room, as {name: state dict or None}."""
    ids = room_entities(key)
    got = ha.states(ids.values())
    data = {name: got.get(eid) for name, eid in ids.items()}
    if data.get("on") is None:
        raise HAError("Home Assistant neturi šio kambario rankinės temperatūros valdiklių")
    backup = (data["backup"] or {}).get("state")
    if backup not in EMPTY:  # active: also read the setpoints that are being held
        try:
            slot = json.loads(backup).get("sl")
        except ValueError:
            slot = None
        s = ROOM_BY_KEY[key][2]
        if slot:
            data["gas"] = ha.state(f"number.synco_{s}_{slot}_uzduotis")
            if ROOM_BY_KEY[key][3] and slot in SLOT_AC:
                data["ac_target"] = ha.state(f"input_number.{key}_ac_{SLOT_AC[slot]}")
    return data


def _st(data, name):
    return (data.get(name) or {}).get("state")


def _num(data, name):
    try:
        return float(_st(data, name))
    except (TypeError, ValueError):
        return None


def _ts(data, name):
    """Timestamp of an input_datetime with date (its 'timestamp' attribute is local-time based)."""
    try:
        return float((data.get(name) or {}).get("attributes", {}).get("timestamp"))
    except (TypeError, ValueError):
        return None


# --- Look (Samsung AC remote style) -----------------------------------------

DEFAULT_BG = "#1e2127"
BG = DEFAULT_BG
PANEL = "#272b33"
BORDER = "#3a3f4a"
FG = "#e6e6e6"
MUTED = "#8a909c"
ACCENT = "#3d8bfd"
ON_COLOR = "#2ecc71"
OFF_COLOR = "#e74c3c"
WARN = OFF_COLOR
HEAT = "#ff9f43"
DIM = MUTED


def _rgb(color):
    c = color.lstrip("#")
    return tuple(int(c[i:i + 2], 16) for i in (0, 2, 4))


def _shift(color, *delta):
    return "#" + "".join(f"{min(255, max(0, v + d)):02x}" for v, d in zip(_rgb(color), delta))


def make_palette(bg):
    """Panel colours derived from one background colour (the default reproduces the Samsung look)."""
    bg = (bg or DEFAULT_BG).lower()
    if bg == DEFAULT_BG:
        return {"BG": bg, "PANEL": "#272b33", "BORDER": "#3a3f4a", "FG": "#e6e6e6", "MUTED": "#8a909c"}
    r, g, b = _rgb(bg)
    if (0.299 * r + 0.587 * g + 0.114 * b) / 255 > 0.55:  # light colour: darker panels, dark text
        return {"BG": bg, "PANEL": _shift(bg, -16, -16, -16), "BORDER": _shift(bg, -45, -45, -45),
                "FG": "#1e2127", "MUTED": "#5b616c"}
    return {"BG": bg, "PANEL": _shift(bg, 9, 10, 12), "BORDER": _shift(bg, 28, 30, 35),
            "FG": "#e6e6e6", "MUTED": "#8a909c"}


def set_palette(bg):
    """Switch the module colours; returns {old colour: new colour} for recolouring live widgets."""
    global BG, PANEL, BORDER, FG, MUTED, DIM
    old = {"BG": BG, "PANEL": PANEL, "BORDER": BORDER, "FG": FG, "MUTED": MUTED}
    new = make_palette(bg)
    BG, PANEL, BORDER, FG, MUTED = new["BG"], new["PANEL"], new["BORDER"], new["FG"], new["MUTED"]
    DIM = MUTED
    return {old[k].lower(): new[k] for k in old}


_COLOR_OPTIONS = ("bg", "fg", "highlightbackground", "highlightcolor", "activebackground",
                  "activeforeground", "selectcolor", "insertbackground")


def safe_panel_color(bg):
    """Nudge bg by a shade if its palette would reuse a fixed colour (accent, heat, ...): the live
    recolouring maps colours by value, so a clash would repaint those widgets too."""
    reserved = {c.lower() for c in (ACCENT, ON_COLOR, OFF_COLOR, HEAT, "#ffffff", "#000000", "#666666")}
    bg = bg.lower()
    for _ in range(16):
        pal = make_palette(bg)
        if bg == DEFAULT_BG or (len(set(pal.values())) == 5 and not reserved & set(pal.values())):
            return bg
        r, g, b = _rgb(bg)
        bg = "#%02x%02x%02x" % (r, g, b + 1 if b < 255 else b - 1)
    return bg


def recolor(widget, mapping):
    """Apply {old colour: new colour} to a widget tree (only colours from the palette change)."""
    if getattr(widget, "_no_recolor", False):
        return
    for opt in _COLOR_OPTIONS:
        try:
            value = str(widget.cget(opt)).lower()
        except tk.TclError:
            continue
        if value in mapping:
            widget.config(**{opt: mapping[value]})
    if isinstance(widget, FlatButton):
        widget._bg = mapping.get(widget._bg.lower(), widget._bg)
        widget.config(bg=widget._bg)
    for child in widget.winfo_children():
        recolor(child, mapping)


class Tooltip:
    """Small hint shown under a widget while the mouse rests on it. Change .text any time."""

    DELAY_MS = 400

    def __init__(self, widget, text=""):
        self.widget, self.text = widget, text
        self.win = self.job = None
        widget.bind("<Enter>", self._schedule, add="+")
        widget.bind("<Leave>", self._hide, add="+")
        widget.bind("<ButtonPress>", self._hide, add="+")

    def _schedule(self, _=None):
        self._hide()
        self.job = self.widget.after(self.DELAY_MS, self._show)

    def _show(self):
        self.job = None
        if not self.text or not self.widget.winfo_exists():
            return
        self.win = tk.Toplevel(self.widget)
        self.win.overrideredirect(True)
        self.win.attributes("-topmost", True)  # above the widget even when it is always-on-top
        tk.Label(self.win, text=self.text, bg=PANEL, fg=FG, font=("Segoe UI", 8), justify="left",
                 padx=8, pady=4, highlightthickness=1, highlightbackground=BORDER).pack()
        self.win.update_idletasks()
        w, h = self.win.winfo_reqwidth(), self.win.winfo_reqheight()
        sw, sh = self.win.winfo_screenwidth(), self.win.winfo_screenheight()
        x = min(self.widget.winfo_rootx(), sw - w - 4)  # the widget usually sits at the screen edge
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        if y + h > sh:
            y = self.widget.winfo_rooty() - h - 4
        self.win.geometry(f"+{max(0, x)}+{y}")

    def _hide(self, _=None):
        if self.job:
            self.widget.after_cancel(self.job)
            self.job = None
        if self.win:
            self.win.destroy()
            self.win = None


class FlatButton(tk.Label):
    """Label-based button so colors render properly on Windows."""

    def __init__(self, master, text, command, bg=None, fg=None, font=("Segoe UI", 9), **kw):
        bg, fg = bg or PANEL, fg or FG  # resolved now: the palette can change at runtime
        super().__init__(master, text=text, bg=bg, fg=fg, font=font, cursor="hand2", **kw)
        self._bg = bg
        self._command = command
        self.bind("<Button-1>", lambda e: self._command())
        self.bind("<Enter>", lambda e: self.config(bg=self._hover()))
        self.bind("<Leave>", lambda e: self.config(bg=self._bg))

    def _hover(self):
        c = self._bg.lstrip("#")
        r, g, b = (min(255, int(c[i:i + 2], 16) + 25) for i in (0, 2, 4))
        return f"#{r:02x}{g:02x}{b:02x}"

    def set_colors(self, bg, fg=None):
        self._bg = bg
        self.config(bg=bg, fg=fg or FG)


def apply_dark_ttk(root):
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure("TCombobox", fieldbackground=PANEL, background=PANEL, foreground=FG, arrowcolor=FG)
    style.map("TCombobox", fieldbackground=[("readonly", PANEL)], foreground=[("readonly", FG)],
              selectbackground=[("readonly", PANEL)], selectforeground=[("readonly", FG)])



# --- Widget -----------------------------------------------------------------

def _fmt_time(ts, with_day=None):
    t = time.localtime(ts)
    if with_day is None:
        with_day = time.strftime("%Y-%m-%d", t) != time.strftime("%Y-%m-%d")
    return time.strftime("%m-%d %H:%M" if with_day else "%H:%M", t)


def _deg(v):
    return "--°" if v is None else f"{v:.1f}°".replace(".0°", "°")


class Widget:
    """One always-on-top window: heating (HA manual temperature) on top, air conditioner below."""

    def __init__(self, root):
        self.root = root
        self.cfg = load_config()
        set_palette(self.cfg.get("panel_color"))  # before any widget is built
        self.ha = None
        self.tasks = queue.Queue()
        self.data = {}              # last read of the current room
        self.pending_temp = None    # wanted temperature not yet sent to HA
        self.save_job = None
        self.refresh_job = None
        self.color_win = None
        self.time_win = None
        self._icons = {}

        root.title("Climate")
        root.overrideredirect(True)
        root.attributes("-topmost", bool(self.cfg["topmost"]))
        root.attributes("-alpha", float(self.cfg["alpha"]))
        root.configure(bg=BG)
        apply_dark_ttk(root)
        self.topmost_var = tk.BooleanVar(value=bool(self.cfg["topmost"]))
        self.startup_var = tk.BooleanVar()
        self.alpha_var = tk.DoubleVar(value=float(self.cfg["alpha"]))
        if self.cfg["x"] is not None:
            root.geometry(f"+{self.cfg['x']}+{self.cfg['y']}")
        else:
            root.geometry(f"+{root.winfo_screenwidth() - 300}+60")

        self.outer = tk.Frame(root, bg=BG, padx=12, pady=10, highlightthickness=1, highlightbackground=BORDER)
        self.outer.pack(fill="both", expand=True)
        tk.Frame(self.outer, bg=BG, width=250, height=0).pack()  # keeps both sections the same width

        # heating section
        header = tk.Frame(self.outer, bg=BG)
        header.pack(fill="x")
        self.heat_dot = tk.Label(header, text="●", bg=BG, fg=MUTED, font=("Segoe UI", 10))
        self.heat_dot.pack(side="left")
        self.title = tk.Label(header, text=self._room()[1] + "  ▾", bg=BG, fg=FG,
                              font=("Segoe UI Semibold", 10), cursor="hand2")
        self.title.pack(side="left", padx=(4, 0))
        self.title.bind("<Button-1>", self._room_menu)
        self.heat_toggle = FlatButton(header, "▴", lambda: self.toggle_section("heat"), bg=BG, fg=MUTED, padx=4)
        self.heat_toggle.pack(side="right")
        tk.Label(header, text="ŠILDYMAS", bg=BG, fg=MUTED, font=("Segoe UI", 7)).pack(side="right", padx=4)

        self.heat_body = tk.Frame(self.outer, bg=BG)
        temp = self.temp_row = tk.Frame(self.heat_body, bg=BG)
        temp.pack(fill="x", pady=(8, 0))
        FlatButton(temp, "−", lambda: self.nudge(-0.5), font=("Segoe UI", 18), width=3).pack(side="left")
        mid = tk.Frame(temp, bg=BG)
        mid.pack(side="left", expand=True)
        num = tk.Frame(mid, bg=BG)
        num.pack()
        self.room_icon = tk.Label(num, bg=BG)  # optional picture per room (see "room_icons")
        self.setpoint = tk.Label(num, text="--°", bg=BG, fg=FG, font=("Segoe UI Light", 30))
        self.setpoint.pack(side="left")
        self._update_room_icon(self._room()[1])
        self.actual = tk.Label(mid, text="kambaryje --°", bg=BG, fg=MUTED, font=("Segoe UI", 8))
        self.actual.pack()
        FlatButton(temp, "+", lambda: self.nudge(0.5), font=("Segoe UI", 18), width=3).pack(side="right")

        # settings for the next (or current) manual period
        self.setup = tk.Frame(self.heat_body, bg=BG)
        self.setup.pack(fill="x")
        tk.Label(self.setup, text="TRUKMĖ", bg=BG, fg=MUTED, font=("Segoe UI", 7)).pack(anchor="w", pady=(10, 2))
        self.dur_row = tk.Frame(self.setup, bg=BG)
        self.dur_row.pack(fill="x")
        self.dur_btns = {}
        for i, d in enumerate(DURATIONS):
            text = "Iki…" if d == "Iki laiko" else d
            b = FlatButton(self.dur_row, text, lambda d=d: self.set_duration(d), pady=4)
            b.grid(row=0, column=i, sticky="ew", padx=1)
            self.dur_row.columnconfigure(i, weight=1, uniform="d")
            self.dur_btns[d] = b
        self.opt_row = tk.Frame(self.setup, bg=BG)
        self.opt_row.pack(fill="x", pady=(6, 0))
        self.later_btn = FlatButton(self.opt_row, "Pradėti dabar", self.pick_start, pady=4)
        self.later_btn.grid(row=0, column=0, sticky="ew", padx=1)
        self.opt_row.columnconfigure(0, weight=1, uniform="o")
        Tooltip(self.later_btn, "Kada įsijungti: dabar arba nuo pasirinkto laiko")

        # AC choice is wanted both before and during a manual period
        self.ac_row = tk.Frame(self.heat_body, bg=BG)
        self.ac_row.pack(fill="x", pady=(6, 0))
        self.use_ac_btn = FlatButton(self.ac_row, "☐  Naudoti AC", self.toggle_use_ac, bg=BG, fg=MUTED,
                                     anchor="w", padx=2, pady=2)
        self.use_ac_btn.pack(anchor="w")
        Tooltip(self.use_ac_btn, "Įjungta: dujos = norima −1°, AC šildo iki norimos.\n"
                                 "Išjungta: šildo tik dujos (užduotis = norima).")

        self.override = tk.Label(self.heat_body, text="", bg=BG, fg=FG, font=("Segoe UI", 9),
                                 wraplength=240, justify="left")
        self.action_row = tk.Frame(self.heat_body, bg=BG)
        self.action_row.pack(fill="x", pady=(8, 0))
        self.start_btn = FlatButton(self.action_row, "▶  Įjungti", self.start_manual, bg=ACCENT, fg="#ffffff",
                                    font=("Segoe UI Semibold", 10), pady=6)
        self.extend_btn = FlatButton(self.action_row, "+1 h", self.extend, font=("Segoe UI Semibold", 10), pady=6)
        self.stop_btn = FlatButton(self.action_row, "■  Baigti", self.stop_manual, font=("Segoe UI Semibold", 10),
                                   pady=6)
        self.status = tk.Label(self.heat_body, text="jungiamasi…", bg=BG, fg=MUTED, font=("Segoe UI", 8),
                               wraplength=240, justify="left")
        self.status.pack(anchor="w", pady=(6, 0))
        self._show_action(False)
        self.heat_header = header

        tk.Frame(self.outer, bg=BORDER, height=1).pack(fill="x", pady=10)

        self.ac = ACSection(self, self.outer)

        for w in (self.outer, header, self.heat_dot, self.heat_body, temp, mid, num, self.room_icon, self.setpoint,
                  self.actual, self.status, self.override, self.ac.header, self.ac.dot):
            w.bind("<ButtonPress-1>", self._drag_start, add="+")
            w.bind("<B1-Motion>", self._drag_move, add="+")
            w.bind("<ButtonRelease-1>", self._drag_end, add="+")
        root.bind_all("<Button-3>", self._menu)
        root.protocol("WM_DELETE_WINDOW", self.quit_app)

        collapsed = self.cfg.get("collapsed", {})
        self._set_section("heat", not collapsed.get("heat"))
        self._set_section("ac", not collapsed.get("ac"))

        threading.Thread(target=self._worker, daemon=True).start()
        root.after(50, self._start)

    def _room(self):
        return ROOM_BY_KEY[self.cfg["room"]]

    # -- sections --

    def toggle_section(self, key):
        shown = bool((self.heat_body if key == "heat" else self.ac.body).winfo_ismapped())
        self._set_section(key, not shown)
        self.cfg.setdefault("collapsed", {})[key] = shown
        save_config(self.cfg)

    def _set_section(self, key, show):
        body, header, toggle = ((self.heat_body, self.heat_header, self.heat_toggle) if key == "heat"
                                else (self.ac.body, self.ac.header, self.ac.toggle))
        if show:
            body.pack(fill="x", after=header)
        else:
            body.pack_forget()
        toggle.config(text="▴" if show else "▾")

    # -- background work: one thread, results handed back to Tk via after() --

    def _worker(self):
        while True:
            fn, done = self.tasks.get()
            try:
                result, err = fn(), None
            except Exception as e:  # report every failure to the UI
                result, err = None, e
            try:
                self.root.after(0, done, result, err)
            except RuntimeError:  # main loop already gone
                return

    def run(self, fn, done=None):
        self.tasks.put((fn, done or self._after_action))

    def _after_action(self, _, err):
        if err:
            self._show_error(err)
            return
        self.root.after(1500, self.refresh)  # HA scripts need a moment

    def call(self, domain, service, **data):
        """Call an HA service in the background, then refresh."""
        if not self.ha:
            return
        ha = self.ha
        self.status.config(text="Siunčiama…", fg=MUTED)
        self.run(lambda: ha.call(domain, service, **data))

    def run_script(self, name):
        """Start an HA script without waiting for it: writing to Synco can take up to a minute."""
        self.call("script", "turn_on", entity_id=f"script.{name}", variables={"raktas": self.cfg["room"]})

    # -- login --

    def _start(self):
        token = self.cfg.get("ha_token")
        if not token:
            self._ask_login()
            return
        try:
            self.ha = HA(self.cfg["ha_url"], unprotect(token))
        except OSError:
            self._ask_login("Išsaugoto rakto nepavyko perskaityti.")
            return
        self._after_login()

    def _after_login(self):
        if self.cfg.pop("boost", None):  # version 1 held a room itself and did not get to undo it
            save_config(self.cfg)
            self.status.config(text="Ankstesnė versija paliko kambarį su savo temperatūra – "
                                    "patikrink jo režimą HA (turi būti Auto).", fg=WARN)
        self.refresh()
        self.ac.refresh_from(self.data)

    def _ask_login(self, message=""):
        win = tk.Toplevel(self.root, bg=BG)
        win.title("Home Assistant prisijungimas")
        win.attributes("-topmost", True)
        win.resizable(False, False)
        body = tk.Frame(win, bg=BG, padx=14, pady=12)
        body.pack()
        lbl = dict(bg=BG, fg=FG, font=("Segoe UI", 9))
        ent = dict(bg=PANEL, fg=FG, insertbackground=FG, relief="flat", width=44)
        tk.Label(body, text="Home Assistant adresas", **lbl).grid(row=0, column=0, sticky="w")
        url = tk.Entry(body, **ent)
        url.insert(0, self.cfg["ha_url"])
        url.grid(row=1, column=0, pady=(2, 0), ipady=3, sticky="ew")
        tk.Label(body, text="Ilgalaikis prieigos raktas (Long-lived access token)", **lbl).grid(
            row=2, column=0, sticky="w", pady=(8, 0))
        tok = tk.Entry(body, show="•", **ent)
        tok.grid(row=3, column=0, pady=(2, 0), ipady=3, sticky="ew")
        tk.Label(body, text="HA: tavo profilis → Security → Long-lived access tokens → Create token.\n"
                            "Nukopijuok jį čia (raktas saugomas užšifruotas tik šiam Windows vartotojui).",
                 bg=BG, fg=MUTED, font=("Segoe UI", 8), justify="left").grid(row=4, column=0, sticky="w", pady=(4, 0))
        info = tk.Label(body, text=message, bg=BG, fg=WARN, font=("Segoe UI", 8), wraplength=320, justify="left")
        info.grid(row=5, column=0, sticky="w", pady=(6, 0))
        btns = tk.Frame(body, bg=BG)
        btns.grid(row=6, column=0, sticky="ew", pady=(6, 0))
        FlatButton(btns, "Atidaryti HA profilį", lambda: webbrowser.open(
            url.get().strip().rstrip("/") + "/profile/security"), padx=10, pady=4).pack(side="left")
        ok = FlatButton(btns, "Prisijungti", None, bg=ACCENT, fg="#ffffff", padx=16, pady=4)
        ok.pack(side="right")
        busy = [False]

        def submit(_=None):
            if busy[0]:
                return
            u, t = url.get().strip().rstrip("/"), tok.get().strip()
            if not t:
                info.config(text="Įklijuok raktą.", fg=WARN)
                return
            ha = HA(u, t)
            busy[0] = True
            info.config(text="Tikrinama…", fg=MUTED)

            def done(_, err):
                busy[0] = False
                if not win.winfo_exists():
                    return
                if err:
                    info.config(text=str(err), fg=WARN)
                    return
                self.cfg["ha_url"], self.cfg["ha_token"] = u, protect(t)
                save_config(self.cfg)
                self.ha = ha
                win.destroy()
                self._after_login()

            self.run(ha.check, done)

        ok._command = submit
        tok.bind("<Return>", submit)
        win.protocol("WM_DELETE_WINDOW", win.destroy)
        tok.focus_set()

    # -- rooms --

    def _room_menu(self, e):
        m = self._new_menu()
        m.selected = tk.StringVar(m, self.cfg["room"])  # kept on the menu so it isn't garbage-collected
        for key, name, *_ in ROOMS:
            m.add_radiobutton(label=name, value=key, variable=m.selected, command=lambda k=key: self.select_room(k))
        m.tk_popup(e.x_root, e.y_root)

    def select_room(self, key):
        if self.save_job:  # don't send a pending change to the wrong room
            self.root.after_cancel(self.save_job)
            self.save_job = None
        self.pending_temp = None
        self.cfg["room"] = key
        save_config(self.cfg)
        name = self._room()[1]
        self.title.config(text=name + "  ▾")
        self._update_room_icon(name)
        self.data = {}
        self.setpoint.config(text="--°", fg=FG)
        self.actual.config(text="kambaryje --°")
        self.status.config(text="kraunama…", fg=MUTED)
        self.ac.room_changed()
        self.refresh()

    # -- reading --

    def refresh(self):
        if self.refresh_job:
            self.root.after_cancel(self.refresh_job)
        self.refresh_job = self.root.after(self.cfg["refresh_seconds"] * 1000, self.refresh)
        if not self.ha:
            return
        ha, key = self.ha, self.cfg["room"]
        self.run(lambda: (key, read_room(ha, key)), self._on_read)

    def _on_read(self, result, err):
        if err:
            self._show_error(err)
            return
        key, d = result
        if key != self.cfg["room"]:
            return  # answer for a room we already switched away from
        self.data = d
        self.heat_dot.config(fg=HEAT)
        on = _st(d, "on") == "on"
        active = _st(d, "backup") not in EMPTY
        now = time.time()

        # big number: the wanted temperature
        if self.pending_temp is None:
            t = _num(d, "temp")
            self.setpoint.config(text=_deg(t), fg=FG if on else MUTED)
        mode = _st(d, "mode_now")
        room_t = _num(d, "room_temp")
        self.actual.config(text=f"kambaryje {_deg(room_t)}" + (f" · {mode}" if mode not in EMPTY else ""))

        # duration / start
        dur = _st(d, "dur")
        for name, b in self.dur_btns.items():
            b.set_colors(ACCENT if name == dur else PANEL, "#ffffff" if name == dur else FG)
        until = (_st(d, "until") or "")[:5]
        self.dur_btns["Iki laiko"].config(text=f"Iki {until}" if dur == "Iki laiko" and until else "Iki…")
        later = _st(d, "later") == "on"
        start_at = (_st(d, "from") or "")[:5]
        self.later_btn.config(text=f"Pradėti nuo {start_at}" if later else "Pradėti dabar")
        self.later_btn.set_colors(ACCENT if later else PANEL, "#ffffff" if later else FG)

        # AC choice
        has_ac = "use_ac" in d
        if has_ac:
            self.ac_row.pack(fill="x", pady=(6, 0), before=self.action_row)
            use = _st(d, "use_ac") == "on"
            self.use_ac_btn.config(text="☑  Naudoti AC" if use else "☐  Naudoti AC")
            self.use_ac_btn.set_colors(BG, FG if use else MUTED)
        else:
            self.ac_row.pack_forget()

        # running / scheduled / off
        self._show_action(on)
        if on:
            self.setup.pack_forget()
            start, end = _ts(d, "start"), _ts(d, "end")
            t = _num(d, "temp")
            if active and end:
                left = max(0, int((end - now) // 60))
                line = f"🔥 {_deg(t)} iki {_fmt_time(end)}  (liko {left // 60} h {left % 60:02d} min)"
                parts = []
                gas = _num(d, "gas")
                if gas is not None:
                    parts.append(f"dujos {_deg(gas)}")
                if has_ac:
                    parts.append(f"AC {_deg(_num(d, 'ac_target'))}" if _st(d, "use_ac") == "on" else "AC nenaudojamas")
                if parts:
                    line += "\n" + " · ".join(parts)
            elif start and start > now:
                line = f"⏰ Suplanuota: {_deg(t)} nuo {_fmt_time(start)} iki {_fmt_time(end) if end else '?'}"
            else:
                line = "Įjungiama…"
            self.override.config(text=line)
            self.override.pack(anchor="w", pady=(8, 0), before=self.action_row)
        else:
            self.override.pack_forget()
            self.setup.pack(fill="x", after=self.temp_row)
        self.status.config(text="Atnaujinta " + time.strftime("%H:%M:%S"), fg=MUTED)
        self.ac.refresh_from(d)

    def _show_action(self, on):
        for b in (self.start_btn, self.extend_btn, self.stop_btn):
            b.grid_forget()
        for i in range(2):
            self.action_row.columnconfigure(i, weight=0, uniform="")
        if on:
            self.extend_btn.grid(row=0, column=0, sticky="ew", padx=1)
            self.stop_btn.grid(row=0, column=1, sticky="ew", padx=1)
            for i in range(2):
                self.action_row.columnconfigure(i, weight=1, uniform="a")
        else:
            self.start_btn.grid(row=0, column=0, columnspan=2, sticky="ew", padx=1)
            self.action_row.columnconfigure(0, weight=1)

    # -- actions --

    def nudge(self, delta):
        if not self.ha or not self.data:
            return
        base = self.pending_temp if self.pending_temp is not None else _num(self.data, "temp")
        if base is None:
            return
        self.pending_temp = min(max(round((base + delta) * 2) / 2, 15.0), 25.0)
        self.setpoint.config(text=_deg(self.pending_temp), fg=ACCENT)
        if self.save_job:
            self.root.after_cancel(self.save_job)
        self.save_job = self.root.after(self.cfg["save_delay_ms"], self._save_temp)

    def _save_temp(self):
        self.save_job = None
        value, self.pending_temp = self.pending_temp, None
        if value is None:
            return
        if self.data.get("temp"):  # show (and build further +/- on) the sent value until HA confirms it
            self.data["temp"] = dict(self.data["temp"], state=str(value))
        self.call("input_number", "set_value", entity_id=room_entities(self.cfg["room"])["temp"], value=value)

    def set_duration(self, dur):
        ids = room_entities(self.cfg["room"])
        if dur == "Iki laiko":
            self._ask_time("Iki kada?", (_st(self.data, "until") or "17:00")[:5],
                           lambda hhmm: self._set_until(ids, hhmm))
            return
        self.call("input_select", "select_option", entity_id=ids["dur"], option=dur)

    def _set_until(self, ids, hhmm):
        ha = self.ha

        def work():
            ha.call("input_datetime", "set_datetime", entity_id=ids["until"], time=hhmm + ":00")
            ha.call("input_select", "select_option", entity_id=ids["dur"], option="Iki laiko")
        self.run(work)

    def pick_start(self):
        ids = room_entities(self.cfg["room"])
        self._ask_time("Pradėti nuo", (_st(self.data, "from") or "08:00")[:5],
                       lambda hhmm: self._set_start(ids, hhmm), now_option=lambda: self.call(
                           "input_boolean", "turn_off", entity_id=ids["later"]))

    def _set_start(self, ids, hhmm):
        ha = self.ha

        def work():
            ha.call("input_datetime", "set_datetime", entity_id=ids["from"], time=hhmm + ":00")
            ha.call("input_boolean", "turn_on", entity_id=ids["later"])
        self.run(work)

    def toggle_use_ac(self):
        ids = room_entities(self.cfg["room"])
        if "use_ac" in ids:
            self.call("input_boolean", "toggle", entity_id=ids["use_ac"])

    def _flush_temp_then(self, fn):
        """A temperature still waiting for its debounce goes to HA first."""
        if self.save_job:
            self.root.after_cancel(self.save_job)
            self._save_temp()
        fn()

    def start_manual(self):
        self._flush_temp_then(lambda: self.run_script("rankine_ijungti"))

    def extend(self):
        self.run_script("rankine_pratesti")

    def stop_manual(self):
        self.run_script("rankine_baigti")

    def _ask_time(self, title, initial, on_ok, now_option=None):
        if self.time_win and self.time_win.winfo_exists():
            self.time_win.destroy()
        win = self.time_win = tk.Toplevel(self.root, bg=BG)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        body = tk.Frame(win, bg=BG, padx=10, pady=8, highlightthickness=1, highlightbackground=BORDER)
        body.pack()
        tk.Label(body, text=title, bg=BG, fg=FG, font=("Segoe UI", 9)).grid(row=0, column=0, columnspan=3, sticky="w")
        var = tk.StringVar(value=initial)
        ent = tk.Entry(body, textvariable=var, width=7, bg=PANEL, fg=FG, insertbackground=FG, relief="flat",
                       font=("Segoe UI", 12), justify="center")
        ent.grid(row=1, column=0, pady=(4, 0), ipady=2)
        msg = tk.Label(body, text="HH:MM", bg=BG, fg=MUTED, font=("Segoe UI", 8))
        msg.grid(row=2, column=0, columnspan=3, sticky="w")

        def ok(_=None):
            m = _TIME_RE.match(var.get().strip())
            if not m:
                msg.config(text="Laikas formatu HH:MM", fg=WARN)
                return
            win.destroy()
            on_ok(f"{int(m.group(1)):02d}:{m.group(2)}")

        FlatButton(body, "OK", ok, bg=ACCENT, fg="#ffffff", padx=10, pady=2).grid(row=1, column=1, padx=(6, 0),
                                                                                  pady=(4, 0))
        if now_option:
            FlatButton(body, "Dabar", lambda: (win.destroy(), now_option()), padx=8, pady=2).grid(
                row=1, column=2, padx=(4, 0), pady=(4, 0))
        FlatButton(body, "✕", win.destroy, bg=BG, fg=MUTED, padx=4).grid(row=0, column=2, sticky="e")
        ent.bind("<Return>", ok)
        ent.bind("<Escape>", lambda e: win.destroy())
        win.update_idletasks()
        x = self.root.winfo_rootx() + 12
        y = self.root.winfo_rooty() + self.setup.winfo_y() + 40
        win.geometry(f"+{x}+{y}")
        ent.focus_set()
        ent.select_range(0, "end")

    def _show_error(self, err, prefix=""):
        self.heat_dot.config(fg=OFF_COLOR)
        if isinstance(err, AuthError):
            self.ha = None
            self.status.config(text="Prisijungimas nepavyko", fg=WARN)
            self._ask_login(str(err))
            return
        if isinstance(err, OfflineError):
            text = f"Neprisijungta: Home Assistant nepasiekiamas ({err})"
        else:
            text = str(err) if isinstance(err, HAError) else f"{type(err).__name__}: {err}"
        self.status.config(text=prefix + text, fg=WARN)

    def quit_app(self):
        # nothing to undo here: Home Assistant ends the manual period on its own
        try:
            self.root.destroy()
        except tk.TclError:
            pass

    def _update_room_icon(self, room_name):
        path = self.cfg.get("room_icons", {}).get(room_name)
        if path and not os.path.isabs(path):
            path = os.path.join(os.path.dirname(os.path.abspath(__file__)), path)
        if not path or not os.path.exists(path):
            path = find_room_icon(room_name)
        img = None
        if path:
            if path not in self._icons:
                try:
                    self._icons[path] = tk.PhotoImage(file=path)
                except tk.TclError:
                    self._icons[path] = None  # missing/unreadable file: just no icon
            img = self._icons[path]
        if img:
            self.room_icon.config(image=img)
            self.room_icon.pack(side="left", padx=(0, 6), before=self.setpoint)
        else:
            self.room_icon.pack_forget()

    # -- window handling --

    def _drag_start(self, e):
        self._drag = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())

    def _drag_move(self, e):
        dx, dy = self._drag
        self.root.geometry(f"+{e.x_root - dx}+{e.y_root - dy}")

    def _drag_end(self, _):
        self.cfg["x"], self.cfg["y"] = self.root.winfo_x(), self.root.winfo_y()
        save_config(self.cfg)

    def _new_menu(self):
        return tk.Menu(self.root, tearoff=0, bg=PANEL, fg=FG, activebackground=ACCENT,
                       activeforeground="#ffffff", selectcolor=FG, bd=0)

    def _menu(self, e):
        if e.widget.winfo_toplevel() is not self.root:
            return  # right-clicks inside other windows
        m = self._new_menu()
        m.add_command(label="Atidaryti kambarį Home Assistant", command=lambda: webbrowser.open(
            f"{self.cfg['ha_url'].rstrip('/')}/{DASHBOARD}/{self._room()[5]}"))
        m.add_command(label="Atnaujinti dabar", command=self.refresh)
        m.add_separator()
        m.add_command(label="Pakeisti HA prisijungimą…", command=self._ask_login)
        self.startup_var.set(os.path.exists(STARTUP_FILE))
        m.add_checkbutton(label="Paleisti kartu su Windows", variable=self.startup_var, command=self._toggle_startup)
        m.add_checkbutton(label="Visada viršuje", variable=self.topmost_var, command=self._toggle_topmost)
        opacity = self._new_menu()
        for pct in (100, 96, 90, 80, 70, 60):
            opacity.add_radiobutton(label=f"{pct} %", value=pct / 100, variable=self.alpha_var,
                                    command=self._set_alpha)
        m.add_cascade(label="Permatomumas", menu=opacity)
        m.add_command(label="Fono spalva…", command=self.pick_panel_color)
        if self.cfg.get("panel_color"):
            m.add_command(label="Numatyta fono spalva", command=lambda: self.set_panel_color(None))
        m.add_separator()
        m.add_command(label="Uždaryti", command=self.quit_app)
        m.tk_popup(e.x_root, e.y_root)

    def _toggle_startup(self):
        if not self.startup_var.get():
            if os.path.exists(STARTUP_FILE):
                os.remove(STARTUP_FILE)
            return
        pythonw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        with open(STARTUP_FILE, "w", encoding="utf-8") as f:
            f.write(f'@start "" "{pythonw}" "{os.path.abspath(__file__)}"\r\n')

    def _toggle_topmost(self):
        self.cfg["topmost"] = self.topmost_var.get()
        save_config(self.cfg)
        self.root.attributes("-topmost", self.cfg["topmost"])

    def pick_panel_color(self):
        if self.color_win and self.color_win.winfo_exists():
            self.color_win.lift()
            return
        self.color_win = PanelColorPicker(self)

    def set_panel_color(self, color, save=True):
        """Recolour the widget (and any open settings windows) and remember the choice."""
        if color:
            color = safe_panel_color(color)
        mapping = set_palette(color)
        recolor(self.root, mapping)
        apply_dark_ttk(self.root)
        self.cfg["panel_color"] = color
        if save:
            save_config(self.cfg)

    def _set_alpha(self):
        self.cfg["alpha"] = self.alpha_var.get()
        save_config(self.cfg)
        self.root.attributes("-alpha", self.cfg["alpha"])


class PanelColorPicker(tk.Toplevel):
    """Colour picker that recolours the widget live while you drag. Closing keeps the colour."""

    PRESETS = ("#1e2127", "#000000", "#2b2d42", "#1b263b", "#0b3d3a", "#1e3a2b", "#3b1f2b", "#4a2c17",
               "#5c5f66", "#9aa5b1", "#d9dde3", "#f4efe6", "#cfe3f5", "#d8f0dc", "#f6d6d6", "#efe0b9")

    def __init__(self, app):
        super().__init__(app.root)
        self._no_recolor = True  # keeps its own look while the widget around it changes
        self.app = app
        self.original = app.cfg.get("panel_color")
        self._syncing = False
        self._job = None
        self.title("Panel color")
        self.resizable(False, False)
        self.attributes("-topmost", app.cfg["topmost"])
        self.configure(bg=BG, padx=12, pady=10)
        self.protocol("WM_DELETE_WINDOW", self.close)
        self.bind("<Escape>", lambda e: self.undo())

        lbl = {"bg": BG, "fg": FG, "font": ("Segoe UI", 9)}
        grid = tk.Frame(self, bg=BG)
        grid.pack(anchor="w")
        for i, c in enumerate(self.PRESETS):
            sw = tk.Label(grid, bg=c, width=3, height=1, cursor="hand2",
                          highlightthickness=1, highlightbackground=BORDER)
            sw.grid(row=i // 8, column=i % 8, padx=2, pady=2)
            sw.bind("<Button-1>", lambda e, c=c: self.choose(c))

        self.h, self.s, self.v = tk.DoubleVar(), tk.DoubleVar(), tk.DoubleVar()
        for text, var, top in (("Hue", self.h, 360), ("Saturation", self.s, 100), ("Brightness", self.v, 100)):
            row = tk.Frame(self, bg=BG)
            row.pack(fill="x", pady=(6, 0))
            tk.Label(row, text=text, width=10, anchor="w", **lbl).pack(side="left")
            tk.Scale(row, from_=0, to=top, orient="horizontal", variable=var, showvalue=False, length=200,
                     command=lambda _: self._slid(), bg=BG, fg=FG, troughcolor=PANEL, highlightthickness=0,
                     activebackground=ACCENT, sliderrelief="flat", bd=0).pack(side="left")

        row = tk.Frame(self, bg=BG)
        row.pack(fill="x", pady=(8, 0))
        self.preview = tk.Label(row, width=4, highlightthickness=1, highlightbackground=BORDER)
        self.preview.pack(side="left")
        self.hex = tk.StringVar()
        ent = tk.Entry(row, textvariable=self.hex, width=9, bg=PANEL, fg=FG, insertbackground=FG,
                       relief="flat", font=("Consolas", 10))
        ent.pack(side="left", padx=8, ipady=2)
        ent.bind("<Return>", lambda e: self._typed())
        ent.bind("<FocusOut>", lambda e: self._typed())

        btns = tk.Frame(self, bg=BG)
        btns.pack(fill="x", pady=(10, 0))
        FlatButton(btns, "Close", self.close, padx=10, pady=3).pack(side="right")
        FlatButton(btns, "Undo", self.undo, padx=10, pady=3).pack(side="right", padx=6)
        FlatButton(btns, "Default", lambda: self.choose(DEFAULT_BG), padx=10, pady=3).pack(side="right")

        self._show(self.original or DEFAULT_BG)
        self.update_idletasks()
        x = app.root.winfo_rootx() - self.winfo_reqwidth() - 8
        if x < 0:
            x = app.root.winfo_rootx() + app.root.winfo_width() + 8
        self.geometry(f"+{x}+{max(0, app.root.winfo_rooty())}")

    def _show(self, color):
        """Move the sliders, preview and text box to color without applying it."""
        self._syncing = True
        h, s, v = colorsys.rgb_to_hsv(*(c / 255 for c in _rgb(color)))
        self.h.set(h * 360)
        self.s.set(s * 100)
        self.v.set(v * 100)
        self._syncing = False
        self.preview.config(bg=color)
        self.hex.set(color)

    def _slid(self):
        if self._syncing:
            return
        r, g, b = colorsys.hsv_to_rgb(self.h.get() / 360, self.s.get() / 100, self.v.get() / 100)
        color = "#%02x%02x%02x" % (round(r * 255), round(g * 255), round(b * 255))
        self.preview.config(bg=color)
        self.hex.set(color)
        self._apply_soon(color)

    def _typed(self):
        text = self.hex.get().strip()
        if not text.startswith("#"):
            text = "#" + text
        if re.fullmatch(r"#[0-9a-fA-F]{6}", text) and text.lower() != (self.app.cfg.get("panel_color") or ""):
            self.choose(text.lower())

    def choose(self, color):
        self._show(color)
        self._apply_soon(color)

    def _apply_soon(self, color):
        # Dragging fires many events; recolour once per idle moment, not for each one.
        self._pending = color
        if not self._job:
            self._job = self.after(15, self._apply)

    def _apply(self):
        self._job = None
        color = None if self._pending == DEFAULT_BG else self._pending
        self.app.set_panel_color(color, save=False)

    def undo(self):
        self.choose(self.original or DEFAULT_BG)

    def close(self):
        if self._job:
            self.after_cancel(self._job)
            self._apply()
        save_config(self.app.cfg)
        self.destroy()



# --- Air conditioner (Home Assistant climate entity of the current room) ----

AC_SETPOINT_DEBOUNCE_MS = 700
HVAC_LABELS = {"heat": "Heat", "cool": "Cool", "dry": "Dry", "fan_only": "Fan", "auto": "Auto", "heat_cool": "Auto"}
FAN_LABELS = {"auto": "Auto", "low": "Low", "medium": "Med", "middle": "Med", "high": "High", "turbo": "Turbo",
              "quiet": "Quiet"}


class ACSection:
    """The room's air conditioner, controlled through its Home Assistant climate entity."""

    def __init__(self, app, parent):
        self.app = app
        self.root = app.root
        self.state = None
        self.pending_setpoint = None
        self.setpoint_job = None

        self.header = tk.Frame(parent, bg=BG)
        self.header.pack(fill="x")
        self.dot = tk.Label(self.header, text="●", bg=BG, fg=MUTED, font=("Segoe UI", 10))
        self.dot.pack(side="left")
        self.name_lbl = tk.Label(self.header, text="Kondicionierius", bg=BG, fg=FG, font=("Segoe UI Semibold", 10))
        self.name_lbl.pack(side="left", padx=(4, 0))
        self.toggle = FlatButton(self.header, "▴", lambda: app.toggle_section("ac"), bg=BG, fg=MUTED, padx=4)
        self.toggle.pack(side="right")
        tk.Label(self.header, text="AIR CON", bg=BG, fg=MUTED, font=("Segoe UI", 7)).pack(side="right", padx=4)

        self.body = tk.Frame(parent, bg=BG)
        self.none_lbl = tk.Label(self.body, text="Šiame kambaryje kondicionieriaus nėra.", bg=BG, fg=MUTED,
                                 font=("Segoe UI", 8))
        self.controls = tk.Frame(self.body, bg=BG)
        self.power_btn = FlatButton(self.controls, "⏻  Power", self.toggle_power, bg=PANEL,
                                    font=("Segoe UI Semibold", 11), pady=8)
        self.power_btn.pack(fill="x", pady=(10, 8))

        temp = tk.Frame(self.controls, bg=BG)
        temp.pack(fill="x")
        FlatButton(temp, "−", lambda: self.change_setpoint(-1), font=("Segoe UI", 18), width=3).pack(side="left")
        mid = tk.Frame(temp, bg=BG)
        mid.pack(side="left", expand=True)
        self.setpoint_lbl = tk.Label(mid, text="--°", bg=BG, fg=FG, font=("Segoe UI Light", 30))
        self.setpoint_lbl.pack()
        self.room_lbl = tk.Label(mid, text="Room --°", bg=BG, fg=MUTED, font=("Segoe UI", 8))
        self.room_lbl.pack()
        FlatButton(temp, "+", lambda: self.change_setpoint(1), font=("Segoe UI", 18), width=3).pack(side="right")

        tk.Label(self.controls, text="MODE", bg=BG, fg=MUTED, font=("Segoe UI", 7)).pack(anchor="w", pady=(10, 2))
        self.mode_row = tk.Frame(self.controls, bg=BG)
        self.mode_row.pack(fill="x")
        self.fan_title = tk.Label(self.controls, text="FAN", bg=BG, fg=MUTED, font=("Segoe UI", 7))
        self.fan_title.pack(anchor="w", pady=(8, 2))
        self.fan_row = tk.Frame(self.controls, bg=BG)
        self.fan_row.pack(fill="x")
        self.note_lbl = tk.Label(self.controls, text="", bg=BG, fg=MUTED, font=("Segoe UI", 8),
                                 wraplength=240, justify="left")
        self.note_lbl.pack(anchor="w", pady=(8, 0))
        self.mode_btns = {}
        self.fan_btns = {}
        self.room_changed()

    def _climate(self):
        return self.app._room()[3]

    def room_changed(self):
        if self.setpoint_job:  # don't send a pending change to the wrong unit
            self.root.after_cancel(self.setpoint_job)
            self.setpoint_job = None
        self.pending_setpoint = None
        self.state = None
        self.dot.config(fg=MUTED)
        if self._climate():
            self.none_lbl.pack_forget()
            self.controls.pack(fill="x")
            self.power_btn.set_colors(PANEL)
            self.power_btn.config(text="⏻  Power")
            self.setpoint_lbl.config(text="--°")
            self.room_lbl.config(text="Room --°")
        else:
            self.controls.pack_forget()
            self.none_lbl.pack(anchor="w", pady=(8, 0))

    def _rebuild(self, row, store, items, labels, send):
        if list(store) == list(items):
            return
        for w in row.winfo_children():
            w.destroy()
        store.clear()
        for i, m in enumerate(items):
            b = FlatButton(row, labels.get(m, m.replace("_", " ").capitalize()), lambda m=m: send(m), pady=4)
            b.grid(row=0, column=i, sticky="ew", padx=1)
            row.columnconfigure(i, weight=1, uniform="c")
            store[m] = b

    def refresh_from(self, data):
        """Show the climate state read together with the heating data."""
        if not self._climate():
            return
        st = (data or {}).get("climate")
        if not st:
            return
        self.state = st
        a = st.get("attributes", {})
        self.name_lbl.config(text=a.get("friendly_name") or "Kondicionierius")
        on = st.get("state") not in ("off", "unavailable", "unknown")
        self.dot.config(fg=ACCENT if st.get("state") != "unavailable" else OFF_COLOR)
        self.power_btn.set_colors(ON_COLOR if on else PANEL, "#ffffff" if on else FG)
        self.power_btn.config(text="⏻  On" if on else "⏻  Off")
        sp = self.pending_setpoint if self.pending_setpoint is not None else a.get("temperature")
        self.setpoint_lbl.config(text=f"{sp:g}°" if isinstance(sp, (int, float)) else "--°")
        cur = a.get("current_temperature")
        self.room_lbl.config(text=f"Room {cur:g}°" if isinstance(cur, (int, float)) else "Room --°")
        modes = [m for m in a.get("hvac_modes", []) if m != "off"]
        self._rebuild(self.mode_row, self.mode_btns, modes, HVAC_LABELS, self.set_mode)
        for m, b in self.mode_btns.items():
            b.set_colors(ACCENT if m == st.get("state") else PANEL)
        fans = a.get("fan_modes") or []
        self._rebuild(self.fan_row, self.fan_btns, fans, FAN_LABELS, self.set_fan)
        if fans:
            self.fan_title.pack(anchor="w", pady=(8, 2), before=self.fan_row)
            self.fan_row.pack(fill="x", before=self.note_lbl)
        else:
            self.fan_title.pack_forget()
            self.fan_row.pack_forget()
        for m, b in self.fan_btns.items():
            b.set_colors(ACCENT if m == a.get("fan_mode") else PANEL)
        auto = _st(data, "ac_auto") == "on"
        self.note_lbl.config(text="AC valdo HA automatika – rankiniai pakeitimai gali būti perrašyti."
                             if auto else "")

    # ---- actions

    def _call(self, service, **data):
        self.app.call("climate", service, entity_id=self._climate(), **data)

    def toggle_power(self):
        if not self.state:
            return
        if self.state.get("state") == "off":
            modes = self.state.get("attributes", {}).get("hvac_modes", [])
            self._call("set_hvac_mode", hvac_mode="heat" if "heat" in modes else next(
                (m for m in modes if m != "off"), "heat"))
        else:
            self._call("turn_off")

    def set_mode(self, mode):
        self._call("set_hvac_mode", hvac_mode=mode)

    def set_fan(self, fan):
        self._call("set_fan_mode", fan_mode=fan)

    def change_setpoint(self, direction):
        if not self.state:
            return
        a = self.state.get("attributes", {})
        base = self.pending_setpoint if self.pending_setpoint is not None else a.get("temperature")
        if not isinstance(base, (int, float)):
            return
        step = a.get("target_temp_step") or 1
        lo, hi = a.get("min_temp", 16), a.get("max_temp", 30)
        self.pending_setpoint = max(lo, min(hi, round((base + direction * step) / step) * step))
        self.setpoint_lbl.config(text=f"{self.pending_setpoint:g}°")
        if self.setpoint_job:
            self.root.after_cancel(self.setpoint_job)
        self.setpoint_job = self.root.after(AC_SETPOINT_DEBOUNCE_MS, self._commit_setpoint)

    def _commit_setpoint(self):
        self.setpoint_job = None
        value, self.pending_setpoint = self.pending_setpoint, None
        if value is not None:
            self._call("set_temperature", temperature=value)


if __name__ == "__main__":
    if check_for_update(load_config()):
        restart()
    root = tk.Tk()
    Widget(root)
    root.mainloop()
