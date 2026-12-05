"""Native flyout above the tray icon — Tkinter inside the tray process: no browser, no extra process.

Everything is drawn on one Canvas: period cost with an activity chart, plan limits as meters, split by client or
model. It opens on the figures already in memory and refreshes them in a worker thread.

Motion: one tween timeline drives every number, bar, meter and underline. Values interpolate from what is on
screen (or from 0 when the panel opens) to their new targets, so a refresh or a period change morphs instead of
jumping. Frames run only while a transition plays: the panel costs no CPU when idle.

Thread rule: only the panel thread touches Tk; other threads call toggle() / feed() / close(), which post events.
"""

import ctypes
import gc
import itertools
import math
import threading
import time
import tkinter as tk
import tkinter.font as tkfont
import winreg
from datetime import datetime, timedelta

from PIL import Image, ImageDraw, ImageTk

import data

MARGIN, PAD = 12, 20  # logical px, multiplied by the screen scale (the width is a setting)
OPEN_S, MORPH_S = 0.62, 0.38  # transition lengths (s)
PERIODS = ((1, "auj."), (7, "7 j"), (30, "30 j"), (90, "90 j"), (0, "tout"))
PERIOD_NAME = {1: "aujourd'hui", 7: "7 derniers jours", 30: "30 derniers jours", 90: "90 derniers jours",
               0: "depuis le début"}
PREV_NAME = {1: "hier à cette heure", 7: "les 7 j d'avant", 30: "les 30 j d'avant", 90: "les 90 j d'avant"}
UNIT_NAME = {"h": "par heure", "j": "par jour", "sem": "par semaine"}
BREAKDOWNS = (("client", "clients"), ("model", "modèles"), ("project", "projets"), ("session", "sessions"))
SECTION_NAME = {"hero": "montant de la période", "chart": "graphique d'activité", "io": "entrée · sortie · cache",
                "cache": "économies du cache", "limits": "limites", "split": "répartition"}
WEEKDAYS = ("lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim.")
SETTINGS_TABS = (("panel", "panneau"), ("colors", "couleurs"), ("limits", "limites"), ("icon", "icône"))
STYLE_HINT = {"split": "une jauge par fenêtre, avec réinit. et rythme", "combined": "une barre par client, 5 h et semaine",
              "rings": "un anneau par client, le détail au survol", "compact": "une ligne par client, l'essentiel"}
MONTHS = ("janv.", "févr.", "mars", "avr.", "mai", "juin", "juil.", "août", "sept.", "oct.", "nov.", "déc.")

# warm graphite and bone; the accent marks "now", the selection and limits needing attention; vermilion: critical.
# Every text colour reads at ≥ 4.5:1 on its background (WCAG AA): faint ~4.9, muted ~7, text ~15.
DARK = {"bg": "#131312", "bg2": "#1d1c19", "line": "#2a2925", "text": "#ecebe5", "muted": "#a29f97",
        "faint": "#85827a", "seg": "#252420", "bar": "#4a4842", "hover": "#1b1a17", "fill": "#d8d4c7",
        "warn": "#e8a23a", "crit": "#e4553f"}
LIGHT = {"bg": "#f6f5f1", "bg2": "#fdfcfa", "line": "#dedbd3", "text": "#1b1a17", "muted": "#55524c",
         "faint": "#6e6b63", "seg": "#e6e3db", "bar": "#c9c5ba", "hover": "#eeece6", "fill": "#2f2e2a",
         "warn": "#9a5c00", "crit": "#c8381f"}
ACCENTS = data.ACCENTS


def windows_light():
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return bool(winreg.QueryValueEx(k, "AppsUseLightTheme")[0])
    except OSError:
        return False


def mix(a, b, t):
    a, b = rgb(a), rgb(b)
    return "#%02x%02x%02x" % tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))


def contrast(a, b):
    """WCAG contrast ratio of two #rrggbb colours."""
    def lum(h):
        c = [x / 255 for x in rgb(h)]
        c = [x / 12.92 if x <= 0.03928 else ((x + 0.055) / 1.055) ** 2.4 for x in c]
        return 0.2126 * c[0] + 0.7152 * c[1] + 0.0722 * c[2]
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def readable(color, grounds, text, target=4.6):
    """`color`, moved toward `text` just enough to read at `target`:1 on every colour in `grounds`."""
    for i in range(21):
        c = mix(color, text, i / 20)
        if all(contrast(c, g) >= target for g in grounds):
            return c
    return text


def palette(st):
    """Colours for the theme (auto follows Windows) or the chosen background, and the accent. A background
    re-derives the surfaces made from it, and the small texts are nudged until they read at ≥ 4.6:1 on both ends
    of its gradient."""
    _, top, bottom, base = data.BACKGROUNDS[st.get("background", "auto")]
    light = base == "light" if base else st["theme"] == "light" or (st["theme"] == "auto" and windows_light())
    theme = "light" if light else "dark"
    P = {**(LIGHT if light else DARK), "accent": ACCENTS[st["accent"]][2 if light else 1], "theme": theme}
    if top:
        P.update(bg2=top, bg=bottom, seg=mix(bottom, P["text"], 0.08), hover=mix(top, P["text"], 0.05),
                 line=mix(bottom, P["text"], 0.14), bar=mix(bottom, P["text"], 0.3))
    P["warn"] = P["accent"]  # "needs attention" (≥ 50 %, run-out warnings) follows the accent; critical stays red
    P["on_accent"] = max((P["bg"], P["text"], "#ffffff", "#000000"), key=lambda t: contrast(t, P["accent"]))  # text on an accent pill
    for role in ("muted", "faint", "warn", "crit"):
        P[role] = readable(P[role], (P["bg"], P["bg2"]), P["text"])
    return P


def level(used, P):
    return P["crit"] if used >= 80 else P["warn"] if used >= 50 else P["fill"]


def tint(color, P, i):
    """The i-th concentric arc of a ring a little dimmer than the one outside it, so the arcs read apart."""
    return mix(color, P["bg"], (0, 0.38, 0.55)[min(i, 2)])


def ease(t):
    """Ease-out quint: quick start, long soft landing."""
    return 1 - (1 - t) ** 5


def rgb(h):
    return tuple(int(h[i:i + 2], 16) for i in (1, 3, 5))


# --- French number / time formatting ---

# numbers and their units are joined by no-break spaces so wrapped text never splits "98 %" or "14,6 M"
NB = " "


def cost(v):
    return f"{v:,.2f}".replace(",", " ").replace(".", ",") + NB + "$"


def tok(v):
    for div, unit in ((1e9, NB + "Md"), (1e6, NB + "M"), (1e3, NB + "k")):
        if v >= div:
            return f"{v / div:.1f}".replace(".0", "").replace(".", ",") + unit
    return str(int(v))


def hm(ms):
    return datetime.fromtimestamp(ms / 1000).strftime("%H:%M")


def day_name(d):
    return f"{WEEKDAYS[d.weekday()]} {d.day} {MONTHS[d.month - 1]}"


def when(ms):
    d = datetime.fromtimestamp(ms / 1000)
    return hm(ms) if ms - time.time() * 1000 < 86_400_000 else f"{day_name(d)} {d:%H:%M}"


def soon(ms):
    """A moment within the coming week: '14:30', or 'jeu. 14:30' beyond a day."""
    d = datetime.fromtimestamp(ms / 1000)
    return hm(ms) if ms - time.time() * 1000 < 86_400_000 else f"{WEEKDAYS[d.weekday()]} {d:%H:%M}"


def ago(ms):
    m = round((time.time() * 1000 - ms) / 60_000)
    return "à l'instant" if m < 1 else f"il y a {m} min" if m < 60 else f"il y a {round(m / 60)} h" if m < 1440 else f"il y a {round(m / 1440)} j"


def elapsed(w, now_ms):
    """Share of the limit window already elapsed (0–1), None when unknown."""
    length = w.get("minutes", 0) * 60_000
    if not length or w["resets_at"] <= now_ms:
        return None
    return min(1.0, max(0.0, 1 - (w["resets_at"] - now_ms) / length))


def runs_out(w, now_ms):
    """When the window runs out at the current pace; None if it lasts until its reset or it is too early to tell."""
    length = w.get("minutes", 0) * 60_000
    gone = length - (w["resets_at"] - now_ms)
    if not length or w["resets_at"] <= now_ms or w["used"] <= 0 or gone < length * 0.05:
        return None
    eta = now_ms + (100 - w["used"]) * gone / w["used"]
    return eta if eta < w["resets_at"] else None


def bucket_date(series, i):
    """Start of bucket i (wall clock: hours are counted as the axis reads them, across DST changes too)."""
    unit = series["unit"]
    return datetime.fromtimestamp(series["start"] / 1000) + (
        timedelta(hours=i) if unit == "h" else timedelta(days=i * (7 if unit == "sem" else 1)))


def short_date(d):
    return f"{d.day}{NB}{MONTHS[d.month - 1]}"


def bucket_label(series, i):
    d = bucket_date(series, i)
    if series["unit"] == "h":
        hours = f"{d.hour} h – {d.hour + 1} h"
        return hours if d.date() == datetime.now().date() else f"{day_name(d)} · {hours}"
    return f"sem. du {d.day} {MONTHS[d.month - 1]}" if series["unit"] == "sem" else day_name(d)


def span_label(series, n):
    """The dates `n` buckets from the start of `series` cover: 'sam. 29 nov.' (hours of one day), '28 nov. 20 h –
    29 nov. 19 h', '1 nov. – 30 nov.'; the year when it is not this one."""
    a, b = bucket_date(series, 0), bucket_date(series, n - 1)
    year = lambda d: "" if d.year == datetime.now().year else f" {d.year}"
    if series["unit"] == "h":
        if a.date() == b.date():
            return day_name(a) + year(a)
        return f"{short_date(a)} {a.hour}{NB}h – {short_date(b)} {b.hour + 1}{NB}h{year(b)}"
    b += timedelta(days=6 if series["unit"] == "sem" else 0)
    return f"{short_date(a)}{year(a) if a.year != b.year else ''} – {short_date(b)}{year(b)}"


def activity_blocks(series, vals, is_cost):
    """[(label, value, tokens)] under the chart, for the buckets shown: the peak bucket, the average per active
    bucket, the total; `tokens` is "" when the values already are tokens (free local models)."""
    if not any(vals):
        return []
    toks = series["tokens"]
    fmt = cost if is_cost else tok_n
    i = max(range(len(vals)), key=vals.__getitem__)
    d, unit = bucket_date(series, i), series["unit"]
    on = [k for k, v in enumerate(vals) if v > 0]
    per = {"h": "heure active", "j": "jour actif", "sem": "sem. active"}[unit]
    t = (lambda v: tok_n(v)) if is_cost else (lambda v: "")
    return [(f"pic · {d.hour}{NB}h" if unit == "h" else f"pic · {short_date(d)}", fmt(vals[i]), t(toks[i])),
            (f"moy. / {per}", fmt(sum(vals[k] for k in on) / len(on)), t(sum(toks[k] for k in on) / len(on))),
            ("total", fmt(sum(vals)), t(sum(toks)))]


def tok_n(v):
    return tok(v) + NB + "tokens"


def chart_ticks(series, n, now=True):
    """Time-axis labels [(bucket, text)]: every 6 hours (the date at midnight); each weekday over a week; a date
    every 7 days up to a month; then the first bucket of each month. When the buckets end now (`now`), the last one
    is "auj." / "cette sem."."""
    unit = series["unit"]
    if unit == "h":
        hours = [(i, bucket_date(series, i)) for i in range(n)]
        return [(i, f"{d.hour}{NB}h" if d.hour or i == 0 else short_date(d)) for i, d in hours if d.hour % 6 == 0]
    last = [(n - 1, "auj." if unit == "j" else "cette sem.")] if now else []
    m = n - 1 if now else n  # buckets left for dated labels
    if unit == "j" and n <= 8:
        return [(i, WEEKDAYS[bucket_date(series, i).weekday()]) for i in range(m)] + last
    if unit == "j" and n <= 31:
        return [(i, short_date(bucket_date(series, i))) for i in range(m - 7 if now else m - 1, -1, -7)][::-1] + last
    return [(i, MONTHS[bucket_date(series, i).month - 1]) for i in range(m)
            if i == 0 or bucket_date(series, i).month != bucket_date(series, i - 1).month] + last


def folder(path):
    return path.replace("\\", "/").rstrip("/").split("/")[-1] or path if path else "(sans projet)"


def short_time(ms):
    d = datetime.fromtimestamp(ms / 1000)
    return f"{d.day} {MONTHS[d.month - 1]} {d:%H:%M}"


def duration(ms):
    m = round(ms / 60_000)
    return ("< 1 min" if m < 1 else f"{m} min" if m < 60 else f"{m // 60} h {m % 60:02d}" if m < 1440
            else f"{m // 1440} j {m % 1440 // 60} h")


def item_name(kind, name, item=None):
    """Projects are folder paths: the folder's name. Sessions: their title, else project · start day."""
    if kind == "project":
        return folder(name)
    if kind == "session" and item:
        d = datetime.fromtimestamp(item["first"] / 1000)
        return item["title"] or f"{folder(item['project'])} · {d.day} {MONTHS[d.month - 1]}"
    return name


def item_detail(kind, a):
    """The line shown while a split row is hovered."""
    if kind == "session":
        return f"{short_time(a['first'])} · {duration(a['last'] - a['first'])} · {a['msgs']} messages · {folder(a['project'])}"
    share = a["cache_read"] / max(1, a["input"] + a["cache_read"] + a["cache_write"])
    return (f"{a['msgs']}{NB}messages · entrée{NB}{tok(a['input'])} · sortie{NB}{tok(a['output'])} · "
            f"cache{NB}{share * 100:.0f}{NB}%" + (f" · {cost(a['saved'])} évités par le cache" if a.get("saved", 0) > 0.005 else ""))


# a flame and its core in a unit box (x right, y down), drawn as smoothed polygons; a vertex given twice stays a
# sharp point under Tk's smoothing (the tip and the two side tongues)
_FLAME = ((.56, .00), (.56, .00), (.80, .28), (.74, .44), (.88, .34), (.88, .34), (.99, .62), (.90, .87), (.66, 1.0),
          (.34, 1.0), (.10, .87), (.01, .62), (.10, .40), (.18, .26), (.18, .26), (.30, .44), (.36, .20))
_FLAME_CORE = ((.50, .40), (.50, .40), (.68, .66), (.62, .92), (.38, .92), (.32, .66))
FIRE = {"dark": ("#ff6a2b", "#ffc94a"), "light": ("#e0501a", "#f2a516")}  # flame, core: fire colours, any accent


def draw_flame(c, x, y, w, h, outer, core):
    """Streak flame in a w x h box at (x, y)."""
    for shape, fill in ((_FLAME, outer), (_FLAME_CORE, core)):
        c.create_polygon(*[v for px, py in shape for v in (x + px * w, y + py * h)], fill=fill, outline="", smooth=True)


def draw_logo(c, x, y, size, ink, accent, width=1):
    """Tokscale mark: a ruler with a pointer — a reading on a scale."""
    u = size / 16
    c.create_line(x, y + 14 * u, x + 16 * u, y + 14 * u, fill=ink, width=width)
    for i, h in enumerate((4, 2, 4, 2, 4)):
        tx = x + (1 + i * 3.5) * u
        c.create_line(tx, y + 14 * u, tx, y + (14 - h) * u, fill=ink, width=width)
    c.create_polygon(x + 8.5 * u, y + 7 * u, x + 5.5 * u, y + 2 * u, x + 11.5 * u, y + 2 * u, fill=accent, outline="")


class Panel:
    def __init__(self, on_settings, on_refresh=None):
        self.on_settings, self.on_refresh = on_settings, on_refresh  # setting changed / "↻" clicked (tray callbacks)
        self.expanded, self._off, self._list = False, 0, None  # split list: show all / scroll offset / wheel region
        self._pan = 0  # activity chart: buckets scrolled back from now
        self.cache = {}      # days -> {"summary", "generated"}; filled by the tray (today) and by refreshes
        self.lims = None     # latest data.limits()
        self.streak = None   # latest data.streak()
        self.loading = set()
        self.visible = False
        self.root = None
        self._hidden_at = 0.0
        self._tick = self._anim = None
        # tween state: values on screen (cur), where the running transition started (frm), its progress (p)
        self.cur, self.frm, self.p, self._t0, self._dur, self._intro, self._slide = {}, {}, 1.0, 0.0, 1.0, False, 0
        self._bg_img = self._bg_key = None
        self._swatches = {}  # background swatch images (PIL gradients), kept alive for Tk
        self._icon_img, self._stab = None, "panel"  # settings: tray icon preview (Tk image), open tab
        self._lims_busy, self._status = False, None  # limits ↻ clicked, not back yet / footer status (text, clickable)
        self._shapes = {}  # anti-aliased shapes (Tk images) by size and colours, reused across frames
        self._chart, self._regions, self._region = None, [], None
        self._ring_hits, self._ring_readout, self._ring_hover = [], None, None
        self._ring_focus, self._ring_job, self._ring_scale = None, None, {}  # hovered ring, arc tween, thicknesses
        self._arc_focus = None  # (client, arc) under the pointer
        self._skel, self._last_p, self._pulse_job = False, None, None  # skeleton while a period loads
        self.page, self._scale = "main", None  # main / settings page; text size the fonts were built for
        ready = threading.Event()
        self._thread = threading.Thread(target=self._run, args=(ready,), daemon=True, name="panel")
        self._thread.start()
        ready.wait(10)

    # --- any thread ---
    def _post(self, fn):
        """Run fn on the panel thread. after(0) is marshalled by tkinter; event_generate from another thread was
        measured to drop events right after start-up (a tray click that opened nothing)."""
        if self.root:  # None once closed
            self.root.after(0, fn)

    def toggle(self):
        self._post(self._toggle)

    def restyle(self):
        """Theme or accent changed in the tray menu: redraw if open (the next opening reads them anyway)."""
        self._post(self._restyle)

    def feed(self, days, summary, lims=None, streak=None):
        self.cache[days] = {"summary": summary, "generated": time.time() * 1000}
        if lims is not None:
            self.lims, self._lims_busy = lims, False
        if streak is not None:
            self.streak = streak  # (consecutive active days, active today) — the flame next to the logo
        self._post(self._on_data)

    def close(self):
        if self.root:
            self._post(self.root.quit)
        self._thread.join(2)

    # --- panel thread ---
    def _run(self, ready):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)  # crisp text; Tk then works in physical px
        except OSError:
            pass
        r = self.root = tk.Tk()
        r.withdraw()
        r.title("Tokscale")
        r.overrideredirect(True)
        # a tool window: no taskbar button, not in Alt+Tab — it belongs to the tray icon, like Windows' own flyouts
        r.attributes("-topmost", True, "-toolwindow", True)
        self.dpi = r.winfo_fpixels("1i") / 96
        self.st = data.settings()
        self._layout()
        self.cv = tk.Canvas(r, highlightthickness=0, bd=0)
        self.cv.pack()
        self.cv.bind("<Motion>", self._on_motion)
        self.cv.bind("<MouseWheel>", self._on_wheel)
        self.cv.bind("<Shift-MouseWheel>", self._on_wheel)  # tilt wheel / touchpad sideways
        self.cv.bind("<Leave>", lambda e: (self._hover_bar(None), self._enter_region(None),
                                           self._ring_hits and self._hover_ring(e)))
        r.bind("<Escape>", lambda e: self._back() if self.page == "settings" else self._hide())
        r.bind("<FocusOut>", lambda e: r.after(30, self._focus_check))
        r.after(0, ready.set)  # ready only once the loop runs: an event posted before that could be lost
        r.mainloop()
        self._bg_img, self._regions, self._chart, self._swatches, self._icon_img, self._shapes = None, [], None, {}, None, {}  # Tk images
        r.destroy()
        # drop every Tk object in this thread: freed by another thread at exit, Tcl aborts (Tcl_AsyncDelete)
        for k in [k for k, v in vars(self).items() if isinstance(v, (tk.Misc, tkfont.Font))]:
            setattr(self, k, None)
        del r
        gc.collect()

    def _hwnd(self):
        return int(self.root.wm_frame(), 16)

    def _style_window(self):
        """Windows 11 rounded corners, a hairline border and a drop shadow on the borderless window."""
        h, dwm = self._hwnd(), ctypes.windll.dwmapi
        dwm.DwmSetWindowAttribute(h, 33, ctypes.byref(ctypes.c_int(2)), 4)  # DWMWCP_ROUND
        col = int(self.P["line"][5:7] + self.P["line"][3:5] + self.P["line"][1:3], 16)  # COLORREF is BGR
        dwm.DwmSetWindowAttribute(h, 34, ctypes.byref(ctypes.c_int(col)), 4)
        u = ctypes.windll.user32
        u.SetClassLongPtrW.restype = ctypes.c_ssize_t
        u.SetClassLongPtrW(h, -26, u.GetClassLongPtrW(h, -26) | 0x00020000)  # GCL_STYLE |= CS_DROPSHADOW

    # --- open / close ---
    def _toggle(self):
        if self.visible:
            return self._hide()
        if time.monotonic() - self._hidden_at < 0.4:
            return  # this very tray click is what took the focus away and closed it
        self.st = data.settings()
        self.visible = True
        self._refresh()  # before drawing, so a period not in memory shows "lecture…"
        r = self.root
        r.attributes("-alpha", 0.0)
        self._start(intro=True)
        self._draw()  # first frame: sized and placed before it shows
        r.update_idletasks()
        r.deiconify()
        self._style_window()
        r.lift()
        r.focus_force()
        ctypes.windll.user32.SetForegroundWindow(self._hwnd())

    def _hide(self):
        if not self.visible:
            return
        self.visible = False
        self._hidden_at = time.monotonic()
        for job in (self._tick, self._anim):
            if job:
                self.root.after_cancel(job)
        self._tick = self._anim = None
        self.page, self._pan = "main", 0  # next opening shows the figures again, the chart back to now
        self._ring_focus, self._arc_focus, self._ring_scale = None, None, {}  # nothing left grown for the next opening
        self._fade_out(1.0 if self.st["motion"] else 0.0)

    def _fade_out(self, a):
        if self.visible:
            return  # reopened meanwhile
        a -= 0.22
        if a <= 0:
            self.root.withdraw()
            # closed: the drawing and its images (background, shapes, swatches) go until the next opening redraws them
            if self._ring_job:
                self.root.after_cancel(self._ring_job)
            self.cv.delete("all")
            self._ring_job, self._ring_hits, self._chart, self._regions = None, [], None, []
            self._bg_img = self._bg_key = self._icon_img = None
            self._shapes, self._swatches = {}, {}
            data.trim_memory()  # and its memory goes back to Windows
            return
        self.root.attributes("-alpha", a)
        self.root.after(14, lambda: self._fade_out(a))

    def _focus_check(self):
        if self.visible and self.root.focus_displayof() is None:  # focus left the app, not just moved inside it
            self._hide()

    # --- data ---
    def _restyle(self):
        self.st = data.settings()
        if self.visible:
            self._draw()
            self._style_window()  # the border colour follows the theme

    def _on_data(self):
        if self.visible and not self._anim:
            self._start(intro=False)  # morph to the new figures (a running transition just picks them up)

    def _refresh(self):
        """Recompute the selected period in a worker thread; re-armed every minute while visible."""
        days = self.st["days"]
        if days not in self.loading:
            self.loading.add(days)

            def work():
                try:
                    res = data.refresh_isolated(days)  # in a child process (see data.refresh_isolated)
                    self.feed(days, res["summary"], res["limits"], streak=res["streak"])
                except Exception:
                    self._post(self._on_data)  # a source file mid-write: keep what we show
                finally:
                    self.loading.discard(days)
            threading.Thread(target=work, daemon=True).start()
        if self._tick:
            self.root.after_cancel(self._tick)
        self._tick = self.root.after(60_000, self._refresh)

    def _refresh_limits(self):
        self._lims_busy = True
        self._draw()
        self.on_refresh()  # the tray feeds the limits back (feed), which clears the flag
        self.root.after(20_000, lambda: self._lims_busy and (setattr(self, "_lims_busy", False), self._on_data()))  # its refresh failed

    def _refresh_now(self):
        self._refresh()
        self._draw()  # "lecture…" at once
        if self.on_refresh:
            self.on_refresh()  # the tray reads today and the limits again, past their cache, and feeds them back

    def _set(self, key, value):
        self.st = data.save_settings(**{key: value})
        if key in ("days", "breakdown"):
            self._off = self._pan = 0
        if key == "days":
            self._refresh()
        self._start(intro=False)
        self.on_settings()

    # --- motion ---
    def _start(self, intro):
        """Start a transition from what is on screen (from nothing when the panel opens)."""
        if not self.st["motion"]:  # animations off: final state at once
            self.frm, self.p, self._slide, self._intro = {}, 1.0, 0, False
            if self.visible:
                self.root.attributes("-alpha", 1.0)
                if not self._anim:
                    self._anim = self.root.after(1, self._still)
            return
        self.frm = {} if intro else dict(self.cur)
        if self._intro and not intro and self.visible:
            self.root.attributes("-alpha", 1.0)  # a click during the opening: finish the fade-in at once
        self._intro, self._t0, self._dur, self.p = intro, time.perf_counter(), OPEN_S if intro else MORPH_S, 0.0
        self._slide = round(14 * self.s) if intro else 0
        if self.visible and not self._anim:
            self._anim = self.root.after(1, self._frame)

    def _still(self):
        self._anim = None
        self._draw()

    def _layout(self):
        """Fonts and scale for the text-size setting (pixel sizes: DPI x text size), rebuilt only when it changes."""
        sc = self.st["scale"]
        if sc == self._scale:
            return
        self._scale, self.s = sc, self.dpi * sc
        px = lambda pt: -round(pt * 4 / 3 * self.s)  # negative size = pixels in Tk
        F = tkfont.Font
        self.f_brand = F(family="Bahnschrift SemiBold", size=px(11))
        self.f_big = F(family="Bahnschrift SemiBold", size=px(27))
        self.f_num = F(family="Bahnschrift", size=px(10))
        self.f_text = F(family="Segoe UI Variable Text", size=px(10))
        self.f_semi = F(family="Segoe UI Variable Text Semibold", size=px(10))
        self.f_small = F(family="Segoe UI Variable Text", size=px(9))
        self.f_meta = F(family="Segoe UI Variable Small", size=px(9))

    def _frame(self):
        start = time.perf_counter()
        self.p = min(1.0, (start - self._t0) / self._dur)
        if self._intro:
            self._slide = round((1 - ease(self.p)) * 14 * self.s)
            self.root.attributes("-alpha", min(1.0, self.p * 3))
        self._draw()
        spent = (time.perf_counter() - start) * 1000
        self._anim = self.root.after(max(1, int(16 - spent)), self._frame) if self.p < 1 else None  # ~60 fps

    def _v(self, key, target, delay=0.0, grow=True):
        """Tweened value of `key` for this frame. New keys grow from 0 (or appear at once with grow=False)."""
        t = 1.0 if self.p >= 1 else max(0.0, min(1.0, (self.p - delay) / (1 - delay)))
        start = self.frm.get(key, 0.0 if grow else target)
        v = self.cur[key] = start + (target - start) * ease(t)
        return v

    # --- hover ---
    def _on_motion(self, e):
        # hover regions (limit rows): (x0, y0, x1, y1, on_enter, on_leave)
        hit = next((i for i, r in enumerate(self._regions) if r[0] <= e.x <= r[2] and r[1] <= e.y <= r[3]), None)
        self._enter_region(hit)
        if self._ring_hits:
            self._hover_ring(e)
        g = self._chart
        if not g:
            return
        x0, x1, y0, y1, step = g["x0"], g["x1"], g["y0"], g["y1"], g["step"]
        i = int((e.x - x0) // step) if x0 <= e.x < x1 and y0 - 6 * self.s <= e.y <= y1 + 4 * self.s else None
        self._hover_bar(i if i is not None and 0 <= i < len(g["bars"]) else None)

    def _enter_region(self, i):
        if i == self._region:
            return
        if self._region is not None:
            self._regions[self._region][5]()
        self._region = i
        if i is not None:
            self._regions[i][4]()

    def _hover_bar(self, i):
        g = self._chart
        if not g or g.get("hover") == i:
            return
        c, P = self.cv, self.P
        if g.get("hover") is not None:
            item, color = g["bars"][g["hover"]]
            if item:
                c.itemconfigure(item, fill=color)
        g["hover"] = i
        if i is None:  # back to the dates shown
            c.itemconfigure(g["readout"], text=g["idle"], fill=P["faint"])
            c.itemconfigure(g["title"], state="normal")
            return
        item, _ = g["bars"][i]
        if item:
            c.itemconfigure(item, fill=P["text"])
        v = g["values"][i]
        t = g["series"]["tokens"][i]
        c.itemconfigure(g["readout"], fill=P["text"], text=f"{bucket_label(g['series'], i)} · "
                        + (f"{cost(v)} · {tok_n(t)}" if g["is_cost"] else tok_n(v)))
        c.itemconfigure(g["title"], state="hidden")  # the readout may need the whole width

    # --- drawing helpers ---
    def _image(self, key, w, h, paint, base):
        """A shape painted 4x larger by PIL, then scaled down: smooth edges Tk's canvas cannot draw. `base`: the
        colour of its transparent pixels (no dark fringe at the edges)."""
        img = self._shapes.get(key)
        if img is None:
            K = 4
            im = Image.new("RGBA", (w * K, h * K), rgb(base) + (0,))
            paint(ImageDraw.Draw(im), K)
            img = self._shapes[key] = ImageTk.PhotoImage(im.resize((w, h), Image.LANCZOS))
        return img

    def _shape(self, x0, y0, x1, y1, r, fill=None, outline=None, width=0, tags=()):
        """Anti-aliased rounded rectangle (a circle when r is half its side) at whole pixels."""
        w, h = max(1, round(x1 - x0)), max(1, round(y1 - y0))
        key = ("rr", w, h, round(r, 1), fill, outline, round(width, 1))
        img = self._image(key, w, h, lambda d, K: d.rounded_rectangle(
            [0, 0, w * K - 1, h * K - 1], radius=r * K, fill=fill, outline=outline, width=round(width * K)),
            fill or outline)
        return self.cv.create_image(round(x0), round(y0), image=img, anchor="nw", tags=tags)

    def _ring_image(self, d, thick, gap, arcs, grow=()):
        """Anti-aliased concentric gauges, outside in: per (pct, colour, notch) a track tinted with the arc's colour,
        the arc from the top clockwise with round ends, a tick at the notch (0–1). `grow[i]` thickens arc i around
        its own circle (hover); the image gets the room it needs and the grown arc is drawn over its neighbours."""
        P = self.P
        thick, gap = round(thick, 1), round(gap, 1)
        arcs = [(round(pct, 1), col, None if n is None else round(n, 3)) for pct, col, n in arcs]
        grow = tuple(round(g, 2) for g in grow) + (1.0,) * (len(arcs) - len(grow))
        pad = math.ceil((grow[0] - 1) * thick / 2) if arcs else 0  # only the outer arc can pass the ring's edge
        D = d + 2 * pad
        key = ("rings", d, thick, gap, tuple(arcs), grow, P["bg"], P["muted"])

        def paint(dr, K):
            c0 = (D * K - 1) / 2
            for i in sorted(range(len(arcs)), key=lambda i: grow[i]):  # the grown arc last, on top
                pct, color, notch = arcs[i]
                rm = (d / 2 - i * (thick + gap) - thick / 2) * K  # the arc's own circle (centre of its stroke)
                wd = round(thick * grow[i] * K)
                ro = rm + wd / 2
                box = [c0 - ro, c0 - ro, c0 + ro, c0 + ro]
                dr.ellipse(box, outline=mix(color, P["bg"], 0.8), width=wd)
                if pct > 0.3:
                    end = -90 + 360 * min(pct, 100) / 100
                    dr.arc(box, -90, end, fill=color, width=wd)
                    if pct < 99.5:  # round ends, like a stroke
                        for ang in (-90, end):
                            a = math.radians(ang)
                            px, py = c0 + rm * math.cos(a), c0 + rm * math.sin(a)
                            dr.ellipse([px - wd / 2, py - wd / 2, px + wd / 2, py + wd / 2], fill=color)
                if notch is not None:
                    a = math.radians(-90 + 360 * notch)
                    r0, r1 = rm - wd / 2, rm + wd / 2
                    dr.line([c0 + r0 * math.cos(a), c0 + r0 * math.sin(a), c0 + r1 * math.cos(a), c0 + r1 * math.sin(a)],
                            fill=P["muted"], width=max(K, round(1.3 * K * self.s)))
        return self._image(key, D, D, paint, P["bg"])

    def _btn(self, x, y, text, font, color, cmd, anchor="nw"):
        """Text that acts as a button: padded hit area, brightens on hover."""
        c, s, tag = self.cv, self.s, f"b{next(self._ids)}"
        t = c.create_text(x, y, text=text, anchor=anchor, font=font, fill=color, tags=(tag,))
        x0, y0, x1, y1 = c.bbox(t)
        c.tag_lower(c.create_rectangle(x0 - 4 * s, y0 - 3 * s, x1 + 4 * s, y1 + 3 * s, fill=self._under(y0),
                                       outline="", tags=(tag,)), t)
        c.tag_bind(tag, "<Button-1>", lambda e: cmd())
        c.tag_bind(tag, "<Enter>", lambda e: (c.itemconfigure(t, fill=self.P["text"]), c.configure(cursor="hand2")))
        c.tag_bind(tag, "<Leave>", lambda e: (c.itemconfigure(t, fill=color), c.configure(cursor="")))
        return x0, y1

    def _under(self, y):
        """Background colour at height y (the top of the panel carries a soft light gradient)."""
        g = self._grad_h
        if y >= g:
            return self.P["bg"]
        a, b, t = rgb(self.P["bg2"]), rgb(self.P["bg"]), max(0.0, y / g)
        return "#%02x%02x%02x" % tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))

    def _choice(self, x_right, y, key, options):
        """Right-aligned options; an accent underline glides to the selected one."""
        c, s, P = self.cv, self.s, self.P
        sel = None
        for value, label in reversed(options):
            on = self.st[key] == value
            t = c.create_text(x_right, y, text=label, anchor="ne", font=self.f_small)
            x0, _, x1, y1 = c.bbox(t)
            c.delete(t)
            self._btn(x0, y, label, self.f_small, P["text"] if on else P["faint"], lambda v=value: self._set(key, v))
            if on:
                sel = (x0, x1, y1)
            x_right = x0 - 11 * s
        if sel:
            u0, u1 = self._v(f"{key}.u0", sel[0], grow=False), self._v(f"{key}.u1", sel[1], grow=False)
            c.create_line(u0, sel[2] + 2 * s, u1, sel[2] + 2 * s, fill=P["accent"], width=max(1, round(1.5 * s)))

    def _meter(self, key, x0, x1, y, pct, color, notch=None):
        """Thin bar over a ruler (ticks every 10 %); `notch` marks where a steady pace would be."""
        c, s, P = self.cv, self.s, self.P
        h = max(2, round(4 * s))
        c.create_rectangle(x0, y, x1, y + h, fill=P["seg"], outline="")
        v = self._v(key, pct, delay=0.12)
        if v > 0.3:
            c.create_rectangle(x0, y, max(x0 + 2 * s, x0 + (x1 - x0) * min(v, 100) / 100), y + h, fill=color, outline="")
        for i in range(11):
            tx = round(x0 + (x1 - x0) * i / 10)
            c.create_line(tx, y + h + 2 * s, tx, y + h + (6 if i == 5 else 4) * s, fill=P["line"])
        if notch is not None:
            nx = round(x0 + (x1 - x0) * self._v(key + ".pace", notch, delay=0.3))
            c.create_line(nx, y - 3 * s, nx, y + h + 3 * s, fill=P["muted"], width=max(1, round(s)))
        return y + h + 6 * s

    def _dtext(self, x, y, text, anchor, font, fill, **kw):
        """A data text. While the selected period loads, a block of the same size stands in for it (skeleton), so
        the panel keeps the previous period's layout and height instead of collapsing; the blocks pulse softly."""
        if not self._skel:
            return self.cv.create_text(x, y, text=text, anchor=anchor, font=font, fill=fill, **kw)
        w, h = min(font.measure(text), kw.pop("width", 1e9)), font.metrics("linespace")
        x0 = x - w if anchor.endswith("e") else x
        y0 = y - h if anchor.startswith("s") else y
        tags = ("skel",) + tuple(kw.get("tags", ()))
        return self.cv.create_rectangle(x0, y0 + h * 0.24, x0 + w, y0 + h * 0.8, fill=self._skel_color(), outline="",
                                        tags=tags)

    def _skel_color(self):
        """Pulse between the track and the hairline colours, 1.4 s per breath."""
        a, b = rgb(self.P["seg"]), rgb(self.P["line"])
        t = 0.5 + 0.5 * math.sin(time.perf_counter() * 2 * math.pi / 1.4)
        return "#%02x%02x%02x" % tuple(round(a[i] + (b[i] - a[i]) * t) for i in range(3))

    def _pulse(self):
        """Recolour the skeleton blocks (no redraw) until the period's figures arrive."""
        self._pulse_job = None
        if self._skel and self.visible:
            self.cv.itemconfigure("skel", fill=self._skel_color())
            self._pulse_job = self.root.after(50, self._pulse)

    def _first_fit(self, options, font, width):
        """The first wording that fits `width` ("" when none does): a line's secondary text gives way, never overlaps."""
        return next((t for t in options if font.measure(t) <= width), "")

    def _fit(self, text, font, width):
        while font.measure(text) > width and len(text) > 2:
            text = text[:-2] + "…"
        return text

    def _background(self, w, h):
        """Soft light at the top, fading into the panel colour (PIL image, rebuilt only when the size or theme changes)."""
        key = (w, h, self.P["bg"], self.P["bg2"])
        if self._bg_key != key:
            col = Image.new("RGB", (1, h), self.P["bg"])
            px = col.load()
            for y in range(min(h, self._grad_h)):
                px[0, y] = rgb(self._under(y))
            self._bg_img, self._bg_key = ImageTk.PhotoImage(col.resize((w, h))), key
        self.cv.tag_lower(self.cv.create_image(0, 0, image=self._bg_img, anchor="nw"))

    # --- the panel ---
    def _draw(self):
        c, st = self.cv, self.st
        self._layout()
        s = self.s
        P = self.P = palette(st)
        self._ids = itertools.count()
        self._regions, self._region = [], None
        self._ring_hits, self._ring_readout, self._ring_hover = [], None, None  # limit rings: hover targets, readout
        self._grad_h = round(640 * s)  # the background gradient spans about the whole panel
        c.delete("all")
        if len(self._shapes) > 400:  # transitions leave many sizes behind; nothing on the canvas uses them now
            self._shapes = {}
        c.configure(bg=P["bg"])
        self.root.configure(bg=P["bg"])  # never a white flash while the canvas paints
        self.X0, self.X1 = X0, X1 = PAD * s, (st["width"] - PAD) * s
        self._wa = wa = (ctypes.c_long * 4)()
        ctypes.windll.user32.SystemParametersInfoW(0x30, 0, wa, 0)  # SPI_GETWORKAREA (physical px: DPI-aware)

        # header: mark + wordmark; the periods (main page) or the way back (settings page)
        y = 16 * s
        draw_logo(c, X0, y, 16 * s, P["text"], P["accent"], width=max(1, round(1.2 * s)))
        mark = c.create_text(X0 + 23 * s, y + 8 * s, text="tokscale", anchor="w", font=self.f_brand, fill=P["text"])
        # streak flame next to the wordmark: lit once today is active, grey while today still has to keep it
        tabs = sum(self.f_small.measure(l) for _, l in PERIODS) + 11 * s * (len(PERIODS) - 1)
        if self.streak and self.streak[0] > 0 and self.page != "settings":
            n, lit = self.streak
            fx = c.bbox(mark)[2] + 10 * s
            num = f"{n}"
            if fx + 17 * s + self.f_brand.measure(num) < X1 - tabs - 16 * s:
                flame, core = FIRE[P["theme"]] if lit else (P["faint"], P["seg"])
                draw_flame(c, fx, y - 1 * s, 13 * s, 18 * s, flame, core)
                c.create_text(fx + 17 * s, y + 8 * s, text=num, anchor="w", font=self.f_brand,
                              fill=P["text"] if lit else P["faint"])
        if self.page == "settings":
            self._btn(X1, y + 1 * s, "←  retour", self.f_small, P["muted"], self._back, anchor="ne")
        else:
            self._choice(X1, y + 1 * s, "days", PERIODS)
        y += 38 * s

        y = self._draw_settings(y) if self.page == "settings" else self._draw_main(y)

        # footer
        if self.page == "settings":
            c.create_text(X0, y - 1 * s, text="enregistré automatiquement", anchor="nw",
                          font=self.f_meta, fill=P["faint"])
        else:
            self._btn(X0, y - 1 * s, "personnaliser", self.f_small, P["muted"], self._open_settings)
            text, live = self._status or ("", False)
            if live:  # click: read again now, the limits too
                self._btn(X1, y - 1 * s, text, self.f_meta, P["faint"], self._refresh_now, anchor="ne")
            else:
                c.create_text(X1, y - 1 * s, text=text, anchor="ne", font=self.f_meta, fill=P["faint"])
        h = round(y + 24 * s)

        if self._skel and not self._pulse_job:
            self._pulse_job = self.root.after(50, self._pulse)
        # size, background and position above the tray in the work area
        w = round(st["width"] * s)
        self._background(w, h)
        c.configure(width=w, height=h)
        self.root.geometry(f"{w}x{h}+{wa[2] - w - round(MARGIN * s)}+{wa[3] - h - round(MARGIN * s) + self._slide}")

    def _rule(self, y):
        self.cv.create_line(self.X0, y, self.X1, y, fill=self.P["line"])
        return y + 14 * self.s

    def _draw_main(self, y):
        """Period line, then the blocks in the user's order; a hairline separates the figures, limits and split."""
        c, s, P, st, X0, X1 = self.cv, self.s, self.P, self.st, self.X0, self.X1
        # a period not read yet is drawn as a skeleton of the last one shown (same layout and height)
        p = self.cache.get(st["days"])
        self._skel = p is None and self._last_p is not None
        if self._skel:
            p = self._last_p
        elif p:
            self._last_p = p
        busy = st["days"] in self.loading or self._skel or not p
        self._status = ("lecture…", False) if busy else (f"↻  maj {hm(p['generated'])}", True)  # drawn in the footer
        self._chart, self._list = None, None
        self._shown_lims = data.shown_limits(self.lims or [], st["hidden_limits"])  # minus the windows the user hid
        group = {"hero": "f", "chart": "f", "io": "f", "cache": "f", "limits": "l", "split": "s"}
        prev, waiting = None, False
        for sec in st["sections"]:
            if sec == "limits" and not self._shown_lims:
                continue
            if not p and group[sec] == "f":  # nothing read yet at all: one line stands for the figures
                if waiting:
                    continue
                waiting = True
            if prev and group[prev] != group[sec]:
                y = self._rule(y + 4 * s)
            y = self._sec_waiting(y) if not p and group[sec] == "f" else getattr(self, "_sec_" + sec)(y, p)
            prev = sec
        return self._rule(y + 4 * s)

    def _sec_waiting(self, y):
        self.cv.create_text(self.X0 - 1 * self.s, y + 4 * self.s, text="lecture des fichiers…", anchor="nw",
                            font=self.f_text, fill=self.P["faint"])
        return y + 40 * self.s

    def _sec_hero(self, y, p):
        """Cost of the period, its change vs the previous one up to the same moment, tokens and messages."""
        c, s, P, st, X0, X1 = self.cv, self.s, self.P, self.st, self.X0, self.X1
        S, t = p["summary"], p["summary"]["totals"]
        big = self._dtext(X0 - 2 * s, y, cost(self._v("cost", t["cost"])), "nw", self.f_big, P["text"])
        prev = S.get("prev_cost")
        if prev and st["days"] in PREV_NAME:
            ratio = (t["cost"] - prev) / prev
            delta = f"{'↑' if ratio >= 0 else '↓'} {abs(ratio) * 100:.0f}{NB}%"
            self._dtext(X1, c.bbox(big)[3] - 9 * s, self._first_fit((f"{delta} vs {PREV_NAME[st['days']]}", delta),
                                                                    self.f_small, X1 - c.bbox(big)[2] - 12 * s),
                        "se", self.f_small, P["muted"])
        y += self.f_big.metrics("linespace") + 1 * s
        avg = f" · {cost(t['cost'] / S['days'])}/j" if st["days"] != 1 and S["days"] and "chart" not in st["sections"] else ""
        self._dtext(X0, y, f"{tok(self._v('tokens', t['tokens']))} tokens · {S['msgs']} messages{avg}", "nw",
                    self.f_small, P["muted"])
        return y + self.f_small.metrics("linespace") + 10 * s

    def _sec_chart(self, y, p):
        return self._draw_chart(p["summary"]["series"], self.X0, self.X1, y + 16 * self.s, self.P)

    def _sec_io(self, y, p):
        c, s, P, X0 = self.cv, self.s, self.P, self.X0
        t, col = p["summary"]["totals"], (self.X1 - self.X0) / 3
        for i, (k, v) in enumerate((("entrée", t["input"]), ("sortie", t["output"]), ("cache lu", t["cache_read"]))):
            c.create_text(X0 + i * col, y, text=k, anchor="nw", font=self.f_meta, fill=P["faint"])
            self._dtext(X0 + i * col, y + self.f_meta.metrics("linespace"), tok(self._v(k, v)), "nw", self.f_num, P["text"])
        return y + self.f_meta.metrics("linespace") + self.f_num.metrics("linespace") + 10 * s

    def _sec_cache(self, y, p):
        """What caching saved vs the same prompts billed as fresh input (data._row)."""
        c, s, P, X0, X1 = self.cv, self.s, self.P, self.X0, self.X1
        t = p["summary"]["totals"]
        if t["saved"] <= 0.005:
            return y
        lab = c.create_text(X0, y, text="le cache t'a évité", anchor="nw", font=self.f_small, fill=P["muted"])
        amount = self._dtext(c.bbox(lab)[2] + 6 * s, y - 1 * s, cost(self._v("saved", t["saved"])), "nw", self.f_num,
                             P["text"])
        share = f"{t['cache_read'] / max(1, t['input'] + t['cache_read'] + t['cache_write']) * 100:.0f}{NB}%"
        room = X1 - c.bbox(amount)[2] - 12 * s
        self._dtext(X1, y + 1 * s, self._first_fit((f"{share} du prompt en cache", f"{share} en cache"), self.f_meta, room),
                    "ne", self.f_meta, P["faint"])
        return y + self.f_num.metrics("linespace") + 8 * s

    def _lim_src(self, L, now):
        """(text, colour) of a client's reading: live "pro · direct"; otherwise its age in the warning colour (or the
        reason when it is actionable)."""
        src = ("direct" if now - L["ts"] < 90_000 else ago(L["ts"])) if L["live"] else \
            L["error"] if L["error"] == "connexion expirée" or not L.get("ts") else ago(L["ts"])
        return (L["plan"] + " · " if L.get("plan") else "") + src, self.P["faint"] if L["live"] else self.P["warn"]

    def _sec_limits(self, y, p):
        c, s, P, st, X0, X1 = self.cv, self.s, self.P, self.st, self.X0, self.X1
        now = time.time() * 1000
        left, style = st["limit_view"] == "left", st["limit_style"]
        head = c.create_text(X0, y, text="limites", anchor="nw", font=self.f_small, fill=P["muted"])
        hx = c.bbox(head)[2] + 8 * s
        if self._lims_busy:
            c.create_text(hx, y, text="actualisation…", anchor="nw", font=self.f_small, fill=P["faint"])
        elif self.on_refresh:  # ask the vendors again now (past the 5-min cache, never during a backoff)
            self._btn(hx, y, "↻", self.f_small, P["faint"], self._refresh_limits)
        self._choice(X1, y, "limit_view", (("used", "utilisé"), ("left", "restant")))
        y += 24 * s
        if style == "compact":
            return self._draw_compact(y, left, now, head)
        if style == "rings":
            return self._draw_rings(y, left, now)
        for L in self._shown_lims:
            name = c.create_text(X0, y, text=L["client"], anchor="nw", font=self.f_semi, fill=P["text"])
            src, src_fill = self._lim_src(L, now)
            room = X1 - c.bbox(name)[2] - 12 * s  # without the plan name before any "…"
            src = self._first_fit((src, src.split(" · ", 1)[-1]), self.f_meta, room) or self._fit(src, self.f_meta, room)
            src_item = c.create_text(X1, y + 2 * s, text=src, anchor="ne", font=self.f_meta, fill=src_fill)
            y += 24 * s
            # label column as wide as this client's longest label ("5 h", "semaine", "tous modèles"…)
            lw = min(140 * s, max([58 * s] + [self.f_small.measure(w["label"]) + 12 * s for w in L["windows"]]))
            if style == "combined" and L["windows"]:
                y = self._draw_combined(L, left, y, now, (src_item, src, src_fill))
            else:
                for w in L["windows"]:
                    y = self._draw_window(L["client"], w, left, X0, X1, y, now, P, lw)
            y += 2 * s
        return y

    def _draw_rings(self, y, left, now):
        """A ring per client, side by side, its short name under it; an arc per window from the outside in (5 h, then
        the week), each in its level colour (dimmer inward) with its steady-pace tick. No figures until hovered: an
        arc says its window on the line under the rings, the centre the whole client; idle, that line carries the
        run-out warnings."""
        c, s, P, X0, X1 = self.cv, self.s, self.P, self.X0, self.X1
        d, th, gap, sp = round(58 * s), 7 * s, 2.5 * s, 22 * s
        per = max(1, int((X1 - X0 + sp) // (d + sp)))
        lm = self.f_meta.metrics("linespace")
        rings = [L for L in self._shown_lims if L["windows"]]
        warns = []
        for k, L in enumerate(rings):
            n = min(per, len(rings) - k // per * per)  # rings on this line, centred
            x = X0 + (X1 - X0 - n * d - (n - 1) * sp) / 2 + (k % per) * (d + sp)
            ry = y + (k // per) * (d + lm + 12 * s)
            wins = L["windows"][:3]  # three arcs at most fit inside the ring
            arcs, hits = [], []
            for i, w in enumerate(wins):
                u = round(w["used"])
                gone = elapsed(w, now)
                color = tint(level(u, P), P, i)
                arcs.append((self._v(f"lim.{L['client']}.{w['label']}", 100 - u if left else u, delay=0.12 + 0.06 * i),
                             color, None if gone is None else (1 - gone if left else gone)))
                eta = runs_out(w, now)
                warn = "limite atteinte" if u >= 100 else f"vide vers {soon(eta)}" if eta else ""
                reset = (f"↻{NB}{soon(w['resets_at'])}" if w["resets_at"] > now
                         else "non entamée" if not w["resets_at"] else "réinitialisée")
                text = (f"{L['client']} · {w['label']} : {100 - u if left else u}{NB}% "
                        f"{'restant' if left else 'utilisé'} · {warn or reset}")
                ro = d / 2 - i * (th + gap)
                hits.append((ro - th - gap / 2, ro + gap / 2, text, P["warn"] if warn else P["text"]))
                if warn:
                    warns.append(f"{L['client'].replace('Antigravity · ', 'AG ')} {w['label'].replace('semaine', 'sem.')} {warn}")
            grow = [self._ring_scale.get((L["client"], i), 1.0) for i in range(len(arcs))]
            item = c.create_image(round(x + d / 2), round(ry + d / 2), anchor="center",
                                  image=self._ring_image(d, th, gap, arcs, grow))
            src, fill = self._lim_src(L, now)
            whole = f"{L['client']} · {src} · " + " · ".join(
                f"{w['label'].replace('semaine', 'sem.')} {100 - round(w['used']) if left else round(w['used'])}{NB}%"
                for w in wins)
            name = L["client"].replace("Antigravity · ", "AG ")
            name_fill = P["muted"] if L["live"] else P["warn"]
            label = c.create_text(x + d / 2, ry + d + 5 * s, text=self._fit(name, self.f_meta, d + sp - 4 * s),
                                  anchor="n", font=self.f_meta, fill=name_fill)
            self._ring_hits.append((x + d / 2, ry + d / 2, d / 2, hits, (whole, fill if not L["live"] else P["text"]),
                                    {"client": L["client"], "item": item, "label": label, "fill": name_fill, "d": d,
                                     "th": th, "gap": gap, "arcs": arcs}))
        y += -(-len(rings) // per) * (d + lm + 14 * s)
        idle = (self._fit(" · ".join(warns), self.f_meta, X1 - X0), P["warn"]) if warns else ("", P["faint"])
        item = c.create_text((X0 + X1) / 2, y, text=idle[0], anchor="n", font=self.f_meta, fill=idle[1])
        self._ring_readout = (item, idle, X1 - X0)
        return y + lm + 8 * s

    def _hover_ring(self, e):
        """The arc under the pointer (or a ring's centre) on the readout line under the rings; idle text elsewhere."""
        hit, focus, arc = None, None, None
        for cx, cy, r, arcs, whole, ring in self._ring_hits:
            dist = math.hypot(e.x - cx, e.y - cy)
            if dist <= r + 2 * self.s:
                focus = ring["client"]
                i = next((i for i, (ri, ro, _, _) in enumerate(arcs) if ri <= dist <= ro), None)
                hit, arc = (whole, None) if i is None else (arcs[i][2:], (focus, i))
                break
        if focus != self._ring_focus:  # the hovered client's name lights up
            self._ring_focus = focus
            for ring in (r[5] for r in self._ring_hits):
                self.cv.itemconfigure(ring["label"], fill=self.P["text"] if ring["client"] == focus else ring["fill"])
        if arc != self._arc_focus:
            self._arc_focus = arc
            if not self._ring_job:
                self._ring_tick()
        if hit == self._ring_hover or not self._ring_readout:
            return
        self._ring_hover = hit
        item, idle, width = self._ring_readout
        text, fill = hit or idle
        self.cv.itemconfigure(item, text=self._fit(text, self.f_meta, width), fill=fill)

    def _ring_tick(self):
        """One frame of the hover tween: each arc eases toward 1.6x its thickness (hovered) or back to 1x; a ring
        whose arcs moved is redrawn."""
        self._ring_job = None
        moving = False
        for ring in (r[5] for r in self._ring_hits):
            changed = False
            for i in range(len(ring["arcs"])):
                k = (ring["client"], i)
                cur, goal = self._ring_scale.get(k, 1.0), 1.6 if k == self._arc_focus else 1.0
                nxt = goal if not self.st["motion"] or abs(goal - cur) < 0.01 else cur + (goal - cur) * 0.3
                if nxt != cur:
                    self._ring_scale[k], changed = nxt, True
                    moving |= nxt != goal
            if changed:
                grow = [self._ring_scale.get((ring["client"], i), 1.0) for i in range(len(ring["arcs"]))]
                self.cv.itemconfigure(ring["item"], image=self._ring_image(ring["d"], ring["th"], ring["gap"],
                                                                           ring["arcs"], grow))
        if moving:
            self._ring_job = self.root.after(16, self._ring_tick)

    def _draw_compact(self, y, left, now, head):
        """A line per client: its name, then per window "5 h  45 %" over a thin meter; run-out warnings on a line of
        their own. Hovering a client shows where its figures come from in place of the "limites" heading."""
        c, s, P, X0, X1 = self.cv, self.s, self.P, self.X0, self.X1
        cw, rh = 86 * s, self.f_num.metrics("linespace")
        for L in self._shown_lims:
            wins = L["windows"]
            if not wins:
                continue
            top = y
            x = X1 - len(wins) * cw
            c.create_text(X0, y, text=self._fit(L["client"], self.f_text, x - X0 - 8 * s), anchor="nw", font=self.f_text,
                          fill=P["text"] if L["live"] else P["warn"])
            warns = []
            for i, w in enumerate(wins):
                u = round(w["used"])
                key = f"lim.{L['client']}.{w['label']}"
                v = self._v(key, 100 - u if left else u, delay=0.12 + 0.04 * i)
                cx1 = x + (i + 1) * cw
                vt = c.create_text(cx1, y, text=f"{round(self._v(key + '.txt', 100 - u if left else u))}{NB}%",
                                   anchor="ne", font=self.f_num, fill=P["text"] if u < 50 else level(u, P))
                vx = c.bbox(vt)[0]
                c.create_text(vx - 5 * s, y + 2 * s, text=self._fit(w["label"].replace("semaine", "sem."), self.f_meta,
                                                                    vx - (cx1 - cw) - 18 * s),
                              anchor="ne", font=self.f_meta, fill=P["faint"])
                mx0, my, th = cx1 - cw + 16 * s, y + rh + 3 * s, max(2, round(3 * s))
                c.create_rectangle(mx0, my, cx1, my + th, fill=P["seg"], outline="")
                if v > 0.3:
                    c.create_rectangle(mx0, my, max(mx0 + 2 * s, mx0 + (cx1 - mx0) * min(v, 100) / 100), my + th,
                                       fill=level(u, P), outline="")
                gone = elapsed(w, now)
                if gone is not None:
                    nx = round(mx0 + (cx1 - mx0) * (1 - gone if left else gone))
                    c.create_line(nx, my - 2 * s, nx, my + th + 2 * s, fill=P["muted"], width=max(1, round(s)))
                eta = runs_out(w, now)
                if u >= 100 or eta:
                    name = w["label"].replace("semaine", "sem.")
                    warns.append(f"{name} : limite atteinte" if u >= 100 else f"{name} vide vers {soon(eta)}")
            y += rh + 12 * s
            if warns:
                c.create_text(X0, y - 4 * s, text=self._fit(" · ".join(warns), self.f_meta, X1 - X0), anchor="nw",
                              font=self.f_meta, fill=P["warn"])
                y += self.f_meta.metrics("linespace") + 2 * s
            src, fill = self._lim_src(L, now)
            text = self._fit(f"{L['client']} : {src}", self.f_small, X1 - X0 - 120 * s)
            self._regions.append((X0, top - 4 * s, X1, y - 4 * s,
                                  lambda t=text, f=fill: c.itemconfigure(head, text=t, fill=f),
                                  lambda: c.itemconfigure(head, text="limites", fill=P["muted"])))
        return y + 2 * s

    def _draw_combined(self, L, left, y, now, src=None):
        """One bar per client: a line per window inside a single track (5 h on top, then the week), each with its
        level colour and steady-pace notch. With the usual pair, the 5 h values sit above the bar and the week's
        below it, each next to its own line; otherwise the values follow under the bar. Then any run-out warning."""
        c, s, P, X0, X1 = self.cv, self.s, self.P, self.X0, self.X1
        wins = L["windows"]
        th, gap = max(2, round(4 * s)), max(1, round(2 * s))
        line_h = self.f_num.metrics("linespace") + 4 * s
        pair = len(wins) == 2

        def group(w, x, ty, dry=False):
            """'5 h  21 %  ↻ 08:50' starting at (x, ty); returns its right edge. dry: measure only."""
            u = round(w["used"])
            v = round(self._v(f"lim.{L['client']}.{w['label']}.txt", 100 - u if left else u))
            parts = [(w["label"].replace("semaine", "sem."), self.f_meta, P["faint"]), (f"{v}{NB}%", self.f_num, P["text"]),
                     (f"↻{NB}{soon(w['resets_at'])}" if w["resets_at"] > now
                      else "non entamée" if not w["resets_at"] else "réinitialisée", self.f_meta, P["faint"])]
            if dry:
                return x + sum(font.measure(text) + 6 * s for text, font, _ in parts)
            for text, font, fill in parts:
                x = c.bbox(c.create_text(x, ty, text=text, anchor="nw", font=font, fill=fill))[2] + 6 * s
            return x

        def beside(w, x_end, ty):
            """The window's run-out warning, right-aligned on its own value line (shortest wording that fits);
            on the next line only if even 'vide 05:31' cannot fit. Returns the extra height used."""
            u, eta = round(w["used"]), runs_out(w, now)
            opts = ["limite atteinte"] if u >= 100 else                 [f"vide vers {soon(eta)} à ce rythme", f"vide vers {soon(eta)}", f"vide {soon(eta)}"] if eta else []
            if not opts:
                return 0
            fit = next((t for t in opts if x_end + 8 * s + self.f_meta.measure(t) <= X1), None)
            if fit:
                c.create_text(X1, ty + 1 * s, text=fit, anchor="ne", font=self.f_meta, fill=P["warn"])
                return 0
            c.create_text(X0, ty + line_h - 2 * s, text=self._fit(opts[0], self.f_meta, X1 - X0), anchor="nw",
                          font=self.f_meta, fill=P["warn"])
            return self.f_meta.metrics("linespace")

        if pair:  # 5 h above the bar, its warning on the same line
            y += beside(wins[0], group(wins[0], X0, y), y)
            y += line_h - 1 * s
        top = y + 1 * s
        bottom = top + len(wins) * th + (len(wins) - 1) * gap
        c.create_rectangle(X0 - gap, top - gap, X1 + gap, bottom + gap, fill=P["seg"], outline="")
        for i, w in enumerate(wins):
            u = round(w["used"])
            v = self._v(f"lim.{L['client']}.{w['label']}", 100 - u if left else u, delay=0.12 + 0.06 * i)
            ly = top + i * (th + gap)
            if v > 0.3:
                c.create_rectangle(X0, ly, max(X0 + 2 * s, X0 + (X1 - X0) * min(v, 100) / 100), ly + th,
                                   fill=level(u, P), outline="")
            gone = elapsed(w, now)
            if gone is not None:
                nx = round(X0 + (X1 - X0) * (1 - gone if left else gone))
                c.create_line(nx, ly - gap, nx, ly + th + gap, fill=P["muted"], width=max(1, round(s)))
        y = bottom + gap + 5 * s
        if pair:  # the week below the bar, its warning on the same line
            y += beside(wins[1], group(wins[1], X0, y), y)
        else:  # one or several pools: left to right, wrapping
            x = X0
            for w in wins:
                if x > X0 and group(w, x, y, dry=True) > X1:
                    x, y = X0, y + line_h
                x = group(w, x, y) + 10 * s
        y += line_h
        # several pools: their warnings under the values (with the pair they sit beside their own line)
        for w in ([] if pair else wins):
            eta, u = runs_out(w, now), round(w["used"])
            if u >= 100 or eta:
                name = w["label"].replace("semaine", "sem.")
                text = f"{name} : limite atteinte" if u >= 100 else f"{name} : vide vers {soon(eta)} à ce rythme"
                c.create_text(X0, y, text=self._fit(text, self.f_meta, X1 - X0), anchor="nw", font=self.f_meta,
                              fill=P["warn"])
                y += self.f_meta.metrics("linespace") + 2 * s
        names = [w["label"].replace("semaine", "sem.") for w in wins]
        lines_help = self._fit(("lignes : " + " / ".join(names)) if len(wins) > 1 else names[0], self.f_meta, 200 * s)
        if any(w.get("minutes") for w in wins):
            lines_help = self._fit(lines_help + " · trait = rythme", self.f_meta, 220 * s)
        if src:  # hovering the bar explains it in place of the client's "pro · direct"
            item, text, fill = src
            self._regions.append((X0, top - 4 * s, X1, bottom + 4 * s,
                                  lambda: c.itemconfigure(item, text=lines_help, fill=P["muted"]),
                                  lambda: c.itemconfigure(item, text=text, fill=fill)))
        return y + 2 * s

    def _sec_split(self, y, p):
        """Split by client / model / project / session; each row's background is its share of the period's cost.
        `rows` lines, or as many as the screen allows once expanded; the wheel scrolls; hover shows a row's details."""
        c, s, P, st, X0, X1, wa = self.cv, self.s, self.P, self.st, self.X0, self.X1, self._wa
        rows = st["rows"]
        kind = st["breakdown"]
        c.create_text(X0, y, text="répartition", anchor="nw", font=self.f_small, fill=P["muted"])
        self._choice(X1, y, "breakdown", BREAKDOWNS)
        y += 26 * s
        items = p["summary"][kind] if p else []
        line = max(26 * s, self.f_text.metrics("linespace") + 8 * s)
        room = int((wa[3] - wa[1] - 2 * MARGIN * s - y - 76 * s) // line)
        shown = min(len(items), max(rows, room) if self.expanded else rows)
        self._off = max(0, min(self._off, len(items) - shown))
        total = p and (p["summary"]["totals"]["cost"] or 0)
        top, detail = y, None
        detail2 = idle = idle2 = None  # filled after the rows; the hover callbacks read them then
        for i, a in enumerate(items[self._off:self._off + shown]):
            tag = f"row{i}"
            rowbg = self._under(y)  # the gradient's colour here, so the row is invisible until hovered
            row = c.create_rectangle(X0 - 6 * s, y - 3 * s, X1 + 6 * s, y + line - 6 * s, fill=rowbg, outline="",
                                     tags=(tag,))
            share = self._v(f"share.{kind}.{a['name']}", a["cost"] / total if total else 0, delay=0.15 + min(i, 8) * 0.05)
            if share > 0.002 and not self._skel:
                c.create_rectangle(X0 - 6 * s, y - 3 * s, X0 - 6 * s + (X1 - X0 + 12 * s) * share, y + line - 6 * s,
                                   fill=P["seg"], outline="", tags=(tag,))
            # the name takes all the room up to the token count; hovering shows it in full with the row's details
            toks = self._dtext(X1 - 78 * s, y + 3 * s, tok(a["tokens"]), "ne", self.f_meta, P["faint"], tags=(tag,))
            full = item_name(kind, a["name"], a)
            self._dtext(X0, y, self._fit(full, self.f_text, c.bbox(toks)[0] - 10 * s - X0), "nw", self.f_text,
                        P["text"], tags=(tag,))
            self._dtext(X1, y + 1 * s, cost(self._v(f"cost.{kind}.{a['name']}", a["cost"])), "ne", self.f_num,
                        P["text"], tags=(tag,))
            room_w = X1 - X0 - (70 * s if len(items) > rows else 0)
            name_t, info_t = self._fit(full, self.f_small, room_w), item_detail(kind, a)  # details wrap, never cut
            if not self._skel:  # no hover details on a skeleton
                c.tag_bind(tag, "<Enter>", lambda e, r=row, n=name_t, t=info_t: (
                    c.itemconfigure(r, fill=P["hover"]), c.itemconfigure(detail, text=n, fill=P["text"]),
                    c.itemconfigure(detail2, text=t, fill=P["muted"])))
                c.tag_bind(tag, "<Leave>", lambda e, r=row, b=rowbg: (
                    c.itemconfigure(r, fill=b), c.itemconfigure(detail, text=idle, fill=P["faint"]),
                    c.itemconfigure(detail2, text=idle2, fill=P["faint"])))
            y += line
        self._list = (X0, top, X1, y, len(items), shown)  # wheel scrolls this region
        if p and not items:
            c.create_text(X0, y, text=f"aucune activité {PERIOD_NAME[st['days']]}", anchor="nw", font=self.f_small,
                          fill=P["muted"])
            y += 22 * s
        elif items:
            # line 1: hint or the hovered row's full name; below, its details wrapped over up to two lines
            more = "réduire" if self.expanded else f"+ {len(items) - shown} autres"
            room = X1 - X0 - (self.f_small.measure(more) + 12 * s if len(items) > rows else 0)
            span = f"{self._off + 1}–{self._off + shown} sur {len(items)}"
            idle = (self._first_fit((f"{span} · molette pour défiler", span), self.f_small, room) if shown < len(items)
                    else f"{len(items)} {dict(BREAKDOWNS)[kind]}")
            idle2 = "survolez une ligne : nom complet et détail"
            detail = self._dtext(X0, y, idle, "nw", self.f_small, P["faint"])
            l1 = self.f_small.metrics("linespace") + 2 * s
            detail2 = self._dtext(X0, y + l1, idle2, "nw", self.f_meta, P["faint"], width=X1 - X0)
            if len(items) > rows and not self._skel:
                self._btn(X1, y, more, self.f_small, P["muted"], self._toggle_expand, anchor="ne")
            y += l1 + 2 * self.f_meta.metrics("linespace") + 4 * s
        return y

    # --- settings page ---
    def _open_settings(self):
        self.page = "settings"
        self._draw()

    def _back(self):
        self.page = "main"
        self._start(intro=False)

    # --- settings page: four short tabs, one kind of control per kind of choice ---
    def _ctrl_h(self):
        return round(self.f_small.metrics("linespace") + 8 * self.s)

    def _head(self, y, text):
        """Group heading inside a tab."""
        self.cv.create_text(self.X0, y, text=text, anchor="nw", font=self.f_meta, fill=self.P["faint"])
        return y + self.f_meta.metrics("linespace") + 6 * self.s

    def _row(self, y, label, hint=None, dim=False):
        """Left side of a setting row: its name, a hint under it. Returns (top of a _ctrl_h() control centred on the
        row, bottom of the row)."""
        c, s, P = self.cv, self.s, self.P
        H, lt, lm = self._ctrl_h(), self.f_text.metrics("linespace"), self.f_meta.metrics("linespace")
        rh = max(H, lt + (lm if hint else 0))
        ty = y + (rh - lt - (lm if hint else 0)) / 2
        c.create_text(self.X0, ty, text=label, anchor="nw", font=self.f_text, fill=P["faint"] if dim else P["text"])
        self._hint = c.create_text(self.X0, ty + lt, text=hint, anchor="nw", font=self.f_meta, fill=P["faint"])             if hint else None
        return y + (rh - H) / 2, y + rh + 8 * s

    def _clickable(self, y0, y1, cmd):
        """Everything drawn so far in the band y0–y1 becomes one button: hover tint, hand cursor, click."""
        c, s, P = self.cv, self.s, self.P
        tag, bg = f"hit{next(self._ids)}", self._under(y0)
        r = c.create_rectangle(self.X0 - 8 * s, y0, self.X1 + 8 * s, y1, fill=bg, outline="")
        c.addtag_overlapping(tag, self.X0 - 8 * s + 1, y0 + 1, self.X1 + 8 * s - 1, y1 - 1)
        c.tag_lower(r)
        c.tag_bind(tag, "<Button-1>", lambda e: cmd())
        c.tag_bind(tag, "<Enter>", lambda e: (c.itemconfigure(r, fill=P["hover"]), c.configure(cursor="hand2")))
        c.tag_bind(tag, "<Leave>", lambda e: (c.itemconfigure(r, fill=bg), c.configure(cursor="")))

    def _segmented(self, x1, y, options, current, pick, key, x0=None):
        """Options in a rounded track; the current one sits on an accent pill that glides between them. Right-aligned
        at x1 with natural widths, or spread evenly from x0. Returns the track's left edge."""
        c, s, P = self.cv, self.s, self.P
        H, pad, inset = self._ctrl_h(), 10 * s, 2 * s
        n = len(options)
        ws = ([(x1 - x0 - 2 * inset) / n] * n if x0 is not None
              else [self.f_small.measure(label) + 2 * pad for _, label in options])
        x0 = x1 - sum(ws) - 2 * inset
        xs = [x0 + inset + sum(ws[:i]) for i in range(n)]
        tag = f"sg{next(self._ids)}"
        self._shape(x0, y, x1, y + H, H / 2, fill=P["seg"], tags=(tag,))
        sel = next((i for i, (v, _) in enumerate(options) if v == current), None)
        if sel is not None:
            a = self._v(f"seg.{key}.a", xs[sel], grow=False)
            b = self._v(f"seg.{key}.b", xs[sel] + ws[sel], grow=False)
            self._shape(a, y + inset, b, y + H - inset, (H - 2 * inset) / 2, fill=P["accent"], tags=(tag,))
        for i, (_, label) in enumerate(options):
            c.create_text(xs[i] + ws[i] / 2, y + H / 2, text=label, anchor="center", font=self.f_small,
                          fill=P["on_accent"] if i == sel else P["muted"], tags=(tag,))

        def click(e):
            i = next((i for i in range(n) if e.x < xs[i] + ws[i]), n - 1)
            if i != sel:
                pick(options[i][0])
        c.tag_bind(tag, "<Button-1>", click)
        c.tag_bind(tag, "<Enter>", lambda e: c.configure(cursor="hand2"))
        c.tag_bind(tag, "<Leave>", lambda e: c.configure(cursor=""))
        return x0

    def _switch(self, x1, y, on, key):
        """On / off switch right-aligned at x1, its knob sliding; drawn only (the caller makes the row clickable).
        Returns its left edge."""
        c, s, P = self.cv, self.s, self.P
        H = self._ctrl_h()
        h = round(H * 0.78)
        w, ty = round(h * 1.75), y + (H - h) / 2
        t = self._v(f"sw.{key}", 1.0 if on else 0.0, grow=False)
        self._shape(x1 - w, ty, x1, ty + h, h / 2, fill=mix(P["bar"], P["accent"], round(t, 2)))
        k = h - 4 * s
        kx = x1 - w + 2 * s + (w - h) * t
        self._shape(kx, ty + 2 * s, kx + k, ty + 2 * s + k, k / 2, fill=P["bg2"] if P["theme"] == "light" else P["text"])
        return x1 - w

    def _seg_row(self, y, label, key, options, hint=None, style=False):
        """A setting chosen among a few values: name on the left, segmented control on the right."""
        top, bottom = self._row(y, label, hint)
        pick = (lambda v: self._set_style(key, v)) if style else (lambda v: self._set(key, v))
        self._segmented(self.X1, top, options, self.st[key], pick, key)
        return bottom

    def _switch_row(self, y, label, on, cmd, key, hint=None):
        top, bottom = self._row(y, label, hint)
        self._switch(self.X1, top, on, key)
        self._clickable(y - 4 * self.s, bottom - 4 * self.s, cmd)
        return bottom

    def _draw_settings(self, y):
        self._segmented(self.X1, y, SETTINGS_TABS, self._stab, self._set_tab, "stab", x0=self.X0)
        y += self._ctrl_h() + 18 * self.s
        y = {"panel": self._tab_panel, "colors": self._tab_colors, "limits": self._tab_limits,
             "icon": self._tab_icon}[self._stab](y)
        return self._rule(y + 2 * self.s)

    def _set_tab(self, tab):
        self._stab = tab
        self._start(intro=False)

    def _tab_panel(self, y):
        """Blocks shown (switch) and their order (↑ ↓), then sizes and motion."""
        s, P, st, X1 = self.s, self.P, self.st, self.X1
        y = self._head(y, "blocs du panneau, dans l'ordre")
        shown = st["sections"]
        for i, sec in enumerate(shown + [k for k in data.SECTIONS if k not in shown]):
            on = sec in shown
            top, bottom = self._row(y, SECTION_NAME[sec], dim=not on)
            x = self._switch(X1, top, on, f"sec.{sec}")
            self._clickable(y - 4 * s, bottom - 4 * s, lambda k=sec: self._toggle_section(k))
            if on:  # order buttons on top of the row's button
                ty = top + (self._ctrl_h() - self.f_text.metrics("linespace")) / 2
                if i < len(shown) - 1:
                    self._btn(x - 14 * s, ty, "↓", self.f_text, P["muted"], lambda k=sec: self._move_section(k, 1),
                              anchor="ne")
                if i > 0:
                    self._btn(x - 40 * s, ty, "↑", self.f_text, P["muted"], lambda k=sec: self._move_section(k, -1),
                              anchor="ne")
            y = bottom
        y = self._head(y + 8 * s, "affichage")
        y = self._seg_row(y, "taille du texte", "scale", ((0.9, "90 %"), (1.0, "100 %"), (1.15, "115 %"), (1.3, "130 %")))
        y = self._seg_row(y, "largeur", "width", ((300, "étroit"), (340, "normal"), (400, "large")))
        y = self._seg_row(y, "lignes de répartition", "rows", ((4, "4"), (6, "6"), (10, "10")))
        y = self._switch_row(y, "animations", st["motion"], lambda: self._set("motion", not st["motion"]), "motion")
        return self._switch_row(y, "lancer au démarrage", data.startup_enabled(), self._toggle_startup, "startup",
                                hint="à l'ouverture de session Windows")

    def _tab_colors(self, y):
        """Background swatches (the theme row only for the automatic background), then the accent."""
        c, s, P, st, X0, X1 = self.cv, self.s, self.P, self.st, self.X0, self.X1
        _, y = self._row(y, "fond", data.BACKGROUNDS[st["background"]][0])
        name_item, chosen = self._hint, data.BACKGROUNDS[st["background"]][0]
        # an even grid: six per line, as wide as the panel allows; hovering one says its name
        per, gap = 6, round(10 * s)
        size = min(round(34 * s), int((X1 - X0 - (per - 1) * gap) / per))
        x0 = X0 + (X1 - X0 - per * size - (per - 1) * gap) / 2
        r = round(7 * s)
        for i, key in enumerate(data.BACKGROUNDS):
            x, sy = round(x0 + (i % per) * (size + gap)), round(y + (i // per) * (size + gap))
            tag = f"bg{key}"
            if st["background"] == key:
                self._shape(x - 4 * s, sy - 4 * s, x + size + 4 * s, sy + size + 4 * s, r + 4 * s, outline=P["accent"],
                            width=2 * s)
            c.create_image(x, sy, image=self._swatch(key, size, r), anchor="nw", tags=(tag,))
            self._shape(x, sy, x + size, sy + size, r, outline=P["line"], width=max(1.0, s), tags=(tag,))
            c.tag_bind(tag, "<Button-1>", lambda e, k=key: self._set_style("background", k))
            c.tag_bind(tag, "<Enter>", lambda e, n=data.BACKGROUNDS[key][0]: (
                c.configure(cursor="hand2"), c.itemconfigure(name_item, text=n, fill=P["text"])))
            c.tag_bind(tag, "<Leave>", lambda e: (c.configure(cursor=""),
                                                  c.itemconfigure(name_item, text=chosen, fill=P["faint"])))
        y += -(-len(data.BACKGROUNDS) // per) * (size + gap) + 8 * s
        if st["background"] == "auto":  # a preset background brings its own theme
            y = self._seg_row(y, "thème", "theme", (("auto", "Windows"), ("dark", "sombre"), ("light", "clair")),
                              style=True)
        top, y = self._row(y, "accent", data.ACCENTS[st["accent"]][0])
        acc_item, acc_name = self._hint, data.ACCENTS[st["accent"]][0]
        d, gap, x = round(self._ctrl_h() * 0.9), 7 * s, X1
        for name in reversed(list(data.ACCENTS)):
            col = data.ACCENTS[name][2 if P["theme"] == "light" else 1]
            x -= d
            tag = f"acc{name}"
            cy = top + (self._ctrl_h() - d) / 2
            if st["accent"] == name:
                self._shape(x - 3 * s, cy - 3 * s, x + d + 3 * s, cy + d + 3 * s, d / 2 + 3 * s, outline=P["text"],
                            width=1.5 * s)
            self._shape(x, cy, x + d, cy + d, d / 2, fill=col, tags=(tag,))
            c.tag_bind(tag, "<Button-1>", lambda e, n=name: self._set_style("accent", n))
            c.tag_bind(tag, "<Enter>", lambda e, n=data.ACCENTS[name][0]: (
                c.configure(cursor="hand2"), c.itemconfigure(acc_item, text=n, fill=P["text"])))
            c.tag_bind(tag, "<Leave>", lambda e: (c.configure(cursor=""),
                                                  c.itemconfigure(acc_item, text=acc_name, fill=P["faint"])))
            x -= gap
        return y

    def _tab_limits(self, y):
        """How limits read, the alerts, then which windows are followed (a hidden one leaves the panel, the icon, the
        tooltip and the alerts)."""
        s, st = self.s, self.st
        y = self._seg_row(y, "valeurs", "limit_view", (("used", "utilisé"), ("left", "restant")))
        _, y = self._row(y, "style", STYLE_HINT[st["limit_style"]])
        self._segmented(self.X1, y - 2 * s, (("split", "séparées"), ("combined", "une barre"), ("rings", "anneaux"),
                                             ("compact", "compact")), st["limit_style"],
                        lambda v: self._set("limit_style", v), "limit_style", x0=self.X0)
        y += self._ctrl_h() + 10 * s
        y = self._switch_row(y, "alertes Windows", st["notify"], lambda: self._set("notify", not st["notify"]),
                             "notify", hint="à 80 % et 95 % d'une limite")
        if not self.lims:
            return y
        y = self._head(y + 8 * s, "limites suivies (masquées partout ailleurs)")
        hidden = set(st["hidden_limits"])
        for L in self.lims:
            for w in L["windows"]:
                key = f"{L['client']}|{w['label']}"
                y = self._switch_row(y, f"{L['client']} · {w['label']}", key not in hidden,
                                     lambda k=key: self._toggle_limit(k), f"lim.{key}")
        return y

    def _tab_icon(self, y):
        """A preview of the tray icon, then what it shows: today's cost, the most-used limit, or per client its
        most-used window or one window."""
        c, s, P, st, X0, X1 = self.cv, self.s, self.P, self.st, self.X0, self.X1
        import tokscale_tray as tray  # already loaded in the tray process
        lims = data.shown_limits(self.lims or [], st["hidden_limits"])
        today = self.cache.get(1)
        cost_ = today["summary"]["totals"]["cost"] if today else 0.0
        size = round(36 * s)
        light = tray.taskbar_light()  # on a tile of the taskbar's colour, as it shows there
        icon = tray.make_icon(*tray.icon_content(st["icon"], cost_, lims, st["limit_view"]),
                              accent=data.ACCENTS[st["accent"]][1], size=64, light=light)
        img = Image.new("RGBA", icon.size, "#eeeeee" if light else "#1c1c1c")
        img.alpha_composite(icon)
        img = img.resize((size, size), Image.LANCZOS)
        self._icon_img = ImageTk.PhotoImage(img)
        c.create_image(X0, y, image=self._icon_img, anchor="nw")
        name = dict(tray.icon_options(lims)).get(st["icon"], "")
        tx = X0 + size + 12 * s
        c.create_text(tx, y + size / 2, text="aperçu de l'icône", anchor="sw", font=self.f_meta, fill=P["faint"])
        c.create_text(tx, y + size / 2, text=self._fit(name, self.f_text, X1 - tx), anchor="nw", font=self.f_text,
                      fill=P["text"])
        y += size + 16 * s
        opts = [("cost", "coût du jour"), ("max", "limite la plus utilisée")]
        if any(L["client"].startswith("Antigravity") for L in lims):
            opts.append(("agy", "Antigravity, la plus utilisée"))
        r = round(self._ctrl_h() * 0.62)
        for value, label in opts:  # radio rows
            top, bottom = self._row(y, label)
            cy = top + self._ctrl_h() / 2
            on = st["icon"] == value
            self._shape(X1 - r, cy - r / 2, X1, cy + r / 2, r / 2, outline=P["accent"] if on else P["muted"],
                        width=1.5 * s)
            if on:
                self._shape(X1 - r * 0.75, cy - r / 4, X1 - r * 0.25, cy + r / 4, r / 4, fill=P["accent"])
            self._clickable(y - 4 * s, bottom - 4 * s, lambda v=value: self._set("icon", v))
            y = bottom
        if any(L["windows"] for L in lims):
            y = self._head(y + 8 * s, "ou une limite précise (max = sa plus utilisée)")
        for L in lims:
            if not L["windows"]:
                continue
            options = [(f"top:{L['client']}", "max")] + [
                (f"win:{L['client']}|{w['label']}", w["label"].replace("semaine", "sem.")) for w in L["windows"]]
            top, bottom = self._row(y, L["client"])
            self._segmented(X1, top, options, st["icon"], lambda v: self._set("icon", v), f"icon.{L['client']}")
            y = bottom
        y = self._head(y + 8 * s, "mise à jour automatique")
        return self._seg_row(y, "toutes les (min)", "refresh", ((1, "1"), (2, "2"), (5, "5"), (15, "15")),
                             hint="limites : au plus toutes les 5 min")

    def _swatch(self, name, size, radius):
        """A small gradient tile for a background preset ("auto": its dark and light halves), rounded and
        anti-aliased (mask drawn 4x larger)."""
        key = (name, size, radius)
        if key not in self._swatches:
            def grad(top, bottom, w):
                col = Image.new("RGB", (1, size))
                for y in range(size):
                    col.putpixel((0, y), rgb(mix(top, bottom, y / max(1, size - 1))))
                return col.resize((w, size))
            _, top, bottom, _ = data.BACKGROUNDS[name]
            if top:
                img = grad(top, bottom, size)
            else:
                img = Image.new("RGB", (size, size))
                img.paste(grad(DARK["bg2"], DARK["bg"], size // 2), (0, 0))
                img.paste(grad(LIGHT["bg2"], LIGHT["bg"], size - size // 2), (size // 2, 0))
            mask = Image.new("L", (size * 4, size * 4), 0)
            ImageDraw.Draw(mask).rounded_rectangle([0, 0, size * 4 - 1, size * 4 - 1], radius=radius * 4, fill=255)
            img = img.convert("RGBA")
            img.putalpha(mask.resize((size, size), Image.LANCZOS))
            self._swatches[key] = ImageTk.PhotoImage(img)
        return self._swatches[key]

    def _toggle_limit(self, key):
        cur = list(self.st["hidden_limits"])
        cur = [k for k in cur if k != key] if key in cur else cur + [key]
        self._set("hidden_limits", cur)

    def _toggle_startup(self):
        data.set_startup(not data.startup_enabled())
        self._start(intro=False)

    def _toggle_section(self, sec):
        cur = list(self.st["sections"])
        cur = [k for k in cur if k != sec] if sec in cur else cur + [sec]
        self._set("sections", cur)

    def _move_section(self, sec, step):
        cur = list(self.st["sections"])
        i = cur.index(sec)
        j = max(0, min(len(cur) - 1, i + step))
        cur[i], cur[j] = cur[j], cur[i]
        self._set("sections", cur)

    def _set_style(self, key, value):
        """Background or accent: saved, then redrawn with the window border recoloured."""
        self.st = data.save_settings(**{key: value})
        self._restyle()
        self.on_settings()

    def _draw_chart(self, series, X0, X1, y, P):
        """Activity bars (cost, or tokens for free local models), the current hour / day in the accent. The scale stops
        at 1.6 x the 90th percentile of active buckets when a few big ones would flatten the rest: those are cut
        (a notch near their top; hover still reads their value). A dotted line marks the
        average of the active buckets. The chart shows the period's buckets, scrolled back by self._pan (wheel): the
        dates shown sit in the corner until a bar is hovered. Time axis, then peak / average / total of what is shown."""
        c, s = self.cv, self.s
        total, n = len(series["cost"]), series.get("view", len(series["cost"]))
        self._pan = pan = max(0, min(total - n, self._pan))
        begin = total - n - pan
        now_i = (datetime.now().hour + total - 24 if series["unit"] == "h" else total - 1) - begin
        series = {**series, "start": bucket_date(series, begin).timestamp() * 1000,
                  "cost": series["cost"][begin:begin + n], "tokens": series["tokens"][begin:begin + n]}
        is_cost = any(series["cost"])
        vals = series["cost"] if is_cost else series["tokens"]
        h = round(54 * s)
        fmt = (lambda v: cost(v)) if is_cost else (lambda v: tok(v) + NB + "tok.")
        active = sorted(v for v in vals if v > 0)
        avg = sum(active) / len(active) if active else 0
        top = active[-1] if active else 1
        if len(active) >= 5:  # a few big days would flatten the rest: cap the scale, cut the bars above it
            cap = active[int(0.9 * (len(active) - 1))] * 1.6
            top = cap if active[-1] > cap * 1.15 else top
        idle = span_label(series, n) if pan else ""  # at now the axis already says the dates
        title_text = f"activité {UNIT_NAME[series['unit']]}"
        idle = self._fit(idle, self.f_meta, X1 - X0 - self.f_meta.measure(title_text) - 12 * s) if idle else ""
        title = self._dtext(X0, y - 16 * s, title_text, "nw", self.f_meta, P["faint"])
        readout = self._dtext(X1, y - 16 * s, idle, "ne", self.f_meta, P["faint"])
        gap = (2 if n <= 31 else 1) * s
        step = (X1 - X0 + gap) / n
        base = y + h
        bars = []
        for i, v in enumerate(vals):
            xa = X0 + i * step
            if v <= 0:  # empty bucket: a short stub keeps the time scale readable
                self._v(f"bar.{series['unit']}.{n}.{i}", 0)  # its bar grows from nothing when scrolled onto activity
                c.create_rectangle(round(xa), base - max(1, round(2 * s)), round(xa + step - gap), base, fill=P["seg"],
                                   outline="")
                bars.append((None, None))
                continue
            bh = self._v(f"bar.{series['unit']}.{n}.{i}", min(v, top) / top * h, delay=0.1 + 0.3 * i / n)
            color = self._skel_color() if self._skel else P["accent"] if i == now_i else P["bar"]
            item = c.create_rectangle(round(xa), round(base - max(1.0, bh)), round(xa + step - gap), base,
                                      fill=color, outline="", tags=("skel",) if self._skel else ()) if bh > 0.2 else None
            bars.append((item, color))
            if v > top and bh > 8 * s:  # cut by the cap: a background-coloured notch near the top of the bar
                ny = round(base - bh + 4 * s)
                c.create_rectangle(round(xa) - 1, ny, round(xa + step - gap) + 1, ny + max(2, round(2 * s)),
                                   fill=self._under(ny), outline="")
        if avg and not self._skel:  # average of the active buckets
            ay = round(base - self._v(f"avg.{series['unit']}.{n}", min(avg, top) / top * h))
            c.create_line(X0, ay, X1, ay, fill=P["muted"], dash=(2, 3))
        c.create_line(X0, base, X1, base, fill=P["line"])
        # time axis: labels centred under their bar (kept inside the chart), never overlapping; the last one first
        placed = []
        for i, label in sorted(chart_ticks(series, n, now=not pan), key=lambda t: t[0] != n - 1 and series["unit"] != "h"):
            w = self.f_meta.measure(label)
            cx = X0 + i * step + (step - gap) / 2
            lx = min(max(cx - w / 2, X0), X1 - w)
            if all(lx + w + 6 * s < a or lx > b + 6 * s for a, b in placed):
                placed.append((lx, lx + w))
                c.create_line(round(cx), base, round(cx), base + 3 * s, fill=P["line"])
                self._dtext(lx, base + 5 * s, label, "nw", self.f_meta, P["faint"])
        self._chart = None if self._skel else {  # no bar readout on a skeleton
            "x0": X0, "x1": X1, "y0": y, "y1": base, "step": step, "bars": bars, "values": vals, "total": total, "title": title,
            "series": series, "is_cost": is_cost, "readout": readout, "idle": idle, "hover": None}
        y = base + 5 * s + self.f_meta.metrics("linespace") + 8 * s
        blocks = activity_blocks(series, vals, is_cost)
        if not pan and "hero" in self.st["sections"]:
            blocks = blocks[:2]  # at now the total is the amount at the top
        if not blocks:
            return y
        col = (X1 - X0) / 3
        meta, num = self.f_meta.metrics("linespace"), self.f_num.metrics("linespace")
        for i, (label, value, toks) in enumerate(blocks):  # same grid as entrée · sortie · cache
            room = col - 8 * s  # shorter wordings before any "…"
            label = self._first_fit((label, label.replace(" actif", "").replace(" active", "")), self.f_meta, room)                 or self._fit(label, self.f_meta, room)
            toks = self._first_fit((toks, toks.replace(f"{NB}tokens", f"{NB}tok."), toks.replace(f"{NB}tokens", "")),
                                   self.f_meta, room)
            c.create_text(X0 + i * col, y, text=label, anchor="nw", font=self.f_meta, fill=P["faint"])
            self._dtext(X0 + i * col, y + meta, self._fit(value, self.f_num, room), "nw", self.f_num, P["text"])
            self._dtext(X0 + i * col, y + meta + num, toks, "nw", self.f_meta, P["muted"])
        return y + meta + num + (meta if blocks[0][2] else 0) + 12 * s

    def _draw_window(self, client, w, left, X0, X1, y, now, P, lw=None):
        """One limit window: label, value, meter with the steady-pace notch, reset / run-out line; hover explains the notch."""
        c, s = self.cv, self.s
        u = round(w["used"])
        v = 100 - u if left else u
        key = f"lim.{client}.{w['label']}"
        lw = lw or 58 * s
        c.create_text(X0, y - 4 * s, text=self._fit(w["label"], self.f_small, lw - 8 * s), anchor="nw",
                      font=self.f_small, fill=P["muted"])
        c.create_text(X1, y - 5 * s, text=f"{round(self._v(key + '.txt', v))} %", anchor="ne", font=self.f_num,
                      fill=P["text"])
        gone = elapsed(w, now)
        notch = None if gone is None else (1 - gone if left else gone)
        top = y - 6 * s
        y = self._meter(key, X0 + lw, X1 - 46 * s, y + 2 * s, v, level(u, P), notch) + 1 * s
        reset = (f"réinit. {soon(w['resets_at'])}" if w["resets_at"] > now
                 else "non entamée" if not w["resets_at"] else "fenêtre réinitialisée")
        t = c.create_text(X0 + lw, y, text=reset, anchor="nw", font=self.f_meta, fill=P["faint"])
        eta = runs_out(w, now)
        wx = c.bbox(t)[2] + 8 * s
        # shortest wording that fits, never cut: "… à ce rythme" only when there is room for it
        warn = "limite atteinte" if u >= 100 else next(
            (txt for txt in (f"vide vers {soon(eta)} à ce rythme", f"vide vers {soon(eta)}", f"vide {soon(eta)}")
             if self.f_meta.measure(txt) <= X1 - wx), f"vide {soon(eta)}") if eta else ""
        wt = c.create_text(wx, y, text=warn, anchor="nw", font=self.f_meta, fill=P["warn"])
        if gone is not None:
            explain = self._fit(f"trait = rythme régulier · {gone * 100:.0f} % écoulé", self.f_meta, X1 - X0 - lw)
            self._regions.append((X0, top, X1, y + 14 * s,
                                  lambda: (c.itemconfigure(t, text=explain), c.itemconfigure(wt, text="")),
                                  lambda: (c.itemconfigure(t, text=reset), c.itemconfigure(wt, text=warn))))
        return y + 24 * s

    def _toggle_expand(self):
        self.expanded, self._off = not self.expanded, 0
        self._start(intro=False)

    def _on_wheel(self, e):
        g, s = self._chart, self.s
        if g and g["x0"] <= e.x <= g["x1"] and g["y0"] - 20 * s <= e.y <= g["y1"] + 20 * s:  # chart: through time
            n = len(g["values"])
            pan = max(0, min(g["total"] - n, self._pan + max(1, n // 6) * (1 if e.delta > 0 else -1)))
            if pan != self._pan:
                self._pan = pan
                self._start(intro=False)  # bars morph to the new dates
            return
        if not self._list:
            return
        x0, y0, x1, y1, n, shown = self._list
        if x0 - 6 * self.s <= e.x <= x1 + 6 * self.s and y0 - 4 * self.s <= e.y <= y1 + 20 * self.s and n > shown:
            off = max(0, min(n - shown, self._off + (-1 if e.delta > 0 else 1)))
            if off != self._off:
                self._off = off
                self._draw()
