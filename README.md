# usagereader

Reads your Claude Code usage logs (`~/.claude/projects/**/*.jsonl`), prices every
API call in USD, and graphs **tokens vs. dollars**: in the terminal or as an
interactive HTML report. One file, Python 3.8+ standard library only.

## Usage

```bash
python3 usagereader.py              # daily table + USD/token bar graph
python3 usagereader.py monthly
python3 usagereader.py model        # which models cost the most
python3 usagereader.py session
python3 usagereader.py project
python3 usagereader.py html --open  # interactive Chart.js report -> claude-usage.html
python3 usagereader.py json         # raw aggregated data
```

Options: `--since 2026-11-01`, `--until 20261130`, `--dir PATH` (extra log dir),
`--utc`, `--prices prices.json`, `-o report.html`, `-w 40` (bar width).

## HTML report

- Daily / monthly / cumulative **USD (bars) vs tokens (line)** on dual axes
- Tokens by type (input, output, cache write, cache read) per day
- Cost split by token type, cost vs tokens per model, tokens-vs-USD scatter per session
- KPIs: total cost, total tokens, average $ per 1M tokens, cache savings

## Pricing

Prices (USD per 1M tokens) live in `PRICES` at the top of `usagereader.py`.
Cache writes default to 1.25x input (5 min) / 2x input (1 h), cache reads to 0.1x
input unless set per model; `speed: "fast"` calls are charged 2x. Override or add
models with `--prices`:

```json
{ "claude-opus-5-5": { "in": 4.0, "out": 20.0, "cr": 0.2 } }
```

Costs are API-equivalent estimates: on a Pro/Max subscription this is what the
same usage would cost at API rates, not what you were billed.
