"""Tokscale Tray — Windows systray icon: today's cost + highest plan-limit meter; click opens the native panel."""

import sys

if __name__ == "__main__" and sys.argv[1:2] == ["refresh"]:  # TokscaleTray.exe started as its own refresh child
    import data
    data.cli(sys.argv[1:])
    sys.exit(0)

import ctypes
import threading
import time
import winreg
from datetime import datetime

from PIL import Image, ImageDraw, ImageFont
import pystray

import data

NOTIFY_AT = (80, 95)  # % levels that raise a Windows notification
# AMBER: the default accent; RED: a limit ≥ 80 % (same vermilion as panel.py)
AMBER, RED = "#e8a23a", "#e4553f"


def _fmt_cost(v):
    return f"${v:.0f}" if v >= 100 else f"${v:.1f}" if v >= 10 else f"${v:.2f}"


def _fmt_tokens(v):
    return f"{v / 1e6:.1f}M" if v >= 1e6 else f"{v / 1e3:.0f}K" if v >= 1e3 else str(v)


def _fmt_reset(ms):
    r = ms / 1000
    return "" if r <= time.time() else f"{datetime.fromtimestamp(r):%H:%M}" if r - time.time() < 86400 else f"{datetime.fromtimestamp(r):%d/%m}"


def _fmt_limits(lim, view="used", resets=True):
    """'Claude 5 h 38% ↻03:50 · sem. 29% ↻03/12' ('reste' + remaining % in 'left' view); '*' = stale data.
    Antigravity groups are shortened to 'AG Gemini'; resets=False drops the reset times (tooltip too long)."""
    if not lim["windows"]:
        return ""
    parts = []
    for w in lim["windows"]:
        reset = _fmt_reset(w["resets_at"]) if resets else ""
        pct = 100 - w["used"] if view == "left" else w["used"]
        parts.append(f"{w['label'].replace('semaine', 'sem.')} {pct:.0f}%{' ↻' + reset if reset else ''}")
    name = lim["client"].replace("Antigravity · ", "AG ")
    return f"{name}{'' if lim['live'] else '*'}{' reste' if view == 'left' else ''} " + " · ".join(parts)


def tooltip(t, lims, view):
    """Icon tooltip; Windows cuts it at 127 characters, so it gets shorter until it fits: with reset times, without,
    then one header and 'Claude 40%/55%' per client (5 h / week)."""
    head = ["Aujourd'hui", f"{_fmt_cost(t['cost'])} · {_fmt_tokens(t['tokens'])} tokens"]
    for resets in (True, False):
        title = "\n".join(l for l in head + [_fmt_limits(l, view, resets) for l in lims] if l)
        if len(title) <= 127:
            return title
    pct = lambda w: 100 - w["used"] if view == "left" else w["used"]
    rows = [f"{l['client'].replace('Antigravity · ', 'AG ')}{'' if l['live'] else '*'} "
            + "/".join(f"{pct(w):.0f}%" for w in l["windows"]) for l in lims if l["windows"]]
    head = f"Auj. {_fmt_cost(t['cost'])} · {_fmt_tokens(t['tokens'])} · 5h/sem {'restant' if view == 'left' else 'utilisé'}"
    return "\n".join([head] + rows)[:127]


def _font(size, condensed=False):
    try:
        f = ImageFont.truetype("bahnschrift.ttf", size)
        f.set_variation_by_name("Bold Condensed" if condensed else "Bold")
        return f
    except (OSError, ValueError):
        return ImageFont.load_default()


THEMES = (("auto", "Automatique (Windows)"), ("dark", "Sombre"), ("light", "Clair"))


def icon_options(lims):
    """What the icon can show (setting "icon", see data._icon): today's cost, the most-used limit, Antigravity's
    most-used window when Antigravity is there, then for every client its most-used window and each window."""
    opts = [("cost", "Coût du jour"), ("max", "Limite la plus utilisée")]
    if any(l["client"].startswith("Antigravity") for l in lims):
        opts.append(("agy", "Antigravity (la plus utilisée)"))
    for l in lims:  # per client: its most-used window, then each window
        if l["windows"]:
            opts.append((f"top:{l['client']}", f"{l['client']} · la plus haute"))
            opts += [(f"win:{l['client']}|{w['label']}", f"{l['client']} · {w['label']}") for w in l["windows"]]
    return opts


def icon_content(mode, cost, lims, view):
    """(text, meter %, used % that colours the meter) for the icon mode chosen in the menu.
    Limit modes show the % in the panel's used / remaining view; a missing window shows "–"."""
    wins = [w for lim in lims for w in lim["windows"]]
    if mode == "cost":
        top = max((w["used"] for w in wins), default=None)
        text = "" if cost < 1 else f"{cost / 1000:.0f}k" if cost >= 1000 else f"{cost:.0f}"
        return text, top, top
    if mode in ("max", "agy") or mode.startswith("top:"):  # the most-used window: of all, Antigravity's, one client's
        pool = wins if mode == "max" else [w for lim in lims for w in lim["windows"] if
                                           (lim["client"].startswith("Antigravity") if mode == "agy" else lim["client"] == mode[4:])]
        w = max(pool, key=lambda w: w["used"], default=None)
    else:  # "win:Client|label"
        client, _, label = mode[4:].partition("|")
        w = next((w for lim in lims if lim["client"] == client for w in lim["windows"] if w["label"] == label), None)
    if w is None:
        return "–", None, None
    v = 100 - w["used"] if view == "left" else w["used"]
    return f"{v:.0f}", v, w["used"]


def taskbar_light():
    """Windows' taskbar in its light theme: the icon then draws in dark ink."""
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Themes\Personalize") as k:
            return bool(winreg.QueryValueEx(k, "SystemUsesLightTheme")[0])
    except OSError:
        return False


def icon_size():
    """The size Windows loads the icon at (pystray asks for the default icon size: 32 px at 100 %, more at higher
    scales once the panel made the process DPI-aware); the taskbar shows it at half that."""
    return max(32, ctypes.windll.user32.GetSystemMetrics(11))  # SM_CXICON


def make_icon(text="", meter=None, used=None, accent=AMBER, size=None, light=None):
    """Drawn for the taskbar's 16 px: no tile, `text` in bold as large as the icon allows (condensed for three
    characters), white or dark ink after the taskbar theme; under it a full-width meter filled to `meter` %, in the
    accent colour when `used` ≥ 50 %, red ≥ 80 %. No text: the Tokscale mark (ruler + pointer). Drawn 4x larger,
    then scaled down: smooth edges."""
    S = size or icon_size()
    light = taskbar_light() if light is None else light
    ink = (27, 26, 23) if light else (255, 255, 255)
    K = 4
    W = S * K
    img = Image.new("RGBA", (W, W), ink + (0,))  # transparent, in the ink colour: no dark fringe once scaled down
    d = ImageDraw.Draw(img)
    bar = round(W * 0.15) if meter is not None else 0
    top = W - bar - (round(W * 0.07) if bar else 0)  # room for the text or the mark
    if text:
        fs, cond = top + 2, len(text) >= 3
        while fs > 6:
            f = _font(fs, cond)
            x0, y0, x1, y1 = d.textbbox((0, 0), text, font=f)
            if x1 - x0 <= W and y1 - y0 <= top:
                break
            fs -= 2
        d.text(((W - (x1 - x0)) / 2 - x0, (top - (y1 - y0)) / 2 - y0), text, font=f, fill=ink + (255,))
    else:  # the mark, as in panel.draw_logo, filling the room above the meter
        u = min(W, top) / 16
        x, y = (W - 16 * u) / 2, (top - 16 * u) / 2
        lw = max(K, round(1.6 * u))
        d.line([(x, y + 14 * u), (x + 16 * u, y + 14 * u)], fill=ink + (255,), width=lw)
        for i, h in enumerate((4, 2, 4, 2, 4)):
            tx = x + (1 + i * 3.5) * u
            d.line([(tx, y + 14 * u), (tx, y + (14 - h) * u)], fill=ink + (255,), width=lw)
        d.polygon([(x + 8.5 * u, y + 7 * u), (x + 5.5 * u, y + 2 * u), (x + 11.5 * u, y + 2 * u)], fill=accent)
    if meter is not None:
        y0, r = W - bar, bar / 2
        d.rounded_rectangle([0, y0, W - 1, W - 1], radius=r, fill=ink + (80,))  # track
        if meter > 0:
            used = meter if used is None else used
            d.rounded_rectangle([0, y0, max(bar, (W - 1) * min(meter, 100) / 100), W - 1], radius=r,
                                fill=RED if used >= 80 else accent if used >= 50 else ink + (255,))
    return img.resize((S, S), Image.LANCZOS)


class TokscaleTray:
    def __init__(self):
        self.icon = self.panel = None
        self._last = (0.0, [])  # (today's cost, limits) behind the icon, to redraw it when its mode changes
        self._notified = {}  # (client, window, reset minute) -> highest NOTIFY_AT level already announced
        self._stop = threading.Event()
        self._kick = threading.Event()  # wakes the refresh loop now (menu, panel button, a setting changed)
        self._force = False  # the next refresh asks the vendors again past the limits cache (data._limit)

    def _refresh(self, force=False):
        s = data.settings()
        res = data.refresh_isolated(1, force)  # rows are read in a child process: none of their memory stays here
        today, every = res["summary"], res["limits"]
        t = today["totals"]
        lims = data.shown_limits(every, s["hidden_limits"])  # limits the user hid stay out of the icon, tip, alerts
        self._last = (t["cost"], every)
        self._render_icon(s)
        self.icon.title = tooltip(t, lims, s["limit_view"])
        if self.panel:
            self.panel.feed(1, today, every, streak=res["streak"])  # keeps the panel's "today" ready; it filters, and lists all in its settings
        self._notify_limits(lims, s["notify"])
        self.icon.update_menu()  # "L'icône affiche" lists the windows just read
        if not (self.panel and self.panel.visible):
            data.trim_memory()  # idle between refreshes: give the memory back

    def _render_icon(self, s=None):
        s = s or data.settings()
        cost, every = self._last
        self.icon.icon = make_icon(*icon_content(s["icon"], cost, data.shown_limits(every, s["hidden_limits"]),
                                                 s["limit_view"]),
                                   accent=data.ACCENTS[s["accent"]][1])  # the tile is always dark

    def _setter(self, key, value):
        """Menu action: save one setting, then redraw the icon and the panel with it."""
        def choose(icon, item):
            data.save_settings(**{key: value})
            if key == "refresh":
                self.refresh_now()  # the loop's wait starts over at the new interval
            self._render_icon()
            self.panel.restyle()
        return choose

    def refresh_now(self, force=False):
        """Refresh at once in the loop thread (its timer starts over); `force`: the limits too, past their cache."""
        self._force |= force
        self._kick.set()

    def _notify_limits(self, lims, enabled):
        """Windows notification once per window and level when a live limit crosses NOTIFY_AT."""
        for lim in lims:
            for w in lim["windows"] if lim["live"] else ():
                level = max((n for n in NOTIFY_AT if w["used"] >= n), default=0)
                key = (lim["client"], w["label"], round(w["resets_at"] / 60000))  # reset time jitters by < 1 s
                if level > self._notified.get(key, 0):
                    self._notified[key] = level
                    if enabled:
                        reset = _fmt_reset(w["resets_at"])
                        self.icon.notify(f"{w['used']:.0f} % de la limite {w['label']} utilisés"
                                         + (f" · réinitialisation {reset}" if reset else ""), f"{lim['client']} : limite proche")

    def _loop(self):
        while not self._stop.is_set():
            self._kick.clear()  # a kick during the refresh below runs another one right after
            force, self._force = self._force, False
            try:
                self._refresh(force)
            except Exception:
                pass  # keep the tray alive if a source file is mid-write
            self._kick.wait(data.settings()["refresh"] * 60)

    def _toggle_notify(self, icon, item):
        data.save_settings(notify=not data.settings()["notify"])

    def _toggle_startup(self, icon, item):
        data.set_startup(not data.startup_enabled())
        if self.panel:
            self.panel.restyle()

    def _quit(self, icon, item):
        self._stop.set()
        self._kick.set()
        self.panel.close()
        icon.stop()

    def run(self):
        import panel  # Tk: only when the tray really runs (tests import this module headless)
        self.panel = panel.Panel(on_settings=self.refresh_now, on_refresh=lambda: self.refresh_now(force=True))
        def choices(key, options):  # radio sub-menu bound to one setting
            return pystray.Menu(*(pystray.MenuItem(label, self._setter(key, value), radio=True,
                                                   checked=lambda item, v=value: data.settings()[key] == v)
                                  for value, label in options))
        self.icon = pystray.Icon("tokscale_tray", make_icon(), "Tokscale", pystray.Menu(
            pystray.MenuItem("Résumé", lambda *_: self.panel.toggle(), default=True),
            pystray.MenuItem("Actualiser", lambda *_: self.refresh_now(force=True)),
            pystray.Menu.SEPARATOR,
            # rebuilt from the limits read (update_menu after each refresh)
            pystray.MenuItem("L'icône affiche", pystray.Menu(lambda: choices("icon", icon_options(
                data.shown_limits(self._last[1], data.settings()["hidden_limits"]))).items)),
            pystray.MenuItem("Thème", choices("theme", THEMES)),
            pystray.MenuItem("Actualisation auto", choices("refresh", [(m, f"Toutes les {m} min") for m in (1, 2, 5, 15)])),
            pystray.MenuItem("Couleur d'accent", choices("accent", [(k, v[0]) for k, v in data.ACCENTS.items()])),
            pystray.MenuItem(f"Alertes de limites ({' / '.join(map(str, NOTIFY_AT))} %)", self._toggle_notify,
                             checked=lambda item: data.settings()["notify"]),
            pystray.MenuItem("Lancer au démarrage", self._toggle_startup,
                             checked=lambda item: data.startup_enabled()),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Quitter", self._quit),
        ))
        threading.Thread(target=self._loop, daemon=True).start()
        self.icon.run()


if __name__ == "__main__":
    TokscaleTray().run()
