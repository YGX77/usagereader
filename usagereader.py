#!/usr/bin/env python3
"""usagereader - read Claude Code usage logs and graph tokens vs USD.

Reads the JSONL transcripts Claude Code writes under ~/.claude/projects
(and $CLAUDE_CONFIG_DIR/projects), totals tokens per message, prices them
in USD with the model price table below, and prints terminal charts or
writes an interactive HTML report.

No dependencies beyond the Python 3.8+ standard library.
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
import webbrowser
from collections import defaultdict
from datetime import datetime, timezone

# ---------------------------------------------------------------------------
# Pricing: USD per 1M tokens.
#   in / out       base input and output
#   cr             cache read  (defaults to 0.1 x input)
#   cw5 / cw1h     cache write 5-minute / 1-hour (default 1.25x / 2x input)
# Matched by longest prefix of the model id. Edit freely, or pass
# --prices my_prices.json with the same shape to override.
# ---------------------------------------------------------------------------
PRICES = {
    "claude-fable-5-2":   {"in": 8.00,  "out": 40.00, "cr": 0.20},
    "claude-mythos-5-2":  {"in": 8.00,  "out": 40.00, "cr": 0.20},
    "claude-fable-5-1":   {"in": 10.00, "out": 50.00},
    "claude-mythos-5-1":  {"in": 10.00, "out": 50.00},
    "claude-fable-5":     {"in": 10.00, "out": 50.00},
    "claude-mythos":      {"in": 10.00, "out": 50.00},
    "claude-opus-5-5":    {"in": 4.00,  "out": 20.00, "cr": 0.20},
    "claude-opus-5":      {"in": 5.00,  "out": 25.00},
    "claude-opus-4-8":    {"in": 5.00,  "out": 25.00},
    "claude-opus-4-7":    {"in": 5.00,  "out": 25.00},
    "claude-opus-4-6":    {"in": 5.00,  "out": 25.00},
    "claude-opus-4-5":    {"in": 5.00,  "out": 25.00},
    "claude-opus-4-1":    {"in": 15.00, "out": 75.00},
    "claude-opus-4":      {"in": 15.00, "out": 75.00},
    "claude-3-opus":      {"in": 15.00, "out": 75.00},
    "claude-sonnet-5-5":  {"in": 2.00,  "out": 10.00, "cr": 0.10},
    "claude-sonnet-5":    {"in": 2.00,  "out": 10.00},
    "claude-sonnet-4":    {"in": 3.00,  "out": 15.00},
    "claude-3-7-sonnet":  {"in": 3.00,  "out": 15.00},
    "claude-3-5-sonnet":  {"in": 3.00,  "out": 15.00},
    "claude-haiku-5-5":   {"in": 0.10,  "out": 0.50},
    "claude-haiku-4-5":   {"in": 1.00,  "out": 5.00},
    "claude-3-5-haiku":   {"in": 0.80,  "out": 4.00},
    "claude-3-haiku":     {"in": 0.25,  "out": 1.25},
}
FAST_MULTIPLIER = 2.0  # speed == "fast" (e.g. Opus 5.5 fast: $8/$40)

TOKEN_KINDS = ("input", "output", "cache_write", "cache_read")


def price_for(model: str, table: dict) -> dict | None:
    model = (model or "").lower()
    for p in ("anthropic.", "us.anthropic.", "eu.anthropic."):
        if model.startswith(p):
            model = model[len(p):]
    best = None
    for key in table:
        if model.startswith(key) and (best is None or len(key) > len(best)):
            best = key
    if best is None:
        return None
    p = dict(table[best])
    p.setdefault("cr", p["in"] * 0.1)
    p.setdefault("cw5", p["in"] * 1.25)
    p.setdefault("cw1h", p["in"] * 2.0)
    return p


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------
def log_dirs(extra: list[str]) -> list[str]:
    dirs = list(extra)
    env = os.environ.get("CLAUDE_CONFIG_DIR")
    if env:
        dirs += [os.path.join(d, "projects") for d in env.split(",")]
    home = os.path.expanduser("~")
    dirs += [os.path.join(home, ".claude", "projects"),
             os.path.join(home, ".config", "claude", "projects")]
    seen, out = set(), []
    for d in dirs:
        d = os.path.abspath(d)
        if d not in seen and os.path.isdir(d):
            seen.add(d)
            out.append(d)
    return out


def iter_records(dirs: list[str]):
    for d in dirs:
        for path in glob.glob(os.path.join(d, "**", "*.jsonl"), recursive=True):
            project = os.path.relpath(path, d).split(os.sep)[0]
            try:
                with open(path, encoding="utf-8", errors="replace") as fh:
                    for line in fh:
                        if '"usage"' not in line:
                            continue
                        try:
                            rec = json.loads(line)
                        except ValueError:
                            continue
                        yield project, rec
            except OSError:
                continue


def load_entries(dirs, table, since=None, until=None, tz_local=True):
    entries, seen = [], set()
    unknown_models = set()
    for project, rec in iter_records(dirs):
        msg = rec.get("message") or {}
        usage = msg.get("usage")
        if not isinstance(usage, dict):
            continue
        model = msg.get("model") or ""
        if model.startswith("<") or model == "":  # "<synthetic>" etc.
            continue
        key = (msg.get("id"), rec.get("requestId"))
        if key[0] and key in seen:  # streamed chunks repeat usage
            continue
        seen.add(key)

        ts_raw = rec.get("timestamp")
        try:
            ts = datetime.fromisoformat(ts_raw.replace("Z", "+00:00"))
        except Exception:
            continue
        if tz_local:
            ts = ts.astimezone()
        day = ts.strftime("%Y-%m-%d")
        if since and day < since:
            continue
        if until and day > until:
            continue

        inp = usage.get("input_tokens", 0) or 0
        out = usage.get("output_tokens", 0) or 0
        cr = usage.get("cache_read_input_tokens", 0) or 0
        cw = usage.get("cache_creation_input_tokens", 0) or 0
        cc = usage.get("cache_creation") or {}
        cw1h = cc.get("ephemeral_1h_input_tokens", 0) or 0
        cw5 = cc.get("ephemeral_5m_input_tokens", cw - cw1h) or 0
        if cw5 + cw1h != cw:
            cw5 = max(cw - cw1h, 0)

        p = price_for(model, table)
        if p is None:
            unknown_models.add(model)
            cost = 0.0
        else:
            cost = (inp * p["in"] + out * p["out"] + cr * p["cr"]
                    + cw5 * p["cw5"] + cw1h * p["cw1h"]) / 1e6
            if usage.get("speed") == "fast":
                cost *= FAST_MULTIPLIER

        entries.append({
            "ts": ts, "day": day, "month": day[:7], "model": model,
            "project": project, "session": rec.get("sessionId", "?"),
            "input": inp, "output": out, "cache_read": cr, "cache_write": cw,
            "cost": cost, "cw1h": cw1h,
        })
    entries.sort(key=lambda e: e["ts"])
    return entries, unknown_models


def group(entries, field):
    g = defaultdict(lambda: {k: 0 for k in TOKEN_KINDS} | {"cost": 0.0, "n": 0, "models": set()})
    for e in entries:
        row = g[e[field]]
        for k in TOKEN_KINDS:
            row[k] += e[k]
        row["cost"] += e["cost"]
        row["n"] += 1
        row["models"].add(e["model"])
    for row in g.values():
        row["total"] = sum(row[k] for k in TOKEN_KINDS)
    return dict(sorted(g.items()))


# ---------------------------------------------------------------------------
# Terminal output
# ---------------------------------------------------------------------------
USE_COLOR = sys.stdout.isatty() and os.environ.get("NO_COLOR") is None


def c(text, code):
    return f"\033[{code}m{text}\033[0m" if USE_COLOR else text


def fmt_tok(n):
    for unit, div in (("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if n >= div:
            return f"{n / div:.2f}{unit}"
    return str(int(n))


def bar(value, maxv, width):
    if maxv <= 0:
        return ""
    full = value / maxv * width
    blocks = "▏▎▍▌▋▊▉█"
    n = int(full)
    frac = full - n
    s = "█" * n
    if frac > 0.06 and n < width:
        s += blocks[min(int(frac * 8), 7)]
    return s


def print_table(title, groups, label, width=30):
    if not groups:
        print("No usage found.")
        return
    maxc = max(r["cost"] for r in groups.values()) or 1
    maxt = max(r["total"] for r in groups.values()) or 1
    lw = max(len(label), *(len(str(k)) for k in groups)) if len(groups) else len(label)
    lw = min(lw, 40)
    print()
    print(c(f" {title} ", "1;7"))
    hdr = (f"{label:<{lw}}  {'Input':>8} {'Output':>8} {'CacheW':>8} {'CacheR':>8} "
           f"{'Total':>9} {'USD':>9}  {'$/1M':>6}")
    print(c(hdr, "1"))
    for k, r in groups.items():
        per_m = r["cost"] / r["total"] * 1e6 if r["total"] else 0
        name = str(k)[:lw]
        print(f"{name:<{lw}}  {fmt_tok(r['input']):>8} {fmt_tok(r['output']):>8} "
              f"{fmt_tok(r['cache_write']):>8} {fmt_tok(r['cache_read']):>8} "
              f"{fmt_tok(r['total']):>9} {c(('$' + format(r['cost'], ',.2f')).rjust(9), '32')}  "
              f"{per_m:>6.2f}")
    tot = {k: sum(r[k] for r in groups.values()) for k in (*TOKEN_KINDS, "total", "cost")}
    per_m = tot["cost"] / tot["total"] * 1e6 if tot["total"] else 0
    print(c(f"{'TOTAL':<{lw}}  {fmt_tok(tot['input']):>8} {fmt_tok(tot['output']):>8} "
            f"{fmt_tok(tot['cache_write']):>8} {fmt_tok(tot['cache_read']):>8} "
            f"{fmt_tok(tot['total']):>9} {'$' + format(tot['cost'], ',.2f'):>9}  {per_m:>6.2f}", "1"))

    # Graph: USD vs tokens, side by side
    print()
    print(c(f"{'':<{lw}}  {'USD':<{width + 11}}  Tokens", "1"))
    for k, r in groups.items():
        name = str(k)[:lw]
        cb = bar(r["cost"], maxc, width)
        tb = bar(r["total"], maxt, width)
        print(f"{name:<{lw}}  {c(cb.ljust(width), '32')} {('$' + format(r['cost'], ',.2f')):>10}  "
              f"{c(tb.ljust(width), '36')} {fmt_tok(r['total']):>8}")


# ---------------------------------------------------------------------------
# HTML report (Chart.js)
# ---------------------------------------------------------------------------
HTML = r"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Claude Usage Report</title>
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.1/dist/chart.umd.min.js"></script>
<style>
:root{--bg:#f7f7f5;--card:#fff;--fg:#1d1d1b;--muted:#6b6b66;--line:#e4e4df;
--usd:#2f7d4f;--tok:#3a6ea5;--in:#3a6ea5;--out:#c06a2b;--cw:#8a5bb0;--cr:#9aa5ae}
@media (prefers-color-scheme:dark){:root{--bg:#161615;--card:#1f1f1d;--fg:#ececea;
--muted:#9b9b95;--line:#33332f;--usd:#5fbf85;--tok:#6fa3dc;--in:#6fa3dc;--out:#e39456;
--cw:#b38ad6;--cr:#7d8790}}
*{box-sizing:border-box}body{margin:0;background:var(--bg);color:var(--fg);
font:14px/1.45 system-ui,-apple-system,Segoe UI,sans-serif}
main{max-width:1150px;margin:0 auto;padding:24px 16px}
h1{font-size:22px;margin:0 0 4px}.sub{color:var(--muted);margin-bottom:20px}
.kpis{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-bottom:16px}
.kpi,.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:14px 16px}
.kpi .l{color:var(--muted);font-size:12px;text-transform:uppercase;letter-spacing:.04em}
.kpi .v{font-size:24px;font-weight:600;font-variant-numeric:tabular-nums}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:16px}
@media(max-width:800px){.grid{grid-template-columns:1fr}}
.card h2{font-size:15px;margin:0 0 10px}.full{grid-column:1/-1}
.chart{position:relative;height:300px}
.tabs{display:flex;gap:6px;margin-bottom:10px}
.tabs button{background:transparent;border:1px solid var(--line);color:var(--fg);
border-radius:6px;padding:4px 10px;cursor:pointer}
.tabs button.on{background:var(--fg);color:var(--bg)}
table{width:100%;border-collapse:collapse;font-variant-numeric:tabular-nums}
th,td{padding:6px 8px;border-bottom:1px solid var(--line);text-align:right;white-space:nowrap}
th:first-child,td:first-child{text-align:left}th{color:var(--muted);font-weight:500}
.scroll{overflow-x:auto}
</style></head><body><main>
<h1>Claude usage: tokens vs USD</h1>
<div class="sub" id="sub"></div>
<div class="kpis" id="kpis"></div>
<div class="grid">
 <div class="card full"><h2>Cost (USD) vs tokens over time</h2>
  <div class="tabs" id="tabs"><button data-g="daily" class="on">Daily</button>
  <button data-g="monthly">Monthly</button><button data-g="cumulative">Cumulative</button></div>
  <div class="chart"><canvas id="timeline"></canvas></div></div>
 <div class="card"><h2>Tokens by type per day</h2><div class="chart"><canvas id="stack"></canvas></div></div>
 <div class="card"><h2>Cost by token type</h2><div class="chart"><canvas id="costtype"></canvas></div></div>
 <div class="card"><h2>Cost vs tokens by model</h2><div class="chart"><canvas id="models"></canvas></div></div>
 <div class="card"><h2>Tokens vs USD per session</h2><div class="chart"><canvas id="scatter"></canvas></div></div>
 <div class="card full"><h2>By model</h2><div class="scroll"><table id="mtable"></table></div></div>
 <div class="card full"><h2>By day</h2><div class="scroll"><table id="dtable"></table></div></div>
</div></main>
<script>
const D = __DATA__;
const css = n => getComputedStyle(document.documentElement).getPropertyValue(n).trim();
const usd = v => '$' + v.toLocaleString(undefined,{minimumFractionDigits:2,maximumFractionDigits:2});
const tok = v => v>=1e9?(v/1e9).toFixed(2)+'B':v>=1e6?(v/1e6).toFixed(2)+'M':v>=1e3?(v/1e3).toFixed(1)+'K':String(v);
Chart.defaults.color = css('--muted'); Chart.defaults.borderColor = css('--line');
Chart.defaults.font.family = 'system-ui,sans-serif';
const T = D.totals;
document.getElementById('sub').textContent =
  `${D.range[0]} → ${D.range[1]} · ${D.count.toLocaleString()} API calls · generated ${D.generated}`;
document.getElementById('kpis').innerHTML = [
 ['Total cost', usd(T.cost)], ['Total tokens', tok(T.total)],
 ['Avg $ / 1M tokens', usd(T.total? T.cost/T.total*1e6:0)],
 ['Output tokens', tok(T.output)], ['Cache read', tok(T.cache_read)],
 ['Cache savings', usd(D.cache_savings)]
].map(([l,v])=>`<div class="kpi"><div class="l">${l}</div><div class="v">${v}</div></div>`).join('');

function series(kind){
  const src = kind==='monthly'? D.monthly : D.daily;
  const labels = Object.keys(src); let c=0,t=0;
  const cost = labels.map(k=> kind==='cumulative'? (c+=src[k].cost) : src[k].cost);
  const tks  = labels.map(k=> kind==='cumulative'? (t+=src[k].total) : src[k].total);
  return {labels,cost,tks};
}
const s0 = series('daily');
const tl = new Chart(document.getElementById('timeline'),{
 data:{labels:s0.labels,datasets:[
  {type:'bar',label:'USD',data:s0.cost,backgroundColor:css('--usd'),yAxisID:'y',borderRadius:3},
  {type:'line',label:'Tokens',data:s0.tks,borderColor:css('--tok'),backgroundColor:css('--tok'),
   yAxisID:'y1',tension:.25,pointRadius:4}]},
 options:{maintainAspectRatio:false,interaction:{mode:'index',intersect:false},
  scales:{y:{position:'left',title:{display:true,text:'USD'},ticks:{callback:usd}},
          y1:{position:'right',title:{display:true,text:'Tokens'},beginAtZero:true,grid:{drawOnChartArea:false},ticks:{callback:tok}}},
  plugins:{tooltip:{callbacks:{label:c=>c.dataset.label+': '+(c.dataset.yAxisID==='y'?usd(c.raw):tok(c.raw))}}}}});
document.getElementById('tabs').onclick = e=>{
  const g=e.target.dataset.g; if(!g) return;
  document.querySelectorAll('#tabs button').forEach(b=>b.classList.toggle('on',b===e.target));
  const s=series(g); tl.data.labels=s.labels; tl.data.datasets[0].data=s.cost; tl.data.datasets[1].data=s.tks;
  tl.data.datasets[0].type = g==='cumulative'?'line':'bar'; tl.update();
};
const kinds=[['input','Input','--in'],['output','Output','--out'],['cache_write','Cache write','--cw'],['cache_read','Cache read','--cr']];
const days=Object.keys(D.daily);
new Chart(document.getElementById('stack'),{type:'bar',
 data:{labels:days,datasets:kinds.map(([k,l,col])=>({label:l,data:days.map(d=>D.daily[d][k]),backgroundColor:css(col)}))},
 options:{maintainAspectRatio:false,scales:{x:{stacked:true},y:{stacked:true,ticks:{callback:tok}}},
  plugins:{tooltip:{callbacks:{label:c=>c.dataset.label+': '+tok(c.raw)}}}}});
new Chart(document.getElementById('costtype'),{type:'doughnut',
 data:{labels:kinds.map(k=>k[1]),datasets:[{data:kinds.map(([k])=>D.cost_by_kind[k]),
  backgroundColor:kinds.map(k=>css(k[2])),borderColor:css('--card')}]},
 options:{maintainAspectRatio:false,plugins:{tooltip:{callbacks:{label:c=>c.label+': '+usd(c.raw)}}}}});
const models=Object.keys(D.models);
new Chart(document.getElementById('models'),{type:'bar',
 data:{labels:models,datasets:[
  {label:'USD',data:models.map(m=>D.models[m].cost),backgroundColor:css('--usd'),xAxisID:'x'},
  {label:'Tokens',data:models.map(m=>D.models[m].total),backgroundColor:css('--tok'),xAxisID:'x1'}]},
 options:{indexAxis:'y',maintainAspectRatio:false,
  scales:{x:{position:'bottom',ticks:{callback:usd}},x1:{position:'top',grid:{drawOnChartArea:false},ticks:{callback:tok}}},
  plugins:{tooltip:{callbacks:{label:c=>c.dataset.label+': '+(c.dataset.xAxisID==='x'?usd(c.raw):tok(c.raw))}}}}});
new Chart(document.getElementById('scatter'),{type:'scatter',
 data:{datasets:[{label:'Session',data:D.sessions.map(s=>({x:s.total,y:s.cost,name:s.name})),
  backgroundColor:css('--usd'),pointRadius:5}]},
 options:{maintainAspectRatio:false,scales:{x:{beginAtZero:true,title:{display:true,text:'Tokens'},ticks:{callback:tok}},
  y:{beginAtZero:true,title:{display:true,text:'USD'},ticks:{callback:usd}}},
  plugins:{legend:{display:false},tooltip:{callbacks:{label:c=>`${c.raw.name}: ${tok(c.raw.x)} · ${usd(c.raw.y)}`}}}}});
function table(id,rows,label){
  const h=`<tr><th>${label}</th><th>Calls</th><th>Input</th><th>Output</th><th>Cache W</th><th>Cache R</th><th>Total</th><th>USD</th><th>$/1M</th></tr>`;
  document.getElementById(id).innerHTML=h+Object.entries(rows).map(([k,r])=>
   `<tr><td>${k}</td><td>${r.n}</td><td>${tok(r.input)}</td><td>${tok(r.output)}</td><td>${tok(r.cache_write)}</td>
   <td>${tok(r.cache_read)}</td><td>${tok(r.total)}</td><td>${usd(r.cost)}</td><td>${(r.total?r.cost/r.total*1e6:0).toFixed(2)}</td></tr>`).join('');
}
table('mtable',D.models,'Model'); table('dtable',Object.fromEntries(Object.entries(D.daily).reverse()),'Day');
</script></body></html>
"""


def jsonable(groups):
    return {k: {kk: (sorted(v) if isinstance(v, set) else v) for kk, v in r.items()}
            for k, r in groups.items()}


def build_payload(entries, table):
    daily, monthly = group(entries, "day"), group(entries, "month")
    models = dict(sorted(group(entries, "model").items(), key=lambda kv: -kv[1]["cost"]))
    sessions = group(entries, "session")
    sess_proj = {e["session"]: e["project"] for e in entries}
    cost_by_kind = {k: 0.0 for k in TOKEN_KINDS}
    savings = 0.0
    for e in entries:
        p = price_for(e["model"], table)
        if not p:
            continue
        cost_by_kind["input"] += e["input"] * p["in"] / 1e6
        cost_by_kind["output"] += e["output"] * p["out"] / 1e6
        cost_by_kind["cache_read"] += e["cache_read"] * p["cr"] / 1e6
        cost_by_kind["cache_write"] += ((e["cache_write"] - e["cw1h"]) * p["cw5"]
                                        + e["cw1h"] * p["cw1h"]) / 1e6
        savings += e["cache_read"] * (p["in"] - p["cr"]) / 1e6
    totals = {k: sum(e[k] for e in entries) for k in (*TOKEN_KINDS, "cost")}
    totals["total"] = sum(totals[k] for k in TOKEN_KINDS)
    return {
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "range": [entries[0]["day"], entries[-1]["day"]] if entries else ["-", "-"],
        "count": len(entries), "totals": totals, "cache_savings": savings,
        "cost_by_kind": cost_by_kind,
        "daily": jsonable(daily), "monthly": jsonable(monthly), "models": jsonable(models),
        "sessions": [{"name": f"{sess_proj.get(s, '')} · {s[:8]}", "total": r["total"],
                      "cost": r["cost"]} for s, r in sessions.items()],
    }


# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(description="Read Claude Code usage and compare tokens vs USD.")
    ap.add_argument("view", nargs="?", default="daily",
                    choices=["daily", "monthly", "model", "session", "project", "html", "json"],
                    help="report to show (default: daily)")
    ap.add_argument("-s", "--since", help="start date YYYY-MM-DD or YYYYMMDD")
    ap.add_argument("-u", "--until", help="end date YYYY-MM-DD or YYYYMMDD")
    ap.add_argument("-d", "--dir", action="append", default=[], help="extra projects dir to scan")
    ap.add_argument("-o", "--out", default="claude-usage.html", help="HTML output path")
    ap.add_argument("--open", action="store_true", help="open the HTML report in a browser")
    ap.add_argument("--prices", help="JSON file overriding/adding model prices")
    ap.add_argument("--utc", action="store_true", help="group days in UTC instead of local time")
    ap.add_argument("-w", "--width", type=int, default=28, help="bar width in terminal charts")
    a = ap.parse_args(argv)

    norm = lambda d: d and (f"{d[:4]}-{d[4:6]}-{d[6:]}" if len(d) == 8 and d.isdigit() else d)
    table = dict(PRICES)
    if a.prices:
        with open(a.prices) as fh:
            table.update(json.load(fh))

    dirs = log_dirs(a.dir)
    if not dirs:
        sys.exit("No Claude Code log directory found (~/.claude/projects). Use --dir.")
    entries, unknown = load_entries(dirs, table, norm(a.since), norm(a.until), not a.utc)
    if unknown:
        print(c(f"warning: no price for {', '.join(sorted(unknown))} (counted as $0; use --prices)", "33"),
              file=sys.stderr)

    if a.view == "json":
        json.dump(build_payload(entries, table), sys.stdout, indent=2, default=str)
        print()
    elif a.view == "html":
        payload = build_payload(entries, table)
        with open(a.out, "w", encoding="utf-8") as fh:
            fh.write(HTML.replace("__DATA__", json.dumps(payload, default=str)))
        print(f"Wrote {os.path.abspath(a.out)}  ({len(entries)} calls, ${payload['totals']['cost']:,.2f})")
        if a.open:
            webbrowser.open("file://" + os.path.abspath(a.out))
    else:
        field, label = {"daily": ("day", "Date"), "monthly": ("month", "Month"),
                        "model": ("model", "Model"), "session": ("session", "Session"),
                        "project": ("project", "Project")}[a.view]
        groups = group(entries, field)
        if a.view in ("model", "session", "project"):
            groups = dict(sorted(groups.items(), key=lambda kv: -kv[1]["cost"]))
        if a.view == "session":
            groups = {k[:8]: v for k, v in groups.items()}
        print_table(f"Claude usage by {a.view}", groups, label, a.width)


if __name__ == "__main__":
    main()
