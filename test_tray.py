"""Self-check: python test_tray.py"""
import time
import data

# Pricing: 1M output tokens of claude-opus-4-6 = $25 (LiteLLM table); local models are free
assert abs(data.price("claude-opus-4-6", 0, 1_000_000, 0, 0, 0) - 25) < 1e-6
assert data.price("qwen-refiner", 1000, 1000, 0, 0, 0) == 0
# Variant suffix falls back to the base model; long prompts use the >272k tier rate (gpt-6.1-sol: $2 -> $4 /M)
assert data.price("gemini-3.1-pro-low", 1_000_000, 0, 0, 0, 0) > 0
assert abs(data.price("gpt-6.1-sol", 100_000, 0, 0, 0, 0) - 0.2) < 1e-9
assert abs(data.price("gpt-6.1-sol", 300_000, 0, 0, 0, 0) - 1.2) < 1e-9
# Aliased ids get their serving model's price; cache savings = same prompt billed as fresh input minus real cost
assert data.price("codex-auto-review", 1_000_000, 0, 0, 0, 0) == data.price("gpt-5.1-codex-mini", 1_000_000, 0, 0, 0, 0) > 0
r = data._row(0, "Codex", "gpt-6.1-sol", "s", "", "", 10_000, 0, 0, 90_000, 0, data.price("gpt-6.1-sol", 10_000, 0, 90_000, 0, 0))
assert abs(r["saved"] - (data.price("gpt-6.1-sol", 100_000, 0, 0, 0, 0) - r["cost"])) < 1e-12 and r["saved"] > 0
assert data._row(0, "OpenCode", "qwen-refiner", "s", "", "", 1, 1, 0, 1, 0, 0)["saved"] == 0

# Rust reader (reader/) gives exactly the Python readers' rows, same order (last 7 days to keep the test short)
if data.READER.exists():
    since = data.period_start_ms(7)
    fast = data.read_fast(since)
    assert fast is not None, "reader/ binary failed"
    assert fast == data.read_claude(since) + data.read_codex(since) + data.read_antigravity(since), "Rust != Python"
else:
    print("reader/ not built: Python readers only (cd reader && cargo build --release)")

t0 = time.perf_counter()
rows = data.read_all()
print(f"{len(rows)} responses read in {time.perf_counter() - t0:.2f}s")
assert all(r["ts"] > 0 and r["cost"] >= 0 for r in rows)
keys = [(r["client"], r["session"], r["ts"], r["model"], r["output"]) for r in rows]
assert len(keys) == len(set(keys)), "duplicate responses"

for c in sorted({r["client"] for r in rows}):
    sub = [r for r in rows if r["client"] == c]
    t = data.totals(sub)
    print(f"  {c:18} {len(sub):6} msgs  ${t['cost']:9.2f}  {t['tokens']:>13,} tokens")
lim = data.codex_limits()
if lim:  # Codex local snapshot: percentages in range; every window counts as reset once its reset time has passed
    assert all(0 <= w["used"] <= 100 for w in lim["windows"])
    assert all(w["used"] == 0 for w in data.codex_limits(now_ms=4e12)["windows"])

# Live usage payloads (shapes as returned by the vendors) parse into windows, without network
real_get = data._get_json
data._get_json = lambda url, tok, h: {
    data.CODEX_USAGE_URL: {"plan_type": "plus", "rate_limit": {
        "primary_window": {"used_percent": 92, "limit_window_seconds": 18000, "reset_at": 2_000_000_000},
        "secondary_window": {"used_percent": 30, "limit_window_seconds": 604800, "reset_at": 2_000_000_000}}},
    data.CLAUDE_USAGE_URL: {"five_hour": {"utilization": 37.0, "resets_at": "2033-05-18T03:33:20+00:00"},
                            "seven_day": {"utilization": 29.0, "resets_at": "2033-05-18T03:33:20+00:00"}}}[url]
for client, fn in (("Codex", data._codex_live), ("Claude", data._claude_live)):
    try:
        w = fn(1)["windows"]
    except FileNotFoundError:
        continue  # not signed in on this PC
    assert [x["label"] for x in w] == ["5 h", "semaine"] and w[0]["used"] in (92, 37), (client, w)
data._get_json = real_get

# Shared limits cache: one call per TTL; on 429 keep the last live answer (marked not live) and honour Retry-After
import urllib.error
calls, cache, fail = [], {}, [False]
def fake_live(now):
    calls.append(now)
    if fail[0]:
        raise urllib.error.HTTPError("u", 429, "Too Many", {"Retry-After": "900"}, None)
    return {"plan": "pro", "ts": now, "windows": [data._window(300, 40, now + 3_600_000, now)]}
t0 = 1_000_000_000_000
assert data._limit("Claude", fake_live, t0, cache)["live"] and len(calls) == 1
assert data._limit("Claude", fake_live, t0 + 60_000, cache)["live"] and len(calls) == 1  # cached
# "actualiser": past the TTL once 30 s went by since the last call, never within them
assert data._limit("Claude", fake_live, t0 + 20_000, cache, force=True) and len(calls) == 1
assert data._limit("Claude", fake_live, t0 + 60_000, cache, force=True)["live"] and len(calls) == 2
calls.pop(); t0 += 60_000
fail[0] = True
r = data._limit("Claude", fake_live, t0 + data.LIMITS_TTL_MS, cache)
assert len(calls) == 2 and not r["live"] and r["error"] == "trop de requêtes" and r["windows"][0]["used"] == 40
assert data._limit("Claude", fake_live, t0 + data.LIMITS_TTL_MS + 600_000, cache) and len(calls) == 2  # Retry-After 15 min
assert data._limit("Claude", fake_live, t0 + data.LIMITS_TTL_MS + 660_000, cache, force=True) and len(calls) == 2  # backoff holds
assert data._limit("Claude", fake_live, t0 + 2 * 3_600_000, cache)["windows"][0]["used"] == 0  # reset passed meanwhile
# non-429 error (e.g. connexion expirée): manual refresh (force=True) retries once FORCE_GAP_MS passed
err_calls, err_cache = [], {}
def flaky(now):
    err_calls.append(now)
    if len(err_calls) == 1:
        raise PermissionError("token expired")
    return {"plan": "pro", "ts": now, "windows": [data._window(300, 12, now + 3_600_000, now)]}
assert data._limit("Claude", flaky, t0, err_cache)["error"] == "connexion expirée"
assert data._limit("Claude", flaky, t0 + 60_000, err_cache, force=True)["live"] and len(err_calls) == 2

# Antigravity quotas (its quota screen): per model group a 5-hour and a weekly bucket; an omitted remainingFraction is
# an exhausted bucket, no resetTime a bucket not started; one limits entry per group; when Antigravity is closed the
# last reading stays, without backing off
summary = {"response": {"groups": [
    {"displayName": "Gemini Models", "buckets": [
        {"window": "weekly", "remainingFraction": 0.75, "resetTime": "2033-05-18T03:33:20Z"},
        {"window": "5h", "resetTime": "2033-05-18T03:33:20Z"}]},
    {"displayName": "Claude and GPT models", "buckets": [{"window": "weekly", "remainingFraction": 1},
                                                         {"window": "5h", "remainingFraction": 1}]}]}}
wins = data._agy_buckets(summary, 1e12)
# `agy usage --json` (CLI / T3 Code fallback) uses snake_case under command.data.groups: same windows
cli_summary = {"command": {"name": "usage", "data": {"groups": [
    {"name": "Gemini Models", "buckets": [
        {"window": "weekly", "remaining_fraction": 0.75, "reset_time": "2033-05-18T03:33:20Z"},
        {"window": "5h", "reset_time": "2033-05-18T03:33:20Z"}]},
    {"name": "Claude and GPT models", "buckets": [{"window": "weekly", "remaining_fraction": 1},
                                                  {"window": "5h", "remaining_fraction": 1}]}]}}}
assert data._agy_buckets(cli_summary, 1e12) == wins
entries = data.by_group([{"client": "Antigravity", "live": True, "error": None, "plan": "Pro", "ts": 1, "windows": wins}])
assert [e["client"] for e in entries] == ["Antigravity · Gemini", "Antigravity · Claude/GPT"], entries
assert [(w["label"], w["used"], w["minutes"]) for w in entries[0]["windows"]] == [("5 h", 100.0, 300), ("semaine", 25.0, 10080)]
assert all(w["resets_at"] == 0 and w["used"] == 0 for w in entries[1]["windows"])
cache = {"Antigravity": {"good": {"client": "Antigravity", "live": True, "error": None, "plan": "Pro", "ts": 1, "windows": wins}}}
def closed(now):
    raise data.AppClosed("not running")
r = data._limit("Antigravity", closed, 1e12, cache)
assert not r["live"] and r["error"] == "Antigravity fermé" and r["windows"][0]["used"] == 100
assert cache["Antigravity"]["fails"] == 0 and cache["Antigravity"]["next"] == 1e12 + data.LIMITS_TTL_MS
import tokscale_tray
assert tokscale_tray.icon_content("agy", 0, entries, "used")[0] == "100"
# hidden limits: one window, or every window of a client (the client then goes); the icon shows "–" for a hidden one
shown = data.shown_limits(entries, ["Antigravity · Gemini|semaine", "Antigravity · Claude/GPT|5 h",
                                    "Antigravity · Claude/GPT|semaine"])
assert [(e["client"], [w["label"] for w in e["windows"]]) for e in shown] == [("Antigravity · Gemini", ["5 h"])]
assert tokscale_tray.icon_content("agy", 0, data.shown_limits(entries, [f"{e['client']}|{w['label']}" for e in entries
                                                                               for w in e["windows"]]), "used")[0] == "–"
# the tooltip always fits Windows' 127 characters, every client still listed
four = [{"client": c, "live": True, "windows": [{"label": "5 h", "used": 40.0, "resets_at": 4e12},
                                                {"label": "semaine", "used": 55.0, "resets_at": 4e12}]}
        for c in ("Claude", "Codex", "Antigravity · Gemini", "Antigravity · Claude/GPT")]
tip = tokscale_tray.tooltip({"cost": 64.6, "tokens": 2.1e8}, four, "left")
assert len(tip) <= 127 and tip.count("\n") == 4 and "AG Claude/GPT 60%/45%" in tip, tip

for L in data.limits():
    print(f"Limits {L['client']:7} {'live ' if L['live'] else 'local'} " + ", ".join(f"{w['label']} {w['used']:.0f}%" for w in L["windows"]),
          L["error"] or "")
# Settings: only known keys/values are saved; bad files fall back to defaults (temp file, user's settings untouched)
import os, tempfile
real_settings = data.SETTINGS_FILE
data.SETTINGS_FILE = data.Path(tempfile.mkdtemp()) / "settings.json"
assert data.settings()["days"] == 1 and data.settings()["limit_view"] == "used"
assert data.save_settings(days=7, limit_view="left", evil="x", notify="yes")["days"] == 7
assert data.settings() == {"days": 7, "limit_view": "left", "breakdown": "client", "notify": True, "icon": "cost",
                           "theme": "auto", "accent": "amber", "scale": 1.0, "width": 340, "motion": True, "rows": 6,
                           "limit_style": "split", "refresh": 2,
                           "background": "auto", "sections": list(data.SECTIONS), "hidden_limits": []}
# the block list is validated: known blocks, no duplicates; unknown keys (e.g. old "colors") are dropped
s2 = data.save_settings(sections=["split", "hero"], colors={"dark": {"bg": "#102030"}})
assert s2["sections"] == ["split", "hero"] and "colors" not in s2
# hidden limits: de-duplicated, strings only (still on the temporary settings file)
assert data.save_settings(hidden_limits=["Claude|5 h", "Claude|5 h", 3])["hidden_limits"] == ["Claude|5 h"]
assert data.save_settings(sections=["hero", "hero"], scale=7)["sections"] == ["split", "hero"]  # rejected, kept
data.SETTINGS_FILE.write_text('{"sections": "x", "scale": 1.3}')
assert data.settings()["sections"] == list(data.SECTIONS) and data.settings()["scale"] == 1.3
data.SETTINGS_FILE.write_text("{not json")
assert data.settings()["days"] == 1
# icon setting: older values converted, anything else refused (still on the temporary settings file)
data.SETTINGS_FILE.write_text('{"icon": "codex_week"}')
assert data.settings()["icon"] == "win:ChatGPT|semaine" and data.save_settings(icon="nope")["icon"] == "win:ChatGPT|semaine"
data.SETTINGS_FILE.write_text('{"icon": "win:Codex|5 h", "hidden_limits": ["Codex|semaine"]}')  # Codex limits = ChatGPT
assert data.settings()["icon"] == "win:ChatGPT|5 h" and data.settings()["hidden_limits"] == ["ChatGPT|semaine"]
assert data.save_settings(icon="top:Claude")["icon"] == "top:Claude" and data.save_settings(icon="top:")["icon"] == "top:Claude"
assert data.save_settings(icon="agy")["icon"] == "agy"
data.SETTINGS_FILE = real_settings
assert data.period_start_ms(7) < data.period_start_ms() <= time.time() * 1000

# Launch at Windows login: toggle HKCU\...\Run under a test name, and detect/clean up legacy Startup shortcut
real_name, real_lnk = data.STARTUP_NAME, data._startup_lnk
tmp_lnk = data.Path(tempfile.mkdtemp()) / "TokscaleTray.lnk"
data.STARTUP_NAME, data._startup_lnk = "TokscaleTray_Test", lambda: tmp_lnk
try:
    assert not data.startup_enabled()
    tmp_lnk.write_bytes(b"")  # legacy shortcut detected as enabled
    assert data.startup_enabled()
    assert data.set_startup(True) is True and data.startup_enabled() and not tmp_lnk.exists()  # migrated to Run key
    assert data.set_startup(False) is False and not data.startup_enabled()
    assert "TokscaleTray" in data.startup_command() or "tokscale_tray.py" in data.startup_command()
finally:
    data.set_startup(False)
    data.STARTUP_NAME, data._startup_lnk = real_name, real_lnk

# Tray: remaining view in the tooltip; one notification per window and level, live data only
import tokscale_tray
lim = {"client": "Claude", "live": True, "windows": [{"label": "5 h", "minutes": 300, "used": 83.0, "resets_at": 4e12}]}
assert tokscale_tray._fmt_limits(lim, "left").startswith("Claude reste 5 h 17%")
tr, sent = tokscale_tray.TokscaleTray(), []
tr.icon = type("I", (), {"notify": lambda self, msg, title: sent.append(title)})()
tr._notify_limits([lim], True); tr._notify_limits([lim], True)
assert sent == ["Claude : limite proche"], sent
lim["windows"][0]["used"] = 96.0; tr._notify_limits([lim], True)
lim["live"] = False; lim["windows"][0]["used"] = 99.0; tr._notify_limits([lim], True)
assert len(sent) == 2, sent

# Refresh in a child process: same figures as in this process; the hourly history and the resolved prices come back
# from their disk caches the same
iso, here = data.refresh_isolated(7), data.refresh(7)
assert set(iso) == {"summary", "limits", "streak"} and iso["summary"]["series"]["view"] == 7
assert abs(iso["summary"]["totals"]["cost"] - here["summary"]["totals"]["cost"]) < 1.0  # a reply may land in between
h0 = dict(data.history()); data._history = (None, {})
assert data.history() == h0, "history_cache.json reads back the same buckets"
saved = data._saved_prices()
assert saved and all(saved[m] == data._price_cache[m] for m in saved)

# Panel figures, formatting, pace and the tray icon (no window is opened)
import panel
sm = data.summary([data._row(1.7e12, "A", "m", "s", "", "", 1, 1, 0, 0, 0, 2.0)] * 2)
assert sm["msgs"] == 2 and sm["days"] == 1 and sm["client"][0]["cost"] == 4.0 and sm["model"][0]["name"] == "m"
assert panel.cost(1234.5) == "1 234,50 $" and panel.tok(30_700_000) == "30,7 M" and panel.tok(2e6) == "2 M"
n = 1e12  # 5 h window, 2.5 h in, 70 % used -> runs out in ~64 min; 42 % -> lasts until the reset
assert round((panel.runs_out({"minutes": 300, "used": 70, "resets_at": n + 9e6}, n) - n) / 6e4) == 64
assert panel.runs_out({"minutes": 300, "used": 42, "resets_at": n + 9e6}, n) is None
week, _ = data.period(7)  # the period is the series' last "view" buckets; history before it lets the chart scroll back
ws = week["series"]
assert ws["view"] == 7 and abs(sum(ws["cost"][-7:]) - week["totals"]["cost"]) < 1e-6 and len(ws["cost"]) >= 7
from datetime import datetime as _dt, date as _date, timedelta as _td
midnight = _dt.combine(_date.today(), _dt.min.time()).timestamp() * 1000
assert panel.bucket_label({"unit": "h", "start": midnight}, 9) == "9 h – 10 h"
past = {(_date.today() - _td(3), 10): [5.0, 100]}  # history: 3 days back, before a 1-day period
hs = data.summary([], 1, past)["series"]
assert hs["view"] == 24 and len(hs["cost"]) == 4 * 24 and hs["cost"][10] == 5.0 and sum(hs["cost"]) == 5.0
assert panel.item_name("project", "C:\\Users\\me\\Projects\\Tokscale\\") == "Tokscale" and panel.item_name("project", "") == "(sans projet)"
assert week["project"] and abs(sum(a["cost"] for a in week["project"]) - week["totals"]["cost"]) < 1e-6
assert panel.elapsed({"minutes": 300, "resets_at": n + 4.5e6}, n) == 0.75 and panel.ease(0) == 0 and panel.ease(1) == 1
assert week["session"] and all(a["first"] <= a["last"] for a in week["session"])
# readable: every text colour ≥ 4.5:1 on the panel background (WCAG AA), each theme; accents follow the choice
def contrast(a, b):
    lum = lambda h: sum(w * ((c / 12.92) if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4)
                        for w, c in zip((0.2126, 0.7152, 0.0722), (int(h[i:i + 2], 16) / 255 for i in (1, 3, 5))))
    hi, lo = sorted((lum(a), lum(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)
for theme in ("dark", "light"):
    P = panel.palette({"theme": theme, "accent": "violet", "background": "auto"})
    assert P["accent"] == data.ACCENTS["violet"][1 if theme == "dark" else 2]
P = panel.palette({"theme": "dark", "accent": "cyan", "background": "auto"})  # warnings follow the accent
assert P["warn"] == panel.readable(data.ACCENTS["cyan"][1], (P["bg"], P["bg2"]), P["text"]) and P["crit"] != P["warn"]
for bg in data.BACKGROUNDS:  # every background: all texts readable at both ends of its gradient
    P = panel.palette({"theme": "auto", "accent": "amber", "background": bg})
    bad = [(k, g) for k in ("text", "muted", "faint", "warn", "crit") for g in ("bg", "bg2") if contrast(P[k], P[g]) < 4.5]
    assert not bad, (bg, bad)
    for acc in data.ACCENTS:  # text on the accent pills of the settings page
        Q = panel.palette({"theme": "auto", "accent": acc, "background": bg})
        assert contrast(Q["on_accent"], Q["accent"]) >= 4.5, (bg, acc, contrast(Q["on_accent"], Q["accent"]))
assert panel.item_name("session", "x", {"title": "", "project": "C:/p/Tok", "first": n}).startswith("Tok · ")
# streak flame: active today counts; otherwise yesterday still holds the streak (unlit); a gap ends it
D = _date(2026, 11, 29)
days = {D - _td(k) for k in (1, 2, 3, 5)}
assert data.streak_of(days | {D}, D) == (4, True) and data.streak_of(days, D) == (3, False)
assert data.streak_of({D - _td(2)}, D) == (0, False)
# activity stat blocks for the buckets shown: peak bucket, average per active bucket, total
sep5 = {"unit": "j", "start": _dt(2026, 9, 5).timestamp() * 1000, "tokens": [1000, 0, 2000, 3000, 0, 4000, 0]}
NB = " "
assert panel.activity_blocks(sep5, [1, 0, 2, 3, 0, 4, 0], True) == [
    (f"pic · 10{NB}sept.", f"4,00{NB}$", f"4{NB}k{NB}tokens"), ("moy. / jour actif", f"2,50{NB}$", f"2,5{NB}k{NB}tokens"),
    ("total", f"10,00{NB}$", f"10{NB}k{NB}tokens")]
assert panel.activity_blocks({"unit": "h", "start": midnight, "tokens": [0, 9, 0, 9]}, [0, 5, 0, 2], True)[0][:2] == (
    f"pic · 1{NB}h", f"5,00{NB}$")
assert panel.activity_blocks(sep5, [9, 0, 0, 0, 0, 0, 0], False)[2] == ("total", f"9{NB}tokens", "")  # tokens only
assert panel.span_label(sep5, 30) == f"5{NB}sept. – 4{NB}oct." and panel.span_label({"unit": "h", "start": midnight}, 24) ==     panel.day_name(_dt.now())
# time axis: hours; weekdays over a week; a date every 7 days up to a month; month starts beyond; "auj." last
assert [t for _, t in panel.chart_ticks({"unit": "h", "start": midnight}, 24)] == [f"0{NB}h", f"6{NB}h", f"12{NB}h", f"18{NB}h"]
eve = {"unit": "h", "start": midnight - 4 * 3_600_000}  # scrolled back: 20 h yesterday -> 19 h; midnight shows the date
assert [t for _, t in panel.chart_ticks(eve, 24)][:2] == [f"{_dt.now().day}{NB}{panel.MONTHS[_dt.now().month - 1]}", f"6{NB}h"]
assert panel.chart_ticks(sep5, 7, now=False)[-1] == (6, "ven."), panel.chart_ticks(sep5, 7, now=False)
week = [t for _, t in panel.chart_ticks(sep5, 7)]
assert week[0] == "sam." and week[-1] == "auj." and len(week) == 7, week
month = panel.chart_ticks(sep5, 30)
assert [i for i, _ in month] == [1, 8, 15, 22, 29] and month[-1][1] == "auj.", month
long_ = [t for _, t in panel.chart_ticks(sep5, 86)]
assert long_ == ["sept.", "oct.", "nov.", "auj."], long_

# tray icon: what it shows per mode, in the used / remaining view; a missing window shows "–"
lims = [{"client": "Claude", "live": True, "windows": [{"label": "5 h", "used": 64.0, "resets_at": 4e12},
                                                       {"label": "semaine", "used": 28.0, "resets_at": 4e12}]},
        {"client": "Codex", "live": True, "windows": [{"label": "5 h", "used": 91.0, "resets_at": 4e12}]}]
ic = tokscale_tray.icon_content
assert ic("cost", 31.9, lims, "used") == ("32", 91.0, 91.0) and ic("cost", 0.4, [], "used") == ("", None, None)
assert ic("max", 0, lims, "used") == ("91", 91.0, 91.0) and ic("win:Claude|5 h", 0, lims, "left") == ("36", 36.0, 64.0)
assert ic("win:Claude|semaine", 0, lims, "used")[0] == "28" and ic("win:Codex|semaine", 0, lims, "used") == ("–", None, None)
opts = [v for v, _ in tokscale_tray.icon_options(lims)]  # from the limits read: per client its highest, then each window
assert opts == ["cost", "max", "top:Claude", "win:Claude|5 h", "win:Claude|semaine", "top:Codex", "win:Codex|5 h"], opts
assert ic("top:Claude", 0, lims, "used") == ("64", 64.0, 64.0) and ic("top:Nobody", 0, lims, "used")[0] == "–"
for mode in opts:
    for light in (False, True):
        im = tokscale_tray.make_icon(*ic(mode, 1450, lims, "used"), size=32, light=light)
        assert im.size == (32, 32) and im.mode == "RGBA" and im.getchannel("A").getbbox()  # something drawn

today = data.totals(data.read_all(data.period_start_ms()))
print(f"Today: ${today['cost']:.2f}  {today['tokens']:,} tokens")
print("OK")
