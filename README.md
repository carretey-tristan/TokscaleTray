# Tokscale Tray

Windows systray icon + panel for AI coding token usage and cost (OpenCode, Claude Desktop / Claude Code, Codex).
Reads local data directly; network calls: the daily LiteLLM price table and the plan-limit endpoints below.

## Run

```bat
pip install -r requirements.txt
cd reader && cargo build --release && cd ..
run.bat
```

The Rust build is optional: without `reader/target/release/tokscale-reader.exe` the app uses the Python readers
(same rows, ~20× slower).

- **Icon** (drawn for the taskbar's 16 px: no tile, bold digits as large as it allows — condensed for three —,
  white or dark after the taskbar theme, a full-width meter under them, smoothed 4x): today's cost (the meter: the most-used limit), the most-used limit,
  Antigravity's most-used window, a client's most-used window ("plus haute": Claude, ChatGPT, Antigravity · Gemini…)
  or any window of any client shown (Claude 5 h, ChatGPT semaine…), as a % in the panel's used / remaining view; its bar takes the accent colour ≥ 50 % used, red ≥ 80 %.
  Chosen in *personnaliser → icône* (with a preview) or the right-click menu, both
  built from the limits read (older settings are converted). Below $1 the cost mode shows the Tokscale mark.
  **Hover**: today's cost/tokens + the limits shown.
- **Click**: the native panel above the tray (Tkinter inside the tray process — opens in ~40 ms, no browser); it is
  the whole interface:
  - next to the logo, the streak flame: consecutive days with activity over the whole history (past days read
    once a day, then only today is checked); lit in fire colours once today is active, grey while today still
    has to keep it;
  - cost and tokens for today / 7 / 30 / 90 days / all, with the change vs the previous period *up to the same point
    in time*, what prompt caching saved, input / output / cache;
  - activity chart per hour / day / week: the current bucket in the accent; a dotted line marks the average per
    active bucket (hover a bar for its own value); when a few big days would flatten the rest, the scale stops at
    1.6 x the 90th percentile and those bars are cut (a notch near their top); time axis with hours (the date at
    midnight), weekdays (7 days), a date a week (30 days) or month names. The mouse wheel (or a sideways scroll)
    over it moves back and forth through the whole history, a sixth of the period per notch; once scrolled back the
    corner shows the dates shown, and the view is back to now at the next opening. Below, for what is shown: peak,
    average per active bucket, and the total once scrolled back (at now it is the amount at the top), each in $ with its tokens under it (hovering a bar gives both too). The hourly history before today is read once a day (`data.history()`), and the streak
    flame counts its days;
  - Claude + Codex limits (used ⇄ remaining; the notch on each meter marks a steady pace, hover for the elapsed
    share; "vide vers … à ce rythme" warning);
  - split by client, model, project or session: 6 rows, *+ N autres* shows as many as the screen holds, the wheel
    scrolls, hovering a row shows its details (messages, input / output, cache; a session's start, length, project).
  A period not read yet shows as a pulsing skeleton of the previous one (same layout and height) until it arrives.
  Long texts are shortened rather than cut ("réinit. jeu. 15:00", "vide vers jeu. 11:55"); hovering a split row
  shows its full name and details under the list.
  Opens on the figures in memory (today is kept current by the tray), refreshes every minute while open; *↻ maj
  20:12* (bottom right) reads everything again at once, and the *↻* next to *limites* the limits alone, the limits too past their 5-min cache (unless a vendor is
  backing off, and not more than once per 30 s; same as *Actualiser* in the right-click menu); closes on
  outside click, Esc, or a second click on the icon. Follows the Windows light/dark theme.
- **Motion**: the panel slides and fades in; numbers count up, bars and meters grow; changing period or a refresh
  morphs from the figures on screen; the amber underline glides between tabs. One ~60 fps tween timeline, ~6 ms per
  frame, running only during a transition (no CPU when idle).
- **Notifications**: Windows toast when a live limit crosses 80 % and 95 % (once per window); toggle in the right-click menu.
- **Colours** (right-click menu): *Thème* — automatique (follows Windows), sombre, clair — and *Couleur d'accent* —
  ambre, vert, turquoise, bleu, violet, rose (in hue order) — for the tab underline, the current bar and the logo pointer (panel and
  icon); amber / vermilion stay reserved for limits needing attention. Every text colour reads at ≥ 4.5:1 (WCAG AA,
  checked by `test_tray.py`); numbers stay joined to their units when a line wraps.
- **Personnaliser** (button at the bottom of the panel) — a settings page inside the panel, in four short tabs, with
  one kind of control per kind of choice: a switch for on / off (the whole row clicks), a segmented control for a
  few values (the accent pill glides to the choice), swatches for colours — rounded shapes are drawn by PIL at 4x and scaled
  down (`Panel._shape`, cached per size and colour), since Tk's canvas draws curves without anti-aliasing:
  - *panneau*: show / hide each block (cost, activity chart, input · output · cache, cache savings, limits, split)
    and reorder them with ↑ ↓; text size 90–130 % (the whole layout scales), width, split rows (4 / 6 / 10),
    animations, and launch at Windows login (*lancer au démarrage*, also in the right-click menu; registers under
    `HKCU\...\Run` and cleans up any legacy Startup shortcut);
  - *couleurs*: background — auto or one of 11 soft vertical gradients: graphite, nuit, océan, forêt, ardoise,
    prune, braise, aube, papier, brume, sable (small texts are nudged until they read at ≥ 4.5:1 on both ends of
    the gradient; `test_tray.py` checks every background); the theme row (Windows / sombre / clair) only with the
    auto background, a preset bringing its own; the accent (it also colours limits needing attention — ≥ 50 %
    used, run-out warnings, the icon meter —; critical ≥ 80 % stays red);
  - *limites*: used / remaining; the style — *séparées* (a meter per window, its reset and pace), *une barre* (one
    bar per client, 5 h values and warning above it, the week's below), *anneaux* (a ring per client, Apple-Fitness
    style, centred side by side with the client's short name under it: 5 h outside, the week inside a little
    dimmer, on a track tinted with its colour, round ends, each with its pace tick; the hovered arc (5 h or
    week) thickens around its own circle (its own short tween) and the client's name lights up; no figures until hovered — an arc gives its window's %, reset or run-out on
    the line under the rings, the centre the whole client with its source; idle, that line keeps the run-out
    warnings) or *compact* (a line per
    client: "5 h 45 %" over a thin meter per window, run-outs on a line of their own; hovering a client shows where
    its figures come from); Windows alerts, and a switch per client and window: a hidden window
    leaves the panel, the icon ("–" if it was the one shown), the tooltip and the alerts;
  - *icône*: a live preview of the tray icon, then today's cost, the most-used limit (Antigravity's), or per
    client its most-used window ("max") or one window; and how often the tray refreshes the icon, tooltip and
    alerts: every 1 / 2 / 5 / 15 min (also *Actualisation auto* in the right-click menu; the limits are asked
    for at most every 5 min whatever the interval).
- Choices are saved in `settings.json`, shared by the icon, its tooltip and the panel. The file can be edited by hand:
  every value is validated when read (unknown keys, colours that are not `#rrggbb`, bad block lists fall back to the
  defaults).
- `install_startup.bat`: start with Windows (TokscaleTray.exe when built, else the script with pythonw).
- **TokscaleTray.exe**: `python -m pip install pyinstaller`, then `python build_exe.py` — one file, no console, the
  Rust reader packed inside, its app icon the Tokscale mark. Settings and caches stay next to the .exe
  (`data.APP_DIR`), so built in this folder it shares them with a run from source. Its refresh child is the .exe
  itself (`TokscaleTray.exe refresh <days> <force> <out.json>`), reusing the parent's unpacked files: refreshes
  cost as from source; only a standalone start unpacks (~2.5 s). Run one of the two, not both (two icons).

Footprint: ~18 MB private memory at rest (~28 MB after the panel showed every period and settings tab), down from
~45–60 MB. Reading and pricing rows peaks at tens of MB, and CPython keeps a peak's heap after freeing it, so every
refresh runs in a short-lived child (`data.refresh_isolated`: `python data.py refresh <days> <force>`, ~0.26 s) that
prints only the figures; the tray and the panel never hold rows (in-process fallback if the child fails). The child
starts fast because sqlite3 / urllib / concurrent.futures are imported where used, and it does not parse the
LiteLLM table (~9 MB) to price: the entries in use are kept in `prices_models.json` (valid for one version of the
table, which is still refreshed daily); the hourly history before today is kept for the day in
`history_cache.json`. When the panel closes its drawing and images (background, anti-aliased shapes, swatches) are
dropped and redrawn at the next opening; garbage is collected and idle pages go back to Windows (`data.trim_memory`).

## Files

| File | Role |
|------|------|
| `data.py` | Readers + pricing (shared); calls the Rust reader, falls back to its own Python readers |
| `build_exe.py` | Builds TokscaleTray.exe with PyInstaller (icon, Rust reader inside) |
| `reader/` | Rust reader for Claude, Codex and Antigravity: files in parallel, per-file cache (`reader_cache.json`, reused while a file's size and mtime are unchanged) |
| `tokscale_tray.py` | Tray icon, tooltip, notifications |
| `panel.py` | Native panel (Tkinter canvas, runs in the tray process) + the Tokscale mark |
| `test_tray.py` | Self-check |

## Data sources

| Client | Source |
|--------|--------|
| OpenCode (local models) | `~/.local/share/opencode/opencode.db` |
| OpenCode (Claude), Claude Desktop, Claude Code | `~/.claude/projects/**/*.jsonl` (split by `entrypoint`) |
| Codex | `~/.codex/sessions`, `~/.codex/archived_sessions` (`*.jsonl`, `*.jsonl.zst`); rate limits from the latest `rate_limits` event |
| Antigravity (agent, CLI, IDE) | `~/.gemini/antigravity[-cli\|-ide]/conversations/*.db` (protobuf, field map from tokscale; the IDE folder mirrors the agent's conversations — duplicates are merged by response id) |

### Plan limits

The ChatGPT plan's limits (read through Codex) are listed as "ChatGPT"; usage stays under "Codex", the app.

Queried live from each vendor's usage endpoint — at most once per 5 min per vendor, through `limits_cache.json`
shared by the tray and the panel; after a failure it backs off 10 then 20 min (the 429 quota is shared with
Claude Code / Desktop; Retry-After is honoured; manual refresh still retries after non-429 errors) — with the sign-in
already on this PC; each token is sent only to its own vendor. When Claude's 8 h access token expires, it is refreshed
via Anthropic's OAuth endpoint and the rotated tokens are atomically written back to `~/.claude/.credentials.json` so
the CLI stays signed in.

| Client | Token | Endpoint |
|--------|-------|----------|
| Claude | `~/.claude/.credentials.json` | `api.anthropic.com/api/oauth/usage` |
| ChatGPT (Codex) | `~/.codex/auth.json` | `chatgpt.com/backend-api/wham/usage` |
| Antigravity | `~/.gemini/antigravity/daemon/hub_*.json` | `127.0.0.1:<port>` `LanguageServerService/RetrieveUserQuotaSummary` |

**Antigravity** limits come from its local language server, reachable only while Antigravity runs (port and CSRF
token in `~/.gemini/antigravity/daemon/hub_*.json`, newest first; old hubs have closed ports): `RetrieveUserQuotaSummary`
— the data of its own quota screen — gives, per model group (Gemini; Claude and GPT), a 5-hour and a weekly
bucket, shown as "Antigravity · Gemini" and "Antigravity · Claude/GPT" like Claude and Codex (pace notch, run-out
warning; "non entamée" for a window not started). The token goes to 127.0.0.1 only, without any proxy; only the
quota figures and the plan name are kept. Closed: the last reading is shown with "Antigravity fermé", checked again
every 5 min. The icon can show its most-used bucket; the tooltip shortens itself to fit Windows' 127 characters.

On an error (`connexion expirée`, `trop de requêtes`…) the last live reading is shown instead — or, for Codex, its
local snapshot if newer — marked `*` in the tooltip and "relevé il y a …" in the panel. Both endpoints are undocumented.

Reading all history (~8 500 responses): 0.13 s with the Rust reader and its cache (0.9 s the first time), 3 s in Python.
`test_tray.py` checks that the Rust and Python readers return identical rows.

**Cache savings** (`saved` on every row): the same prompt billed entirely as fresh input — cache reads and writes
included, so the write premium counts against it — minus the real cost. Ids no table lists are mapped to the model
serving them (`MODEL_ALIASES`, e.g. `codex-auto-review` → `gpt-5.1-codex-mini`, as tokscale does).

Costs use LiteLLM rates incl. long-context tiers; checked against `tokscale --json`: within 0.5 %.
