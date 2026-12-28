# RQrun MCP

[中文](README.md) | English

Connect **RQrun (rq.run)** training data to your AI assistant, so it can answer "how far did I run this year", "analyze yesterday's run", or "am I overtraining this week" — without exporting files or taking screenshots.

> Read-only. It never modifies or deletes your records, and **never touches your password**.

```
You:  How far have I run this year?
AI:   (calls get_period_stats) 471.3 km across 83 runs, average pace 6'58"/km…
```

---

## What it can do

| Ask like this | Tool used |
|---|---|
| How far did I run today / yesterday | `list_activities` |
| Analyze yesterday's run — was my pace steady? | `get_activity` |
| Chart my splits and heart rate | `render_chart` |
| Draw the route of this run | `render_chart` (`kind="route"`) |
| How much did I run this month | `get_period_stats` |
| How does this week compare to last / recent mileage trend | `compare_periods` |
| Compare this run with my last similar one — where did I regress | `compare_activities` |
| How have my PBs progressed over the years | `get_pb_progress` |
| Export this run as GPX / TCX | `export_activity` |
| Am I overtraining this week | `get_training_status` |
| What marathon time am I currently capable of | `get_runlevel` |
| Am I doing too much easy volume or too little intensity | `get_intensity` |
| Which days did I run this month | `get_calendar` |
| My max HR, PBs, RQ coin balance | `get_profile` |

Charts are rendered as PNG inside the server — no browser automation or extra tooling on the user's machine.

---

## Supported clients

Same server, five clients — only the config file location differs.

| Client | Config location | Notes |
|---|---|---|
| **Claude Code** | `~/.claude.json` (user) or `.mcp.json` (project) | or `claude mcp add` |
| **Codex CLI** | `~/.codex/config.toml` → `[mcp_servers.rqrun]` | TOML format |
| **ZCode** | `~/.zcode/cli/config.json` (`mcp.servers`) | can also import from Claude Code / Codex |
| **WorkBuddy** | `~/.workbuddy/mcp.json` | paste JSON in the UI |
| **DeepSeek Harness** | profile's `cordis.patch.yml` | via `@deepseek-ai/dsh-mcp-client` |
| Universal | `~/.agents/mcp.json` | cross-tool convention |

Per-client walkthroughs: [`docs/`](docs/).

---

## Quick start

### Option 1 — one-shot installer (recommended)

```bash
git clone https://github.com/Golden0Voyager/rq_run_mcp.git
cd rq_run_mcp
./install.sh
```

The script does four things:

```
[1/4] locate Python (3.11+)
[2/4] create .venv and install deps (mcp / websockets / pillow) — nothing system-wide
[3/4] open a login window; you sign in once
[4/4] detect installed clients and write their MCP config
```

Configure a single client:

```bash
./install.sh --client=claude      # claude / codex / zcode / workbuddy / dsh
```

On macOS you can also just double-click `install.command`.

### Option 2 — manual

```bash
python3 -m venv .venv
./.venv/bin/python -m pip install -r requirements.txt
./.venv/bin/python rq_mcp.py login
```

Then add this to your client's MCP config (use absolute paths):

```json
{
  "mcpServers": {
    "rqrun": {
      "command": "/absolute/path/rqrun-mcp/.venv/bin/python",
      "args": ["/absolute/path/rqrun-mcp/rq_mcp.py"]
    }
  }
}
```

---

## How login works

`login` opens a **separate browser window** (Chrome / Edge / Chromium / Brave — whichever is installed; your everyday browser is untouched):

1. Sign in to RQrun normally — password, SMS code, or WeChat QR
2. The window closes automatically and the session cookie is saved to `~/.rq-mcp/session.json` (mode 600)
3. Valid for ~30 days; when it expires just say "log in to RQrun" in chat

> Do not press F12 in that window. RQrun ships an anti-debugging script that blanks the page when DevTools opens. The login helper blocks that script; normal sign-in is unaffected.

**Your password only ever goes to RQrun's own login page.** The tool stores only the session cookie.

---

## Tools (14, all read-only against RQrun)

| Tool | Purpose |
|---|---|
| `list_activities` | Activity list, filterable by date and sport |
| `get_activity` | One activity: splits, HR zones, technique metrics, pauses, neighbours, optional per-second streams |
| `render_chart` | Chart images: per-km pace/HR, GPS route map, or weekly volume |
| `get_period_stats` | Year / month / week / lifetime aggregates (custom range unavailable; single sport) |
| `compare_periods` | Week/month comparison across recent N periods with period-over-period deltas |
| `compare_activities` | Two activities side by side: metrics, splits, pace variability, HR drift |
| `get_pb_progress` | PB progression per distance with dates and each improvement |
| `export_activity` | Export one activity as GPX / TCX into `~/.rq-mcp/exports/` |
| `get_training_status` | Fitness, fatigue, form (RQ scores, not TrainingPeaks CTL/ATL) and recovery time |
| `get_runlevel` | Current runlevel, percentile, race predictions, per-distance breakdown |
| `get_intensity` | Time and load per intensity zone, cadence/stride/ground-contact |
| `get_calendar` | Daily summary for a given month |
| `get_profile` | Max/resting HR, zones, PBs, RQ coin balance |
| `login` | Open the login window |

Intentionally **not** exposed: sending SMS codes, deleting records, renaming, logging out, or any other write operation.

---

## Privacy

- All requests go from **your machine** directly to `rq.run`; no third-party server involved
- Credentials live only in `~/.rq-mcp/session.json` (mode 600) and are never committed
- The repo contains no user data; `.gitignore` excludes `.venv/`, `session.json`, `charts/`

---

## FAQ

**"Login expired"** — say "log in to RQrun" in chat, or re-run `./install.sh`.

**Windows / Linux?** — yes. `login` looks for a Chromium-based browser (Chrome / Edge / Chromium / Brave) and opens the login window on macOS, Linux, and Windows alike. Set `RQ_CHROME_PATH=/path/to/browser` to point it at a specific one.

If automatic login still fails, fall back to pasting the cookie manually:

```bash
# macOS / Linux
./.venv/bin/python rq_mcp.py login --manual
# Windows (PowerShell)
.venv\Scripts\python.exe rq_mcp.py login --manual
```

Note the interpreter path differs per platform: `.venv/bin/python` on macOS/Linux, `.venv\Scripts\python.exe` on Windows. Use the matching path as `command` in your MCP config.

**How do I update?** — if you installed via `git clone`, run `./.venv/bin/python rq_mcp.py update` from the repo: it runs `git pull --ff-only` and syncs dependencies. Restart your AI client afterwards. `./.venv/bin/python rq_mcp.py version` prints the current version.

**Does it upload my data?** — The tool itself only talks to `rq.run`; there is no third-party relay. But the data it returns goes into **your AI client's conversation**, so a cloud model provider processes it under their terms — the same as pasting the numbers into the chat yourself.

**Where is data stored locally?** `~/.rq-mcp/session.json` (session cookie, mode 600), `~/.rq-mcp/chrome-profile/` (a dedicated browser profile used only for login; delete the folder to remove all of it), and `~/.rq-mcp/exports/` (GPX/TCX files from `export_activity`; safe to delete anytime).

**Why is data slightly stale?** API responses are cached in memory for 5 minutes per process so one analysis doesn't re-fetch dozens of times. Re-login, logout, or restarting the client clears it; set `RQ_MCP_CACHE_TTL=0` to disable caching.

More: [`docs/troubleshooting.md`](docs/troubleshooting.md).

---

## Layout

```
rq_run_mcp/
├── rq_mcp.py            # server: login + 14 tools + chart rendering
├── install.sh           # one-shot installer
├── install.command      # macOS double-click wrapper
├── requirements.txt
├── docs/                # per-client guides
├── examples/            # copy-paste config samples
└── dsh-bundle/          # DeepSeek Harness bundle form
```

---

## Disclaimer

An unofficial third-party tool, not affiliated with RQrun. It reads **your own account's** data through public web endpoints. Respect RQrun's terms of service; do not use it for bulk scraping or commercial purposes.

## License

MIT
