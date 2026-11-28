# Claude Usage (usagereader)

A dark-mode dashboard that reads **every Claude chat on your computer** and shows
what it cost in **USD vs. tokens**, with filters, live refresh and graphs.

## Get the .exe

**Download:** GitHub → *Actions* → *Build executables* → latest run → *Artifacts* →
`ClaudeUsage-windows.exe` (also macOS and Linux builds). Pushing a tag like `v2.0.0`
attaches them to a GitHub Release.

**Or build it yourself on Windows:** install Python 3.9+ from python.org, then run
`build_exe.bat`. The exe ends up in `dist\ClaudeUsage.exe`.

Double-click `ClaudeUsage.exe`. A small console window starts a local server and
your browser opens `http://127.0.0.1:8765`. Close the console window to quit.
(Windows SmartScreen may warn on first run because the exe isn't code-signed:
*More info → Run anyway*.)

## What it reads

| Source | Where | Accuracy |
|---|---|---|
| Claude Code (CLI, IDE, desktop app) | `~/.claude/projects`, `~/.config/claude/projects`, `$CLAUDE_CONFIG_DIR`, Claude desktop app data folders | exact tokens from the logs |
| claude.ai chats | import your data export (*Settings → Privacy → Export data*), via the **Import claude.ai** button | **estimated**: the export has no token counts (≈4 chars/token, each reply re-reads the chat so far), priced as a model you pick |

## Dashboard

- **Refresh** button (or press `R`) plus **auto-refresh** (15 s – 5 min). It only
  re-parses log files that changed, so it stays fast.
- **Filters:** Today / 7D / 30D / 90D / All, custom date range, source, model,
  project, chat search, and click any chat, model or project to drill in.
  Filters are remembered.
- **Charts:** USD (bars) vs tokens (line), daily / weekly / monthly / cumulative;
  tokens by type; where the money goes (input / output / cache write / cache read);
  cost vs tokens per model; cost per project; tokens-vs-USD scatter per chat.
- **Tables:** every chat and every model, sortable, with $ per 1M tokens.
- Toggle whether cache reads count as tokens (they're cheap but huge).

## Command line (Python 3.9+, no dependencies)

```bash
python3 usagereader.py                 # dashboard (same as the exe)
python3 usagereader.py daily           # terminal table + bar graph
python3 usagereader.py model           # also: monthly, chat, project
python3 usagereader.py html            # standalone HTML snapshot (works offline)
python3 usagereader.py json
python3 usagereader.py --import claude-export.zip
```

Options: `--since/--until YYYY-MM-DD`, `--dir PATH`, `--port 8765`, `--no-browser`,
`--chat-model claude-opus-5-5`, `--prices prices.json`, `--utc`.
The exe accepts the same arguments.

## Pricing

USD per 1M tokens, in `PRICES` at the top of `usagereader.py`. Cache writes default to
1.25× input (5 min) / 2× (1 h), cache reads 0.1× input unless a model sets its own;
fast mode is 2×. Override with `--prices`:

```json
{ "claude-opus-5-5": { "in": 4.0, "out": 20.0, "cr": 0.2 } }
```

Costs are API list-price equivalents. On a Pro/Max subscription that's what the usage
*would* cost on the API, not what you're billed.

## Privacy

Everything stays on your machine. The server listens on `127.0.0.1` only, rejects
requests addressed to other hostnames, and only accepts writes from its own page.
Imports and settings live in `%APPDATA%\usagereader` (Windows) or `~/.usagereader`.
