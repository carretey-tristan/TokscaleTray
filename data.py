"""Local usage readers (OpenCode, Claude Code / Agent SDK, Codex) + LiteLLM pricing.

Every reader returns one row per model response:
  {ts, client, model, session, title, project, input, output, reasoning, cache_read, cache_write, cost}
"""

import ctypes
import gc
import io
import json
import os
import subprocess
import sys
import time
# sqlite3, urllib and concurrent.futures are imported where used: the tray process never needs most of them, and
# the refresh child (refresh_isolated) starts faster without them
from datetime import datetime, timedelta
from glob import glob
from pathlib import Path

HOME = Path.home()
OPENCODE_DB = HOME / ".local" / "share" / "opencode" / "opencode.db"
CLAUDE_PROJECTS = HOME / ".claude" / "projects"
CODEX_HOME = HOME / ".codex"
GEMINI_HOME = HOME / ".gemini"
ANTIGRAVITY_APPS = ("antigravity", "antigravity-cli", "antigravity-ide")  # agent, CLI, IDE: same database format
# Claude transcripts are written by several apps; "entrypoint" tells which one
CLAUDE_ENTRYPOINTS = {"cli": "Claude Code", "claude-desktop": "Claude Desktop", "opencode": "OpenCode"}

# Frozen into TokscaleTray.exe (build_exe.py), the code and the Rust reader unpack to a temporary folder (_MEIPASS),
# while settings and caches stay next to the .exe; from source, both are this folder.
FROZEN = getattr(sys, "frozen", False)
APP_DIR = Path(sys.executable).parent if FROZEN else Path(__file__).parent
READER = (Path(getattr(sys, "_MEIPASS", APP_DIR)) / "tokscale-reader.exe" if FROZEN
          else APP_DIR / "reader" / "target" / "release" / "tokscale-reader.exe")  # cargo build --release
READER_CACHE = APP_DIR / "reader_cache.json"

PRICES_URL ="https://raw.githubusercontent.com/BerriAI/litellm/main/model_prices_and_context_window.json"
PRICES_FILE = APP_DIR / "prices_cache.json"
# the few LiteLLM entries in use, so a run does not parse the whole table (~9 MB in memory) to price them
PRICE_MODELS_FILE = APP_DIR / "prices_models.json"
HISTORY_FILE = APP_DIR / "history_cache.json"
_prices = None


def period_start_ms(days=1):
    """Local midnight starting a period of `days` calendar days ending today (1 = today, 0 = all history)."""
    if not days:
        return 0
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=days - 1)
    return int(midnight.timestamp() * 1000)


# --- User preferences shared by the tray icon, its tooltip and the panel ---
SETTINGS_FILE = APP_DIR / "settings.json"
SETTINGS = {"days": (1, 7, 30, 90, 0), "limit_view": ("used", "left"),
            "breakdown": ("client", "model", "project", "session"), "notify": (True, False),
            "theme": ("auto", "dark", "light"), "accent": ("amber", "green", "cyan", "blue", "violet", "rose"),
            # panel layout: text size, width (logical px), motion, split rows shown before "+ N autres"
            "scale": (1.0, 0.9, 1.15, 1.3), "width": (340, 300, 400), "motion": (True, False), "rows": (6, 4, 10),
            # a meter per window; one bar per client with a line per window; a ring per window; a line per client
            "limit_style": ("split", "combined", "rings", "compact"),
            "refresh": (2, 1, 5, 15),  # minutes between the tray's refreshes (icon, tooltip, alerts)
            "background": ("auto", "graphite", "nuit", "ocean", "foret", "ardoise", "prune", "braise", "aube",
                           "papier", "brume", "sable")}
# accent colours (tray menu): name, on dark, on light; the panel and the tray icon draw with them
ACCENTS = {"amber": ("Ambre", "#e8a23a", "#9a5c00"), "green": ("Vert", "#7bc96f", "#2f7a28"),
           "cyan": ("Turquoise", "#3fcca6", "#00785f"), "blue": ("Bleu", "#6fa8ff", "#2a5fc7"),
           "violet": ("Violet", "#a98bf0", "#6a45c2"), "rose": ("Rose", "#ef7fa6", "#b0305f")}
# panel backgrounds: name, gradient top, gradient bottom, base theme (its text colours); "auto" follows the theme
BACKGROUNDS = {"auto": ("Auto", None, None, None),
               "graphite": ("Graphite", "#1f1e1b", "#121211", "dark"), "nuit": ("Nuit", "#1b2438", "#0c121e", "dark"),
               "ocean": ("Océan", "#0f2a38", "#071820", "dark"), "foret": ("Forêt", "#17281f", "#0b1611", "dark"),
               "ardoise": ("Ardoise", "#262b33", "#14171c", "dark"), "prune": ("Prune", "#2a1b31", "#130c17", "dark"),
               "braise": ("Braise", "#2e1c16", "#140d0a", "dark"), "aube": ("Aube", "#2a2142", "#141a2b", "dark"),
               "papier": ("Papier", "#fefdfb", "#f1efe9", "light"), "brume": ("Brume", "#f6f9fc", "#e4ebf3", "light"),
               "sable": ("Sable", "#fcf7ee", "#efe5d3", "light")}
# panel blocks, in their default order; the user may hide and reorder them
SECTIONS = ("hero", "chart", "io", "cache", "limits", "split")
def _sections(v):
    return list(v) if isinstance(v, list) and len(set(v)) == len(v) and all(x in SECTIONS for x in v) else None


# free-form settings: (default, validator returning the clean value or None)
def _renamed(key):
    """The ChatGPT plan's limits were listed as "Codex" in older settings files."""
    return "ChatGPT" + key[5:] if key.startswith("Codex|") or key == "Codex" else key


def _hidden(v):
    """Hidden limit windows, as "Client|label" strings (bounded: the file is user-editable)."""
    if not isinstance(v, list):
        return None
    return list(dict.fromkeys(_renamed(x) for x in v if isinstance(x, str) and 0 < len(x) <= 80))[:60]


_ICON_LEGACY = {"claude_5h": "win:Claude|5 h", "claude_week": "win:Claude|semaine", "codex_5h": "win:ChatGPT|5 h",
                "codex_week": "win:ChatGPT|semaine", "antigravity": "agy"}  # older settings files


def _icon(v):
    """What the tray icon shows: "cost" (today), "max" (most-used limit), "agy" (Antigravity's most-used window),
    a client's most-used window "top:Client", or one window "win:Client|label" — any limit the panel lists."""
    v = _ICON_LEGACY.get(v, v) if isinstance(v, str) else None
    if isinstance(v, str) and v[:4] in ("win:", "top:"):
        v = v[:4] + _renamed(v[4:])
    ok = v in ("cost", "max", "agy") or (isinstance(v, str) and len(v) <= 90
                                         and (v.startswith("win:") and "|" in v or v.startswith("top:") and len(v) > 4))
    return v if ok else None


SETTINGS_FREE = {"sections": (list(SECTIONS), _sections), "hidden_limits": ([], _hidden), "icon": ("cost", _icon)}


def shown_limits(lims, hidden):
    """Limits without the windows the user hid ("Claude|semaine"); a client whose windows are all hidden goes."""
    hidden = set(hidden)
    out = []
    for L in lims:
        wins = [w for w in L["windows"] if f"{L['client']}|{w['label']}" not in hidden]
        if wins or not L["windows"]:
            out.append({**L, "windows": wins})
    return out


def settings():
    """Saved preferences; unknown keys or invalid values fall back to the default (first allowed value)."""
    try:
        s = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        s = {}
    if not isinstance(s, dict):
        s = {}
    out = {k: s.get(k) if s.get(k) in allowed else allowed[0] for k, allowed in SETTINGS.items()}
    for k, (default, check) in SETTINGS_FREE.items():
        v = check(s.get(k))
        out[k] = json.loads(json.dumps(default)) if v is None else v  # a fresh copy of the default
    return out


def save_settings(**changes):
    s = settings()
    for k, v in changes.items():
        if k in SETTINGS and v in SETTINGS[k]:
            s[k] = v
        elif k in SETTINGS_FREE and SETTINGS_FREE[k][1](v) is not None:
            s[k] = SETTINGS_FREE[k][1](v)
    SETTINGS_FILE.write_text(json.dumps(s, indent=1), encoding="utf-8")
    return s


# --- Launch at Windows login (HKCU\...\Run; also detects and cleans up legacy Startup folder shortcut) ---
STARTUP_RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
STARTUP_APPROVED_KEY = r"Software\Microsoft\Windows\CurrentVersion\Explorer\StartupApproved\Run"
STARTUP_NAME = "TokscaleTray"


def _startup_lnk():
    appdata = os.environ.get("APPDATA")
    return Path(appdata) / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / "TokscaleTray.lnk" if appdata else None


def startup_command():
    """Command registered under HKCU\\...\\Run: TokscaleTray.exe when frozen or built next to the scripts, else pythonw."""
    if FROZEN:
        return f'"{sys.executable}"'
    exe = APP_DIR / "TokscaleTray.exe"
    if exe.exists():
        return f'"{exe}"'
    py = Path(sys.executable)
    pyw = py.with_name("pythonw.exe")
    return f'"{pyw if pyw.exists() else py}" "{APP_DIR / "tokscale_tray.py"}"'


def startup_enabled():
    """Whether Tokscale Tray is configured to launch at Windows login (Run registry key or legacy Startup shortcut)."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_RUN_KEY) as k:
            val, _ = winreg.QueryValueEx(k, STARTUP_NAME)
            if val:
                return True
    except OSError:
        pass
    lnk = _startup_lnk()
    return bool(lnk and lnk.exists())


def set_startup(enabled):
    """Enable or disable launching at Windows login; cleans up any legacy Startup folder shortcut."""
    import winreg
    lnk = _startup_lnk()
    if lnk and lnk.exists():
        try:
            lnk.unlink()
        except OSError:
            pass
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if enabled:
                winreg.SetValueEx(k, STARTUP_NAME, 0, winreg.REG_SZ, startup_command())
            else:
                try:
                    winreg.DeleteValue(k, STARTUP_NAME)
                except FileNotFoundError:
                    pass
    except OSError:
        return False
    if enabled:  # clear any prior Task Manager disable flag so Windows honours the Run entry
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, STARTUP_APPROVED_KEY, 0, winreg.KEY_SET_VALUE) as k:
                winreg.DeleteValue(k, STARTUP_NAME)
        except OSError:
            pass
    return startup_enabled()


def _iso_ms(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000


# ---------------------------------------------------------------------------
# Pricing
# ---------------------------------------------------------------------------

def load_prices():
    """LiteLLM price table (same source as tokscale), cached on disk for 24 h."""
    global _prices
    if not PRICES_FILE.exists() or time.time() - PRICES_FILE.stat().st_mtime > 86400:
        try:
            import urllib.request
            with urllib.request.urlopen(PRICES_URL, timeout=20) as r:
                PRICES_FILE.write_bytes(r.read())
            _prices = None
            _price_cache.clear()
            _tier_cache.clear()
        except OSError:
            pass  # offline: keep the old cache if any
    if _prices is None and PRICES_FILE.exists():
        try:
            _prices = json.loads(PRICES_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            _prices = {}
    return _prices or {}


_price_cache = {}
# ids that no price table lists, mapped to the model that actually serves them (same mapping as tokscale)
MODEL_ALIASES = {"codex-auto-review": "gpt-5.1-codex-mini"}  # Codex's automatic review runs on the mini model


def _saved_prices():
    """Entries resolved by earlier runs for the table on disk now ({} when it changed or is due for its daily
    refresh: load_prices then downloads it again)."""
    try:
        mtime = PRICES_FILE.stat().st_mtime
    except OSError:
        return {}
    saved = load_json(PRICE_MODELS_FILE) or {}
    fresh = saved.get("mtime") == mtime and time.time() - mtime <= 86400
    return saved.get("models", {}) if fresh else {}


def _lookup(model):
    """LiteLLM entry for a model id: alias, exact, then '-preview' / provider-prefixed keys, then without variant suffixes.
    Entries resolved once are kept in PRICE_MODELS_FILE; the table itself is parsed only for a model not seen yet."""
    if not _price_cache:
        _price_cache.update(_saved_prices())
    if model not in _price_cache:
        p = load_prices()
        by_last = {}
        for k in p:
            by_last.setdefault(k.rsplit("/", 1)[-1], p[k])
        real = MODEL_ALIASES.get(model, model)
        name, m = real.split("/")[-1], p.get(real)
        while True:
            m = m or p.get(name) or p.get(name + "-preview") or by_last.get(name) or by_last.get(name + "-preview")
            if m or name.count("-") <= 1:
                break
            name = name.rsplit("-", 1)[0]  # gemini-3.1-pro-low -> gemini-3.1-pro
        _price_cache[model] = m
        if PRICES_FILE.exists():
            save_json(PRICE_MODELS_FILE, {"mtime": PRICES_FILE.stat().st_mtime, "models": _price_cache})
    return _price_cache[model]


_tier_cache = {}


def _tiers(model, m):
    """Long-context tiers of a model, highest first: [(prompt threshold, key suffix)], from LiteLLM keys like
    input_cost_per_token_above_272k_tokens (computed once per model: price() runs twice per response)."""
    if model not in _tier_cache:
        head = "input_cost_per_token_above_"
        _tier_cache[model] = sorted(((int(k[len(head):-len("k_tokens")]) * 1000, k[len("input_cost_per_token"):])
                                     for k in m if k.startswith(head) and k.endswith("k_tokens")
                                     and k[len(head):-len("k_tokens")].isdigit()), reverse=True)
    return _tier_cache[model]


def price(model, inp, out, cache_read, cache_w5m, cache_w1h):
    m = _lookup(model)
    if not m:
        return 0.0  # unknown/local model (e.g. ollama): no cost
    # long-context tier: the highest threshold the whole prompt exceeds
    prompt = inp + cache_read + cache_w5m + cache_w1h
    sfx = next((s for limit, s in _tiers(model, m) if prompt > limit), "")
    g = lambda k, d=0.0: (m.get(k + sfx) if sfx else None) or m.get(k) or d
    w5 = g("cache_creation_input_token_cost")
    return (inp * g("input_cost_per_token") + out * g("output_cost_per_token")
            + cache_read * g("cache_read_input_token_cost", g("input_cost_per_token"))
            + cache_w5m * w5 + cache_w1h * g("cache_creation_input_token_cost_above_1hr", w5))


def _row(ts, client, model, session, title, project, inp, out, reasoning, cr, cw, cost, billed_out=None):
    """One model response. `saved`: what prompt caching saved — the same prompt billed entirely as fresh input
    (cache writes included, so their premium counts against it) minus the real cost; 0 for unpriced models.
    `billed_out`: output tokens as billed when it differs from `out` (Antigravity bills thinking as output)."""
    inp, out, cr, cw, cost = inp or 0, out or 0, cr or 0, cw or 0, cost or 0.0
    full = price(model, inp + cr + cw, out if billed_out is None else billed_out, 0, 0, 0)
    return {"ts": int(ts), "client": client, "model": model, "session": session or "?",
            "title": title or "", "project": project or "", "input": inp, "output": out,
            "reasoning": reasoning or 0, "cache_read": cr, "cache_write": cw, "cost": cost,
            "saved": full - cost if full else 0.0}


# ---------------------------------------------------------------------------
# Readers
# ---------------------------------------------------------------------------

def read_opencode(since_ms=0):
    if not OPENCODE_DB.exists():
        return []
    import sqlite3
    try:
        conn = sqlite3.connect(f"file:{OPENCODE_DB}?mode=ro", uri=True, timeout=5)
        rows = conn.execute(
            "SELECT m.time_created, m.session_id, m.data, s.title, s.directory "
            "FROM session_message m LEFT JOIN session_v2 s ON s.id = m.session_id "
            "WHERE m.type = 'assistant' AND m.time_created >= ?", (since_ms,)).fetchall()
        conn.close()
    except sqlite3.Error:
        return []
    out = []
    for ts, sid, data, title, directory in rows:
        try:
            d = json.loads(data)
        except ValueError:
            continue
        m = d.get("model") or {}
        # claude-agent calls are also logged in ~/.claude/projects: skip to avoid double counting
        if m.get("providerID") == "claude-agent" or "tokens" not in d:
            continue
        t = d["tokens"]
        c = t.get("cache") or {}
        model = m.get("id", "unknown")
        inp, o, cr, cw = t.get("input", 0), t.get("output", 0), c.get("read", 0), c.get("write", 0)
        cost = d.get("cost") or price(model, inp, o, cr, cw, 0)
        out.append(_row(ts, "OpenCode", model, sid, title, directory, inp, o, t.get("reasoning", 0), cr, cw, cost))
    return out


def read_claude(since_ms=0):
    if not CLAUDE_PROJECTS.exists():
        return []
    seen = {}  # message id -> row; transcripts repeat a message per content block and across forks
    for fp in sorted(glob(str(CLAUDE_PROJECTS / "**" / "*.jsonl"), recursive=True)):  # same order as reader/
        try:
            if os.path.getmtime(fp) * 1000 < since_ms:
                continue
            f = open(fp, encoding="utf-8")
        except OSError:
            continue
        with f:
            for line in f:
                if '"usage"' not in line:
                    continue
                try:
                    o = json.loads(line)
                    ts = _iso_ms(o["timestamp"])
                except (ValueError, KeyError):
                    continue
                msg = o.get("message")
                if ts < since_ms or not isinstance(msg, dict) or not isinstance(msg.get("usage"), dict):
                    continue
                model = msg.get("model", "unknown")
                key = msg.get("id") or o.get("uuid")
                if model.startswith("<") or key in seen:  # <synthetic> messages have no real usage
                    continue
                u = msg["usage"]
                inp, out, cr = u.get("input_tokens", 0), u.get("output_tokens", 0), u.get("cache_read_input_tokens", 0)
                w1h = (u.get("cache_creation") or {}).get("ephemeral_1h_input_tokens", 0)
                w5m = u.get("cache_creation_input_tokens", 0) - w1h
                think = (u.get("output_tokens_details") or {}).get("thinking_tokens", 0)
                client = CLAUDE_ENTRYPOINTS.get(o.get("entrypoint"), "Claude Code")
                seen[key] = _row(ts, client, model, o.get("sessionId"), "", o.get("cwd"),
                                 inp, out, think, cr, w5m + w1h, price(model, inp, out, cr, w5m, w1h))
    return list(seen.values())


def _lines(fp):
    """Text lines of a .jsonl or zstd-compressed .jsonl.zst; stops quietly on a truncated file."""
    try:
        if fp.endswith(".zst"):  # Codex compresses older rollouts
            import zstandard  # lazy: only this Python fallback needs it (the Rust reader decodes archives itself)
            try:
                with open(fp, "rb") as raw, io.TextIOWrapper(
                        zstandard.ZstdDecompressor().stream_reader(raw), encoding="utf-8") as f:
                    yield from f
            except zstandard.ZstdError:
                return
        else:
            with open(fp, encoding="utf-8") as f:
                yield from f
    except (OSError, UnicodeDecodeError):
        return


def read_codex(since_ms=0):
    files = [f for d in ("sessions", "archived_sessions") for pat in ("*.jsonl", "*.jsonl.zst")  # same order as reader/
             for f in sorted(glob(str(CODEX_HOME / d / "**" / pat), recursive=True))]
    seen = {}  # response_id -> row; the same rollout can exist in several copies
    for fp in files:
        try:
            if os.path.getmtime(fp) * 1000 < since_ms:
                continue
        except OSError:
            continue
        model, session, cwd = "unknown", Path(fp).name.split(".")[0], ""
        for line in _lines(fp):
            if '"session_meta"' not in line and '"turn_context"' not in line and '"token_usage_record"' not in line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            p = o.get("payload") or {}
            if o.get("type") == "session_meta":
                session, cwd = p.get("session_id") or p.get("id") or session, p.get("cwd", cwd)
            elif o.get("type") == "turn_context":
                model, cwd = p.get("model") or model, p.get("cwd", cwd)
            elif o.get("type") == "token_usage_record":
                u, key = p.get("usage") or {}, p.get("response_id")
                try:
                    ts = _iso_ms(o["timestamp"])
                except (ValueError, KeyError):
                    continue
                if ts < since_ms or key in seen:
                    continue
                cached = u.get("cached_input_tokens", 0)
                inp = u.get("input_tokens", 0) - cached  # OpenAI input includes cached tokens
                out, cw = u.get("output_tokens", 0), u.get("cache_write_input_tokens", 0)
                seen[key or len(seen)] = _row(ts, "Codex", model, session, "", cwd, inp, out,
                                              u.get("reasoning_output_tokens", 0), cached, cw,
                                              price(model, inp, out, cached, cw, 0))
    return list(seen.values())


# --- Plan limits (5 h / weekly windows) ---
# Live from each vendor's usage endpoint with the CLI's own OAuth token, sent only to that vendor.
# Claude's accessToken expires every 8 h; when it does, _claude_refresh exchanges the refreshToken at Anthropic's
# OAuth endpoint and atomically writes the rotated tokens back to ~/.claude/.credentials.json so the CLI stays signed in.
# Codex falls back to its last local snapshot when its token has expired.
CODEX_USAGE_URL = "https://chatgpt.com/backend-api/wham/usage"
CLAUDE_USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
CLAUDE_TOKEN_URL = "https://platform.claude.com/v1/oauth/token"
CLAUDE_CLIENT_ID = "9d1c250a-e61b-44d9-88ed-5944d1962f5e"
CLAUDE_CREDENTIALS = HOME / ".claude" / ".credentials.json"


def _window(minutes, used, reset_ms, now_ms):
    """One limit window; past its reset time it counts as 0 % used."""
    label = "semaine" if minutes == 10080 else f"{minutes // 60} h" if minutes < 1440 else f"{minutes // 1440} j"
    used = 0.0 if reset_ms and reset_ms <= now_ms else min(max(float(used or 0), 0.0), 100.0)
    return {"label": label, "minutes": minutes, "used": used, "resets_at": reset_ms}


def _get_json(url, token, headers):
    import urllib.request
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {token}", "User-Agent": "tokscale-tray", **headers})
    with urllib.request.urlopen(req, timeout=8) as r:
        return json.loads(r.read())


def _codex_live(now_ms):
    t = json.loads((CODEX_HOME / "auth.json").read_text(encoding="utf-8"))["tokens"]
    d = _get_json(CODEX_USAGE_URL, t["access_token"], {"ChatGPT-Account-Id": t["account_id"]})
    rl = d.get("rate_limit") or {}
    wins = [_window((w.get("limit_window_seconds") or 0) // 60, w.get("used_percent"), (w.get("reset_at") or 0) * 1000, now_ms)
            for w in (rl.get("primary_window"), rl.get("secondary_window")) if w]
    return {"plan": d.get("plan_type"), "ts": now_ms, "windows": wins}


def _claude_refresh(creds, now_ms):
    """Exchange an expired Claude OAuth refreshToken and atomically save the rotated tokens back to CLAUDE_CREDENTIALS."""
    import urllib.request
    c = creds["claudeAiOauth"]
    rt = c.get("refreshToken")
    if not rt or (c.get("refreshTokenExpiresAt") and c["refreshTokenExpiresAt"] <= now_ms):
        raise PermissionError("token expired")
    body = json.dumps({"grant_type": "refresh_token", "refresh_token": rt, "client_id": CLAUDE_CLIENT_ID}).encode("utf-8")
    req = urllib.request.Request(CLAUDE_TOKEN_URL, data=body,
                                 headers={"Content-Type": "application/json", "User-Agent": "tokscale-tray"})
    with urllib.request.urlopen(req, timeout=8) as r:
        tok = json.loads(r.read())
    if not tok.get("access_token"):
        raise PermissionError("token refresh failed")
    c["accessToken"] = tok["access_token"]
    if tok.get("refresh_token"):
        c["refreshToken"] = tok["refresh_token"]
    c["expiresAt"] = int(now_ms + float(tok.get("expires_in") or 28800) * 1000)
    save_json(CLAUDE_CREDENTIALS, creds)
    return c


def _claude_live(now_ms):
    creds = json.loads(CLAUDE_CREDENTIALS.read_text(encoding="utf-8"))
    c = creds["claudeAiOauth"]
    refreshed = False
    if c.get("expiresAt", 0) <= now_ms + 60_000:
        c = _claude_refresh(creds, now_ms)
        refreshed = True
    try:
        d = _get_json(CLAUDE_USAGE_URL, c["accessToken"], {"anthropic-beta": "oauth-2025-04-20"})
    except OSError as e:
        if getattr(e, "code", None) == 401 and not refreshed and c.get("refreshToken"):
            c = _claude_refresh(creds, now_ms)
            d = _get_json(CLAUDE_USAGE_URL, c["accessToken"], {"anthropic-beta": "oauth-2025-04-20"})
        else:
            raise
    wins = [_window(m, w.get("utilization"), _iso_ms(w["resets_at"]) if w.get("resets_at") else 0, now_ms)
            for k, m in (("five_hour", 300), ("seven_day", 10080)) if (w := d.get(k))]
    return {"plan": c.get("subscriptionType"), "ts": now_ms, "windows": wins}


# The tray loop and the panel's refreshes share one on-disk cache so the vendors see at most one call per client per
# LIMITS_TTL_MS (the usage endpoints answer 429 when polled every minute); a 429's Retry-After extends the wait.
LIMITS_CACHE = APP_DIR / "limits_cache.json"
LIMITS_TTL_MS = 5 * 60_000
LIMITS_MAX_WAIT_MS = 20 * 60_000
FORCE_GAP_MS = 30_000  # "actualiser" asks again past the TTL, but not more than this often


def _expire(entry, now_ms):
    """Windows whose reset passed while the entry sat in the cache count as 0 % used."""
    return {**entry, "windows": [{**w, "used": 0.0} if w["resets_at"] and w["resets_at"] <= now_ms else w
                                 for w in entry["windows"]]}


class AppClosed(OSError):
    """The desktop app whose local service holds the limits (Antigravity) is not running."""


# Antigravity: quotas come from its local language server ("hub"), reachable only while Antigravity runs; port and
# CSRF token are in ~/.gemini/antigravity/daemon/hub_<port>.json. The token goes to 127.0.0.1 only, and only the quota
# figures and the plan name are kept (the status answer also carries the account's name and e-mail).
AGY_HUBS = GEMINI_HOME / "antigravity" / "daemon"
AGY_T3_PROVIDERS = HOME / ".t3" / "userdata" / "providers" / "antigravity"
AGY_RPC = "/exa.language_server_pb.LanguageServerService/"
AGY_WINDOWS = {"5h": 300, "weekly": 10080}  # bucket "window" -> minutes


def _agy_group(name):
    """'Gemini Models' -> 'Gemini', 'Claude and GPT models' -> 'Claude/GPT'."""
    for tail in (" Models", " models"):
        name = name.removesuffix(tail)
    return name.replace(" and ", "/")


def _agy_buckets(summary, now_ms):
    """Quotas from either the local language server (RetrieveUserQuotaSummary, camelCase) or `agy usage --json`
    (snake_case): per model group, a 5-hour and a weekly bucket. A bucket without reset time has not been started."""
    groups = (summary.get("response") or {}).get("groups") if isinstance(summary.get("response"), dict) else None
    if groups is None:
        groups = ((summary.get("command") or {}).get("data") or {}).get("groups")
    wins = []
    for g in groups or []:
        gname = _agy_group(str(g.get("displayName") or g.get("name") or "?"))
        for b in g.get("buckets") or []:
            minutes = AGY_WINDOWS.get(b.get("window"), 0)
            rt = b.get("resetTime") or b.get("reset_time")
            reset = _iso_ms(rt) if rt else 0
            rem = b["remainingFraction"] if "remainingFraction" in b else b.get("remaining_fraction", 0)
            used = (1 - float(rem)) * 100  # omitted when 0: an exhausted bucket
            wins.append({**_window(minutes, used, reset, now_ms), "group": gname})
    return sorted(wins, key=lambda w: w["minutes"])  # 5 h before the week, as for Claude and Codex


def _agy_cli_exe():
    import shutil
    found = shutil.which("agy")
    if found:
        return found
    local = os.environ.get("LOCALAPPDATA")
    if local:
        p = Path(local) / "agy" / "bin" / "agy.exe"
        if p.exists():
            return str(p)
    return None


def _agy_cli_homes():
    """Homes containing an `agy` OAuth token (T3 Code's usage-home and/or the user's HOME), newest token first."""
    candidates = [HOME]
    if AGY_T3_PROVIDERS.exists():
        candidates += [p / "usage-home" for p in AGY_T3_PROVIDERS.iterdir() if p.is_dir()]
    found = []
    for h in candidates:
        tok = h / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        try:
            if tok.is_file():
                found.append((tok.stat().st_mtime, h))
        except OSError:
            pass
    return [h for _, h in sorted(found, key=lambda x: x[0], reverse=True)]


def _antigravity_cli_live(now_ms):
    """Fallback when Antigravity Desktop is closed (e.g. using T3 Code): query `agy usage --json` directly."""
    exe = _agy_cli_exe()
    homes = _agy_cli_homes() if exe else []
    if not exe or not homes:
        return None
    flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    for h in homes:
        env = {**os.environ, "HOME": str(h), "USERPROFILE": str(h), "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
        try:
            r = subprocess.run([exe, "usage", "--json"], capture_output=True, text=True, encoding="utf-8",
                               errors="replace", env=env, timeout=15, creationflags=flags)
            if r.returncode != 0 or not r.stdout.strip():
                continue
            wins = _agy_buckets(json.loads(r.stdout), now_ms)
            if wins:
                return {"plan": None, "ts": now_ms, "windows": wins}
        except (OSError, ValueError, subprocess.SubprocessError):
            continue
    return None


def _antigravity_live(now_ms):
    hubs = sorted(AGY_HUBS.glob("hub_*.json"), key=lambda p: p.stat().st_mtime, reverse=True) if AGY_HUBS.exists() else []
    if hubs:
        import urllib.request
        direct = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # local call: never through a proxy

        def call(hub, method):
            req = urllib.request.Request(f"http://127.0.0.1:{int(hub['httpPort'])}{AGY_RPC}{method}",
                                         data=b'{"metadata": {"ideName": "antigravity", "extensionName": "antigravity"}}',
                                         headers={"Content-Type": "application/json", "Connect-Protocol-Version": "1",
                                                  "X-Codeium-Csrf-Token": str(hub["csrfToken"])})
            with direct.open(req, timeout=2) as r:
                return json.loads(r.read())

        for fp in hubs[:6]:  # newest first; hubs left by earlier runs have a closed port
            try:
                hub = json.loads(fp.read_text(encoding="utf-8"))
                wins = _agy_buckets(call(hub, "RetrieveUserQuotaSummary"), now_ms)
            except (OSError, ValueError, KeyError, TypeError):
                continue
            try:  # the plan name only, for the header ("Google AI Pro")
                plan = ((call(hub, "GetUserStatus").get("userStatus") or {}).get("userTier") or {}).get("name")
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                plan = None
            return {"plan": plan, "ts": now_ms, "windows": wins}
    cli = _antigravity_cli_live(now_ms)
    if cli:
        return cli
    if not hubs and not _agy_cli_exe():
        raise FileNotFoundError("Antigravity not installed")
    raise AppClosed("Antigravity is not running")


def by_group(entries):
    """Antigravity's answer split into one limits entry per model group ("Antigravity · Gemini", "… · Claude/GPT"),
    shown like Claude and Codex; entries without groups pass through."""
    out = []
    for e in entries:
        groups = list(dict.fromkeys(w.get("group") for w in e["windows"]))
        if e["client"] != "Antigravity" or not groups or None in groups:
            out.append(e)
            continue
        out += [{**e, "client": f"Antigravity · {g}", "windows": [w for w in e["windows"] if w["group"] == g]}
                for g in groups]
    return out


def _limit(client, live, now_ms, cache, fallback=None, force=False):
    """{client, plan, ts, live, error, windows}; None when the client is not signed in on this PC.
    `cache[client]` = {next: no call before (ms), at: last call, entry: last answer, good: last live answer}; updated
    in place. `force` (a manual refresh) skips the TTL, never a failure's backoff."""
    c = cache.get(client) or {}
    rate_limited = c.get("fails") and (c.get("entry") or {}).get("error") == "trop de requêtes"
    hold = c.get("at", 0) + FORCE_GAP_MS if force and not rate_limited else c.get("next", 0)
    if now_ms < hold and c.get("entry"):
        return _expire(c["entry"], now_ms)
    wait, fails = LIMITS_TTL_MS, 0
    try:
        ans = live(now_ms)
        if not ans.get("plan") and c.get("good"):
            ans = {**ans, "plan": c["good"].get("plan")}
        entry = c["good"] = {"client": client, "live": True, "error": None, **ans}
    except FileNotFoundError:
        return None
    except (PermissionError, OSError, ValueError, KeyError, TypeError, AttributeError) as e:  # HTTPError is an OSError
        code = getattr(e, "code", None)
        err = ("connexion expirée" if isinstance(e, PermissionError) or code in (401, 403)
               else f"{client} fermé" if isinstance(e, AppClosed)
               else "trop de requêtes" if code == 429 else f"erreur serveur {code}" if code else "serveur injoignable")
        # back off 5 → 10 → 20 min while it keeps failing: the 429 quota is shared with Claude Code / Desktop.
        # A closed local app is no failure: it is checked again at the normal pace, to catch its reopening.
        fails = 0 if isinstance(e, AppClosed) else c.get("fails", 0) + 1
        wait = min(LIMITS_TTL_MS * 2 ** max(0, fails - 1), LIMITS_MAX_WAIT_MS)
        if code == 429:
            try:
                wait = max(wait, int(e.headers.get("Retry-After", 0)) * 1000)
            except (TypeError, ValueError):
                pass
        # newest of: last live answer, local snapshot (Codex only)
        snaps = [s for s in (c.get("good"), fallback(now_ms) if fallback else None) if s]
        snap = max(snaps, key=lambda s: s.get("ts") or 0) if snaps else {"plan": None, "ts": None, "windows": []}
        entry = {**snap, "client": client, "live": False, "error": err}
    cache[client] = {**c, "next": now_ms + wait, "at": now_ms, "entry": entry, "fails": fails}
    return _expire(entry, now_ms)


def limits(now_ms=None, force=False):
    """Plan limits of every signed-in client, queried in parallel through the shared cache (`force`: see _limit)."""
    now_ms = now_ms or time.time() * 1000
    cache = load_json(LIMITS_CACHE) or {}
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(3) as ex:
        jobs = [ex.submit(_limit, "Claude", _claude_live, now_ms, cache, None, force),
                ex.submit(_limit, "ChatGPT", _codex_live, now_ms, cache, codex_limits, force),  # the plan behind Codex
                ex.submit(_limit, "Antigravity", _antigravity_live, now_ms, cache, None, force)]
    out = by_group([r for r in (j.result() for j in jobs) if r])
    save_json(LIMITS_CACHE, cache)
    return out


def refresh(days=1, force=False):
    """One refresh's figures: {summary of the period, limits, streak}."""
    s, rows = period(days)
    start = period_start_ms()
    return {"summary": s, "limits": limits(force=force), "streak": streak([r for r in rows if r["ts"] >= start])}


def refresh_isolated(days=1, force=False):
    """refresh() in a short-lived child process. Reading rows and pricing them peaks at tens of MB, and CPython keeps
    a peak's heap after freeing it: done in a child, that memory goes back to Windows when the child exits, and the
    tray keeps only the few kB of figures. The child is `python data.py refresh …`, or the .exe itself once frozen
    (tokscale_tray hands it to cli); it writes to a temporary file, since a windowed .exe has no stdout. In this
    process when the child fails."""
    import tempfile
    fd, out = tempfile.mkstemp(prefix="tokscale_", suffix=".json")
    os.close(fd)
    args = ["refresh", str(days), "1" if force else "0", out]
    cmd = [sys.executable] + args if FROZEN else [sys.executable, "-X", "utf8", str(Path(__file__))] + args
    try:
        p = subprocess.run(cmd, capture_output=True, timeout=180, creationflags=subprocess.CREATE_NO_WINDOW)
        if p.returncode == 0:
            r = json.loads(Path(out).read_text(encoding="utf-8"))
            r["streak"] = tuple(r["streak"])
            return r
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
        pass
    finally:
        try:
            os.remove(out)
        except OSError:
            pass
    return refresh(days, force)


def cli(argv):
    """The refresh child: refresh <days> <force 0|1> <output file>."""
    Path(argv[3]).write_text(json.dumps(refresh(int(argv[1]), argv[2] == "1")), encoding="utf-8")


def load_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def save_json(path, obj):
    """Atomic write (tray and panel threads, a second tray instance); a failed write only loses a cache."""
    try:
        tmp = Path(path).with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(obj), encoding="utf-8")
        os.replace(tmp, path)
    except OSError:
        pass


def codex_limits(now_ms=None):
    """Latest Codex rate-limit snapshot from the newest rollouts: {plan, ts, windows: [{label, used, resets_at}]} or None.
    A window whose reset time has passed is reported as 0 % used."""
    now_ms = now_ms or time.time() * 1000
    # shortcut: only live sessions/*.jsonl are scanned; archived .zst rollouts are always older
    files = sorted(glob(str(CODEX_HOME / "sessions" / "**" / "*.jsonl"), recursive=True), key=os.path.getmtime, reverse=True)
    for fp in files[:20]:
        last = None
        for line in _lines(fp):
            if '"rate_limits":{' in line:
                last = line
        if not last:
            continue
        try:
            o = json.loads(last)
            rl, ts = o["payload"]["rate_limits"], _iso_ms(o["timestamp"])
        except (ValueError, KeyError, TypeError):
            continue
        wins = [_window(w.get("window_minutes") or 0, w.get("used_percent"), (w.get("resets_at") or 0) * 1000, now_ms)
                for w in (rl.get("primary"), rl.get("secondary")) if w]
        return {"plan": rl.get("plan_type"), "ts": ts, "windows": wins}
    return None


# --- Antigravity: protobuf blobs in SQLite; field numbers from tokscale's antigravity_cli.rs ---

def _pb_fields(buf):
    """Yield (field_number, value) from a protobuf message; value is int (varint/fixed) or bytes."""
    i, n = 0, len(buf)

    def varint():
        nonlocal i
        shift = v = 0
        while i < n:
            b = buf[i]
            i += 1
            v |= (b & 0x7F) << shift
            if b < 0x80:
                return v
            shift += 7
        raise ValueError("truncated varint")

    try:
        while i < n:
            tag = varint()
            field, wire = tag >> 3, tag & 7
            if wire == 0:
                yield field, varint()
            elif wire == 2:
                ln = varint()
                yield field, bytes(buf[i:i + ln])
                i += ln
            elif wire == 1:
                yield field, int.from_bytes(buf[i:i + 8], "little")
                i += 8
            elif wire == 5:
                yield field, int.from_bytes(buf[i:i + 4], "little")
                i += 4
            else:
                return  # groups / unknown wire type: stop rather than misread
    except ValueError:
        return


def _pb(buf, *path, kind=bytes):
    """First value at a nested field path, e.g. _pb(blob, 1, 4) -> chatModel.usage (bytes)."""
    for depth, f in enumerate(path):
        last = depth == len(path) - 1
        buf = next((v for k, v in _pb_fields(buf or b"") if k == f and isinstance(v, kind if last else bytes)), None)
        if buf is None:
            return None
    return buf


def _pb_ts(buf):
    s = _pb(buf, 1, kind=int) if buf else None
    return s * 1000 + (_pb(buf, 2, kind=int) or 0) // 1_000_000 if s else None


def _pb_str(buf, *path):
    v = _pb(buf, *path)
    try:
        v = v.decode("utf-8").strip() if v else ""
    except UnicodeDecodeError:
        return ""
    return v


def read_antigravity(since_ms=0):
    # shortcut: agy 1.1.18 inferred per-generation stamps not decoded; those turns use the steps table or session start
    import sqlite3
    import urllib.parse
    out, seen = [], set()
    for fp in [f for app in ANTIGRAVITY_APPS  # same order as reader/
               for f in sorted(glob(str(GEMINI_HOME / app / "conversations" / "*.db")))]:
        try:
            mtime = os.path.getmtime(fp) * 1000
            # SQLite WAL: new rows can sit in the -wal file while the .db itself is untouched
            if max(mtime, os.path.getmtime(fp + "-wal") * 1000 if os.path.exists(fp + "-wal") else 0) < since_ms:
                continue
            conn = sqlite3.connect(f"file:{fp}?mode=ro", uri=True, timeout=5)
            gens = conn.execute("SELECT idx, data FROM gen_metadata ORDER BY idx").fetchall()
            meta = conn.execute("SELECT data FROM trajectory_metadata_blob LIMIT 1").fetchone()
            steps = conn.execute("SELECT metadata FROM steps WHERE step_type = 15 AND metadata IS NOT NULL").fetchall()
            conn.close()
        except (OSError, sqlite3.Error):
            continue
        meta = meta[0] if meta else b""
        session_ts = _pb_ts(_pb(meta, 2)) or mtime
        uri = _pb_str(meta, 1, 1)
        project = urllib.parse.unquote(uri.removeprefix("file:///")).replace("/", os.sep) if uri.startswith("file:") else ""
        by_resp, by_idx = {}, {}
        for (m,) in steps:
            ts = _pb_ts(_pb(m, 1))
            if ts:
                rid, gi = _pb_str(m, 9, 11), _pb(m, 20, 3, kind=int)
                if rid:
                    by_resp[rid] = ts
                if gi is not None:
                    by_idx[gi] = ts
        # rows without #19 inherit the model another row of the same file paired with their display label
        label_model = {}
        for _, blob in gens:
            m19, m21 = _pb_str(blob, 1, 19), _pb_str(blob, 1, 21)
            if m19 and m21 and m19.lower() != "gemini-default":
                label_model.setdefault(m21, m19)
        session = Path(fp).stem
        for idx, blob in gens:
            chat = _pb(blob, 1)
            usage = _pb(chat, 4)
            if not usage:
                continue
            g = lambda f: _pb(usage, f, kind=int) or 0
            inp, total_out, cw, cr, reasoning, resp_out = g(2), g(3), g(4), g(5), g(9), g(10)
            o = resp_out or max(total_out - reasoning, 0)
            if not (inp or o or cr or cw or reasoning):
                continue
            rid = _pb_str(usage, 11)
            if rid:
                if rid in seen:
                    continue
                seen.add(rid)
            ts = _pb_ts(_pb(chat, 9, 4)) or by_resp.get(rid) or by_idx.get(idx) or session_ts
            if ts < since_ms:
                continue
            m19 = _pb_str(chat, 19)
            model = (m19 if m19 and m19.lower() != "gemini-default" else "") or \
                label_model.get(_pb_str(chat, 21)) or m19 or "unknown"
            # thinking tokens are billed as output
            out.append(_row(ts, "Antigravity", model, session, "", project, inp, o, reasoning, cr, cw,
                            price(model, inp, o + reasoning, cr, cw, 0), billed_out=o + reasoning))
    return out


def read_fast(since_ms=0):
    """Claude + Codex + Antigravity rows parsed by the Rust reader (reader/: same rules as read_claude / read_codex /
    read_antigravity, files in parallel, per-file cache), priced here so pricing lives in one place.
    None when the binary is missing or fails: read_all then falls back to the Python readers."""
    if not READER.exists():
        return None
    try:
        p = subprocess.run([str(READER), str(int(since_ms)), str(CLAUDE_PROJECTS), str(CODEX_HOME), str(GEMINI_HOME),
                            str(READER_CACHE)], capture_output=True, timeout=120, creationflags=subprocess.CREATE_NO_WINDOW)
        d = json.loads(p.stdout) if p.returncode == 0 else None
        out = [_row(ts, CLAUDE_ENTRYPOINTS.get(ep, "Claude Code"), model, session, "", cwd, inp, o, think, cr,
                    w5m + w1h, price(model, inp, o, cr, w5m, w1h))
               for ts, ep, model, session, cwd, inp, o, think, cr, w5m, w1h in d["claude"]]
        out += [_row(ts, "Codex", model, session, "", cwd, inp, o, rs, cr, cw, price(model, inp, o, cr, cw, 0))
                for ts, model, session, cwd, inp, o, rs, cr, cw in d["codex"]]
        # Antigravity thinking tokens are billed as output
        out += [_row(ts, "Antigravity", model, session, "", project, inp, o, rs, cr, cw, price(model, inp, o + rs, cr, cw, 0),
                     billed_out=o + rs)
                for ts, model, session, project, inp, o, rs, cr, cw in d["antigravity"]]
    except (OSError, ValueError, TypeError, KeyError, subprocess.TimeoutExpired):
        return None
    return out


def read_all(since_ms=0):
    fast = read_fast(since_ms)
    if fast is None:
        fast = read_claude(since_ms) + read_codex(since_ms) + read_antigravity(since_ms)
    rows = read_opencode(since_ms) + fast
    release_prices()
    return rows


def release_prices():
    """Drop the LiteLLM table (~9 MB in memory) once its models are resolved: _price_cache keeps the few entries in
    use, and the table is reloaded from disk only when a model it has not seen yet shows up."""
    global _prices
    _prices = None


def trim_memory():
    """Return what the process no longer uses: Python garbage, then idle pages to Windows (they come back from the
    standby list in microseconds if needed). Called while the tray idles: after a refresh, when the panel closes."""
    gc.collect()
    k32 = ctypes.windll.kernel32
    k32.GetCurrentProcess.restype = ctypes.c_void_p
    ctypes.windll.psapi.EmptyWorkingSet(ctypes.c_void_p(k32.GetCurrentProcess()))


def totals(rows):
    t = {k: sum(r[k] for r in rows) for k in ("cost", "saved", "input", "output", "reasoning", "cache_read", "cache_write")}
    t["tokens"] = t["input"] + t["output"] + t["cache_read"] + t["cache_write"]
    return t


def summary(rows, days=1, past=None):
    """Panel figures for a period of `days` (1 = today, 0 = all history): totals, message and active-day counts,
    split by client and by model, and an activity series (per hour today, per day, per week beyond 120 days).
    The series also covers `past` ({(date, hour): [cost, tokens]}, see history()) before the period, so the chart can
    scroll back; series["view"] = its last buckets that make the period."""
    def split(key):
        by = {}
        for r in rows:
            by.setdefault(r[key], []).append(r)
        return sorted(({"name": k, "msgs": len(rs), **totals(rs), "first": min(r["ts"] for r in rs),
                        "last": max(r["ts"] for r in rs), "project": rs[0]["project"],
                        "title": next((r["title"] for r in rs if r["title"]), "")}
                       for k, rs in by.items()), key=lambda a: (-a["cost"], -a["tokens"]))

    stamps = [datetime.fromtimestamp(r["ts"] / 1000) for r in rows]
    today = datetime.now().date()
    first = (today - timedelta(days=days - 1)) if days else min((d.date() for d in stamps), default=today)
    past = {k: v for k, v in (past or {}).items() if k[0] < first}  # what the period's rows do not hold already
    unit = "h" if days == 1 else "sem" if (today - first).days + 1 > 120 else "j"
    start = min([first] + [k[0] for k in past])
    if unit == "sem":
        start -= timedelta(days=start.weekday())  # weeks start on Monday
    size = {"h": 1, "j": 24, "sem": 168}[unit]  # hours per bucket (wall clock, as the axis reads)
    index = lambda day, hour: ((day - start).days * 24 + hour) // size
    n = index(today, 23) + 1
    cost, toks = [0.0] * n, [0] * n
    for (day, hour), (c, t) in past.items():
        i = index(day, hour)
        cost[i] += c
        toks[i] += t
    for r, d in zip(rows, stamps):
        i = index(d.date(), d.hour)
        if 0 <= i < n:
            cost[i] += r["cost"]
            toks[i] += r["input"] + r["output"] + r["cache_read"] + r["cache_write"]
    return {"totals": totals(rows), "msgs": len(rows), "days": len({d.date() for d in stamps}),
            "client": split("client"), "model": split("model"), "project": split("project"), "session": split("session"),
            "series": {"unit": unit, "start": int(datetime.combine(start, datetime.min.time()).timestamp() * 1000),
                       "cost": cost, "tokens": toks, "view": 24 if unit == "h" else n - index(first, 0)}}


_history = (None, {})  # (the day it was read, its hourly activity before that day)


def history():
    """{(date, hour): [cost, tokens]} of every day before today, read once a day: the activity chart scrolls back
    through it and the streak counts its days."""
    global _history
    today = datetime.now().date()
    if _history[0] != today:
        saved = load_json(HISTORY_FILE) or {}
        if saved.get("day") == today.isoformat():  # read today already (an earlier run)
            hours = {(datetime.strptime(d, "%Y-%m-%d").date(), h): [c, t] for d, h, c, t in saved["hours"]}
        else:
            hours = {}
            for r in read_all(0):
                d = datetime.fromtimestamp(r["ts"] / 1000)
                if d.date() < today:
                    b = hours.setdefault((d.date(), d.hour), [0.0, 0])
                    b[0] += r["cost"]
                    b[1] += r["input"] + r["output"] + r["cache_read"] + r["cache_write"]
            save_json(HISTORY_FILE, {"day": today.isoformat(),
                                     "hours": [[d.isoformat(), h, c, t] for (d, h), (c, t) in hours.items()]})
        _history = (today, hours)
    return _history[1]


def streak_of(active_days, today):
    """(consecutive active days up to today, active today): a streak still holds today if yesterday was active."""
    d = today if today in active_days else today - timedelta(days=1)
    n = 0
    while d in active_days:
        n += 1
        d -= timedelta(days=1)
    return n, today in active_days


def streak(today_rows=None):
    """Current streak over the whole history, (days, active today): past days from history(), today from
    `today_rows` when given."""
    today = datetime.now().date()
    rows = today_rows if today_rows is not None else read_all(period_start_ms())
    return streak_of({d for d, _ in history()} | ({today} if rows else set()), today)


def period(days):
    """(summary of the period, its rows). summary["prev_cost"]: cost of the previous period up to the same point in
    time (today vs yesterday at this hour, 7 days vs the 7 before…); None for all history."""
    start, now = period_start_ms(days), time.time() * 1000
    span = days * 86_400_000
    rows = read_all(start - span if days else 0)
    cur = [r for r in rows if r["ts"] >= start]
    s = summary(cur, days, history() if days else None)
    s["prev_cost"] = sum(r["cost"] for r in rows if start - span <= r["ts"] <= now - span) if days else None
    return s, cur


if __name__ == "__main__" and sys.argv[1:2] == ["refresh"]:  # the child of refresh_isolated, from source
    cli(sys.argv[1:])
