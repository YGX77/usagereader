#!/usr/bin/env python3
"""usagereader - Claude usage dashboard: tokens vs USD.

Reads every Claude Code chat log on this machine (~/.claude/projects and the
Claude desktop app's data folders), plus any claude.ai data exports you
import, prices each API call in USD and serves a dark-mode dashboard with
filters, auto-refresh and graphs on http://127.0.0.1.

    usagereader              start the dashboard (default; what the .exe does)
    usagereader daily        terminal report (also: monthly, model, chat, project)
    usagereader html         write a standalone HTML report
    usagereader json         dump the aggregated data

Standard library only (Python 3.9+).
"""
from __future__ import annotations

import argparse
import glob
import io
import json
import os
import sys
import threading
import webbrowser
import zipfile
from collections import defaultdict
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

__version__ = "2.0.0"

BASE = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))

# ---------------------------------------------------------------------------
# Pricing: USD per 1M tokens.
#   in / out     base input and output
#   cr           cache read  (default 0.1 x input)
#   cw5 / cw1h   cache write 5-minute / 1-hour (default 1.25x / 2x input)
# Matched by longest prefix of the model id. Override with --prices file.json.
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
FAST_MULTIPLIER = 2.0                      # usage.speed == "fast"
DEFAULT_CHAT_MODEL = "claude-sonnet-5-5"   # used to price claude.ai imports
CHARS_PER_TOKEN = 4.0                      # token estimate for claude.ai imports


def price_for(model: str, table: dict):
    m = (model or "").lower()
    for p in ("us.anthropic.", "eu.anthropic.", "apac.anthropic.", "global.anthropic.", "anthropic."):
        if m.startswith(p):
            m = m[len(p):]
    best = None
    for key in table:
        if m.startswith(key) and (best is None or len(key) > len(best)):
            best = key
    if best is None:
        return None
    p = dict(table[best])
    p.setdefault("cr", p["in"] * 0.1)
    p.setdefault("cw5", p["in"] * 1.25)
    p.setdefault("cw1h", p["in"] * 2.0)
    return p


# ---------------------------------------------------------------------------
# Locations
# ---------------------------------------------------------------------------
def data_dir() -> str:
    appdata = os.environ.get("APPDATA")
    d = os.path.join(appdata, "usagereader") if appdata else os.path.join(os.path.expanduser("~"), ".usagereader")
    os.makedirs(os.path.join(d, "imports"), exist_ok=True)
    return d


def imports_dir() -> str:
    return os.path.join(data_dir(), "imports")


def code_roots(extra=()) -> list:
    home = os.path.expanduser("~")
    cands = list(extra)
    for d in filter(None, (os.environ.get("CLAUDE_CONFIG_DIR") or "").split(",")):
        cands.append(os.path.join(d, "projects"))
    cands += [os.path.join(home, ".claude", "projects"),
              os.path.join(home, ".config", "claude", "projects")]
    # Claude desktop app data folders (sessions it runs keep JSONL logs there too)
    for base in (os.environ.get("APPDATA"), os.environ.get("LOCALAPPDATA"),
                 os.path.join(home, "Library", "Application Support"),
                 os.path.join(home, ".config")):
        if base:
            for name in ("Claude", "Claude Code"):
                cands.append(os.path.join(base, name))
    out, seen = [], set()
    for d in cands:
        d = os.path.abspath(d)
        if os.path.isdir(d) and d not in seen:
            if any(d.startswith(s + os.sep) for s in seen):  # nested in a listed root
                continue
            seen.add(d)
            out.append(d)
    return out


# ---------------------------------------------------------------------------
# Parsing (cached per file by mtime+size so refreshes are cheap)
# ---------------------------------------------------------------------------
_cache: dict = {}
_lock = threading.Lock()


def _cached(path, parser):
    try:
        st = os.stat(path)
    except OSError:
        return None
    sig = (st.st_mtime_ns, st.st_size)
    hit = _cache.get(path)
    if hit and hit[0] == sig:
        return hit[1]
    try:
        res = parser(path)
    except Exception as e:  # a bad file must never break the dashboard
        print(f"warning: could not read {path}: {e}", file=sys.stderr)
        res = {"entries": [], "meta": {}, "source": "?"}
    _cache[path] = (sig, res)
    return res


def _text_of(content) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        for b in content:
            if isinstance(b, dict) and b.get("type") == "text" and b.get("text"):
                return b["text"]
    return ""


def parse_code_file(path):
    """One Claude Code JSONL transcript -> usage entries + per-session metadata."""
    stem = os.path.splitext(os.path.basename(path))[0]
    entries, meta = [], {}
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            if not ('"usage"' in line or '"user"' in line or "summary" in line or 'itle"' in line):
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            sid = rec.get("sessionId") or stem
            m = meta.setdefault(sid, {})
            if rec.get("cwd") and "cwd" not in m:
                m["cwd"] = rec["cwd"]
            for k in ("customTitle", "aiTitle"):
                if isinstance(rec.get(k), str) and rec[k].strip():
                    m["title"] = rec[k].strip()
            if rec.get("type") == "summary" and rec.get("summary"):
                m.setdefault("summary", rec["summary"])
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            if (rec.get("type") == "user" and "prompt" not in m and not rec.get("isMeta")
                    and not rec.get("isSidechain")):
                t = _text_of(msg.get("content")).strip()
                if t and not t.startswith("<") and not t.startswith("Caveat:"):
                    m["prompt"] = " ".join(t.split())[:140]
            usage = msg.get("usage")
            model = msg.get("model") or ""
            if not isinstance(usage, dict) or not model or model.startswith("<"):
                continue
            ts = rec.get("timestamp")
            if not ts:
                continue
            cw = usage.get("cache_creation_input_tokens", 0) or 0
            cc = usage.get("cache_creation") or {}
            cw1h = min(cc.get("ephemeral_1h_input_tokens", 0) or 0, cw)
            entries.append({
                "key": (msg.get("id"), rec.get("requestId")),
                "ts": ts, "model": model, "sid": sid,
                "in": usage.get("input_tokens", 0) or 0,
                "out": usage.get("output_tokens", 0) or 0,
                "cr": usage.get("cache_read_input_tokens", 0) or 0,
                "cw5": cw - cw1h, "cw1h": cw1h,
                "fast": usage.get("speed") == "fast",
            })
            m["first"] = min(m.get("first", ts), ts)
            m["last"] = max(m.get("last", ts), ts)
    return {"entries": entries, "meta": meta, "source": "Claude Code"}


def _load_export_json(path):
    if zipfile.is_zipfile(path):
        with zipfile.ZipFile(path) as z:
            names = [n for n in z.namelist() if n.lower().endswith("conversations.json")]
            if not names:
                raise ValueError("zip has no conversations.json")
            with z.open(names[0]) as fh:
                return json.load(io.TextIOWrapper(fh, encoding="utf-8"))
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def parse_claude_ai_export(path):
    """claude.ai data export (zip or conversations.json). The export has no token
    counts, so tokens are estimated (~4 chars/token) and every reply is counted as
    re-reading the whole conversation so far as input."""
    data = _load_export_json(path)
    if isinstance(data, dict):
        data = data.get("conversations") or [data]
    if not isinstance(data, list):
        raise ValueError("unexpected format")
    entries, meta = [], {}
    for conv in data:
        if not isinstance(conv, dict):
            continue
        sid = "cai-" + str(conv.get("uuid") or id(conv))
        msgs = sorted(conv.get("chat_messages") or [], key=lambda m: m.get("created_at") or "")
        ctx = 0
        m = meta.setdefault(sid, {"title": (conv.get("name") or "").strip() or "Untitled chat",
                                  "cwd": "claude.ai"})
        for i, msg in enumerate(msgs):
            parts = [msg.get("text") or ""]
            for b in msg.get("content") or []:
                if isinstance(b, dict):
                    if b.get("type") == "text" and b.get("text") and b["text"] not in parts:
                        parts.append(b["text"])
                    elif b.get("type") in ("tool_use", "tool_result"):
                        parts.append(json.dumps(b.get("input") or b.get("content") or ""))
            for a in msg.get("attachments") or []:
                if isinstance(a, dict):
                    parts.append(a.get("extracted_content") or "")
            toks = int(round(len("".join(parts)) / CHARS_PER_TOKEN))
            ts = msg.get("created_at") or conv.get("created_at")
            if msg.get("sender") == "assistant" and ts:
                entries.append({"key": ("cai", msg.get("uuid") or f"{sid}-{i}"), "ts": ts,
                                "model": None, "sid": sid, "in": ctx, "out": toks,
                                "cr": 0, "cw5": 0, "cw1h": 0, "fast": False})
                m["first"] = min(m.get("first", ts), ts)
                m["last"] = max(m.get("last", ts), ts)
            ctx += toks
    return {"entries": entries, "meta": meta, "source": "claude.ai"}


# ---------------------------------------------------------------------------
# Build the dataset the dashboard and reports use
# ---------------------------------------------------------------------------
def _local_day(ts: str, utc: bool) -> str:
    try:
        dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return ts[:10]
    if dt.tzinfo is None or utc:
        return dt.strftime("%Y-%m-%d")
    return dt.astimezone().strftime("%Y-%m-%d")


def build(extra_dirs=(), table=None, chat_model=None, utc=False) -> dict:
    table = table or PRICES
    chat_model = chat_model or DEFAULT_CHAT_MODEL
    files, seen_paths = [], set()
    roots = code_roots(extra_dirs)
    for r in roots:
        for p in glob.glob(os.path.join(r, "**", "*.jsonl"), recursive=True):
            rp = os.path.realpath(p)
            if rp not in seen_paths:
                seen_paths.add(rp)
                files.append((p, parse_code_file))
    imp = imports_dir()
    imported = sorted(f for f in os.listdir(imp) if f.lower().endswith((".zip", ".json")))
    for f in imported:
        files.append((os.path.join(imp, f), parse_claude_ai_export))

    with _lock:
        results = [r for r in (_cached(p, fn) for p, fn in files) if r]
        live = {p for p, _ in files}
        for p in list(_cache):
            if p not in live:
                del _cache[p]

    sessions: dict = {}
    seen, unknown = set(), set()
    agg = defaultdict(lambda: [0] * 10)  # calls,in,out,cw,cr,c_in,c_out,c_cw,c_cr,savings
    for res in results:
        for sid, m in res["meta"].items():
            s = sessions.setdefault(sid, {"source": res["source"]})
            for k, v in m.items():
                if k == "first":
                    s[k] = min(s.get(k, v), v)
                elif k == "last":
                    s[k] = max(s.get(k, v), v)
                elif k == "title" or k not in s:
                    s[k] = v
        for e in res["entries"]:
            if e["key"][0]:
                if e["key"] in seen:  # streamed chunks / resumed sessions repeat usage
                    continue
                seen.add(e["key"])
            model = e["model"] or chat_model
            p = price_for(model, table)
            if p is None:
                unknown.add(model)
                p = {"in": 0, "out": 0, "cr": 0, "cw5": 0, "cw1h": 0}
            mult = FAST_MULTIPLIER if e["fast"] else 1.0
            r = agg[(_local_day(e["ts"], utc), model, e["sid"])]
            r[0] += 1
            r[1] += e["in"]
            r[2] += e["out"]
            r[3] += e["cw5"] + e["cw1h"]
            r[4] += e["cr"]
            r[5] += e["in"] * p["in"] * mult / 1e6
            r[6] += e["out"] * p["out"] * mult / 1e6
            r[7] += (e["cw5"] * p["cw5"] + e["cw1h"] * p["cw1h"]) * mult / 1e6
            r[8] += e["cr"] * p["cr"] * mult / 1e6
            r[9] += e["cr"] * (p["in"] - p["cr"]) * mult / 1e6

    sids = sorted({k[2] for k in agg})
    index = {s: i for i, s in enumerate(sids)}
    sess_out = []
    for sid in sids:
        s = sessions.get(sid, {})
        cwd = s.get("cwd") or ""
        project = os.path.basename(cwd.rstrip("/\\")) or cwd or "unknown"
        title = s.get("title") or s.get("summary") or s.get("prompt") or f"Chat {sid[:8]}"
        sess_out.append({"id": sid, "title": title, "project": project,
                         "source": s.get("source", "Claude Code"),
                         "first": s.get("first", ""), "last": s.get("last", "")})
    # row: day, model, chat#, calls, in, out, cache_w, cache_r, $in, $out, $cw, $cr, $saved
    rows = [[day, model, index[sid], *(v if i < 5 else round(v, 6) for i, v in enumerate(vals))]
            for (day, model, sid), vals in sorted(agg.items())]
    return {
        "version": __version__,
        "generated": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "roots": roots, "files": len(files), "imports": imported,
        "imports_dir": imp, "chat_model": chat_model,
        "price_models": list(table.keys()), "unknown_models": sorted(unknown),
        "sessions": sess_out, "rows": rows,
    }


# ---------------------------------------------------------------------------
# Local web server
# ---------------------------------------------------------------------------
def read_resource(*parts) -> bytes:
    with open(os.path.join(BASE, *parts), "rb") as fh:
        return fh.read()


class App:
    def __init__(self, extra_dirs, table, utc):
        self.extra_dirs, self.table, self.utc = extra_dirs, table, utc
        self.settings_path = os.path.join(data_dir(), "settings.json")
        try:
            with open(self.settings_path) as fh:
                self.settings = json.load(fh)
        except (OSError, ValueError):
            self.settings = {}

    def save_settings(self):
        try:
            with open(self.settings_path, "w") as fh:
                json.dump(self.settings, fh)
        except OSError:
            pass

    def data(self):
        return build(self.extra_dirs, self.table, self.settings.get("chat_model"), self.utc)


def make_handler(app: App, port: int):
    allowed_hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}

    class H(BaseHTTPRequestHandler):
        server_version = "usagereader/" + __version__

        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype="application/json"):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, obj, code=200):
            self._send(code, json.dumps(obj, default=str).encode())

        def _host_ok(self):
            # only answer requests addressed to localhost (blocks DNS rebinding)
            if self.headers.get("Host") not in allowed_hosts:
                self._send(403, b"forbidden", "text/plain")
                return False
            return True

        def do_GET(self):
            if not self._host_ok():
                return
            u = urlparse(self.path)
            if u.path in ("/", "/index.html"):
                self._send(200, read_resource("dashboard.html"), "text/html; charset=utf-8")
            elif u.path == "/vendor/chart.umd.min.js":
                self._send(200, read_resource("vendor", "chart.umd.min.js"), "text/javascript")
            elif u.path == "/api/data":
                self._json(app.data())
            else:
                self._send(404, b"not found", "text/plain")

        def do_POST(self):
            # the custom header forces a CORS preflight we never approve,
            # so other websites can't post to this server
            if not self._host_ok():
                return
            if self.headers.get("X-Usagereader") != "1":
                return self._send(403, b"forbidden", "text/plain")
            u = urlparse(self.path)
            q = parse_qs(u.query)
            n = int(self.headers.get("Content-Length") or 0)
            body = self.rfile.read(n) if n else b""
            if u.path == "/api/import":
                name = os.path.basename(q.get("name", ["export.zip"])[0]) or "export.zip"
                if not name.lower().endswith((".zip", ".json")):
                    return self._json({"error": "Pick the .zip (or conversations.json) from your claude.ai export."}, 400)
                final = os.path.join(imports_dir(), name)
                tmp = final + ".part"
                with open(tmp, "wb") as fh:
                    fh.write(body)
                try:
                    res = parse_claude_ai_export(tmp)
                except Exception as e:
                    os.remove(tmp)
                    return self._json({"error": f"That file isn't a claude.ai export ({e})."}, 400)
                os.replace(tmp, final)
                self._json({"ok": True, "chats": len(res["meta"]), "replies": len(res["entries"])})
            elif u.path == "/api/import/delete":
                name = os.path.basename(q.get("name", [""])[0])
                p = os.path.join(imports_dir(), name)
                if name and os.path.isfile(p):
                    os.remove(p)
                self._json({"ok": True})
            elif u.path == "/api/settings":
                try:
                    s = json.loads(body or b"{}")
                except ValueError:
                    s = {}
                if isinstance(s, dict) and isinstance(s.get("chat_model"), str):
                    app.settings["chat_model"] = s["chat_model"]
                    app.save_settings()
                self._json({"ok": True})
            else:
                self._send(404, b"not found", "text/plain")

    return H


def serve(app: App, port: int, open_browser: bool):
    srv = None
    for p in range(port, port + 20):
        try:
            srv = ThreadingHTTPServer(("127.0.0.1", p), make_handler(app, p))
            port = p
            break
        except OSError:
            continue
    if srv is None:
        sys.exit(f"No free port between {port} and {port + 19}.")
    url = f"http://127.0.0.1:{port}/"
    print(f"Claude usage dashboard v{__version__} running at {url}")
    print("Keep this window open while you use it. Close it (or press Ctrl+C) to stop.")
    if open_browser:
        threading.Timer(0.4, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


# ---------------------------------------------------------------------------
# Terminal reports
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
    n = int(full)
    s = "█" * n
    frac = full - n
    if frac > 0.06 and n < width:
        s += "▏▎▍▌▋▊▉█"[min(int(frac * 8), 7)]
    return s


def terminal_report(d, view, width, since=None, until=None):
    sess = d["sessions"]
    keyf = {
        "daily": lambda r: r[0], "monthly": lambda r: r[0][:7], "model": lambda r: r[1],
        "chat": lambda r: sess[r[2]]["title"], "project": lambda r: sess[r[2]]["project"],
    }[view]
    g = defaultdict(lambda: [0] * 6)  # in,out,cw,cr,total,cost
    for r in d["rows"]:
        if (since and r[0] < since) or (until and r[0] > until):
            continue
        x = g[keyf(r)]
        x[0] += r[4]; x[1] += r[5]; x[2] += r[6]; x[3] += r[7]
        x[4] += r[4] + r[5] + r[6] + r[7]
        x[5] += r[8] + r[9] + r[10] + r[11]
    if not g:
        print("No usage found.")
        return
    items = sorted(g.items()) if view in ("daily", "monthly") else sorted(g.items(), key=lambda kv: -kv[1][5])
    label = {"daily": "Date", "monthly": "Month", "model": "Model", "chat": "Chat", "project": "Project"}[view]
    lw = min(max(len(label), *(len(str(k)) for k, _ in items)), 40)
    print()
    print(c(f" Claude usage by {view} ", "1;7"))
    print(c(f"{label:<{lw}}  {'Input':>8} {'Output':>8} {'CacheW':>8} {'CacheR':>8} {'Total':>9} {'USD':>10}  {'$/1M':>6}", "1"))
    tot = [0] * 6
    for k, x in items:
        tot = [a + b for a, b in zip(tot, x)]
        pm = x[5] / x[4] * 1e6 if x[4] else 0
        print(f"{str(k)[:lw]:<{lw}}  {fmt_tok(x[0]):>8} {fmt_tok(x[1]):>8} {fmt_tok(x[2]):>8} "
              f"{fmt_tok(x[3]):>8} {fmt_tok(x[4]):>9} {c(('$' + format(x[5], ',.2f')).rjust(10), '32')}  {pm:>6.2f}")
    pm = tot[5] / tot[4] * 1e6 if tot[4] else 0
    print(c(f"{'TOTAL':<{lw}}  {fmt_tok(tot[0]):>8} {fmt_tok(tot[1]):>8} {fmt_tok(tot[2]):>8} "
            f"{fmt_tok(tot[3]):>8} {fmt_tok(tot[4]):>9} {('$' + format(tot[5], ',.2f')):>10}  {pm:>6.2f}", "1"))
    maxc = max(x[5] for _, x in items) or 1
    maxt = max(x[4] for _, x in items) or 1
    print()
    print(c(f"{'':<{lw}}  {'USD':<{width + 12}}Tokens", "1"))
    for k, x in items:
        print(f"{str(k)[:lw]:<{lw}}  {c(bar(x[5], maxc, width).ljust(width), '32')} {('$' + format(x[5], ',.2f')):>10}  "
              f"{c(bar(x[4], maxt, width).ljust(width), '36')} {fmt_tok(x[4]):>8}")


def write_static_html(d, out):
    html = read_resource("dashboard.html").decode()
    chart = read_resource("vendor", "chart.umd.min.js").decode()
    html = html.replace('<script src="vendor/chart.umd.min.js"></script>',
                        "<script>" + chart.replace("</script", "<\\/script") + "</script>")
    payload = json.dumps(d, default=str).replace("</", "<\\/")
    html = html.replace("/*__STATIC_DATA__*/", f"window.__STATIC__ = {payload};")
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(html)


# ---------------------------------------------------------------------------
def main(argv=None):
    ap = argparse.ArgumentParser(prog="usagereader",
                                 description="Claude usage dashboard: tokens vs USD.")
    ap.add_argument("view", nargs="?", default="serve",
                    choices=["serve", "daily", "monthly", "model", "chat", "project", "html", "json"],
                    help="serve = dashboard (default); others print reports")
    ap.add_argument("-s", "--since", help="start date YYYY-MM-DD (terminal reports)")
    ap.add_argument("-u", "--until", help="end date YYYY-MM-DD (terminal reports)")
    ap.add_argument("-d", "--dir", action="append", default=[], help="extra folder of Claude Code logs")
    ap.add_argument("-p", "--port", type=int, default=8765, help="dashboard port (default 8765)")
    ap.add_argument("--no-browser", action="store_true", help="don't open the browser")
    ap.add_argument("-o", "--out", default="claude-usage.html", help="output path for 'html'")
    ap.add_argument("--import", dest="imp", metavar="FILE", help="import a claude.ai export (.zip/.json)")
    ap.add_argument("--chat-model", help=f"model used to price claude.ai chats (default {DEFAULT_CHAT_MODEL})")
    ap.add_argument("--prices", help="JSON file overriding/adding model prices")
    ap.add_argument("--utc", action="store_true", help="group days in UTC instead of local time")
    ap.add_argument("-w", "--width", type=int, default=28, help="bar width in terminal charts")
    ap.add_argument("--version", action="version", version=f"usagereader {__version__}")
    a = ap.parse_args(argv)

    norm = lambda s: s and (f"{s[:4]}-{s[4:6]}-{s[6:]}" if len(s) == 8 and s.isdigit() else s)
    table = dict(PRICES)
    if a.prices:
        with open(a.prices) as fh:
            table.update(json.load(fh))
    if a.imp:
        res = parse_claude_ai_export(a.imp)  # validate first
        dest = os.path.join(imports_dir(), os.path.basename(a.imp))
        with open(a.imp, "rb") as src, open(dest, "wb") as dst:
            dst.write(src.read())
        print(f"Imported {len(res['meta'])} claude.ai chats -> {dest}")

    app = App(a.dir, table, a.utc)
    if a.chat_model:
        app.settings["chat_model"] = a.chat_model

    if a.view == "serve":
        serve(app, a.port, not a.no_browser)
        return
    d = app.data()
    if d["unknown_models"]:
        print(c(f"warning: no price for {', '.join(d['unknown_models'])} (counted as $0; use --prices)", "33"),
              file=sys.stderr)
    if a.view == "json":
        json.dump(d, sys.stdout, indent=1, default=str)
        print()
    elif a.view == "html":
        write_static_html(d, a.out)
        print(f"Wrote {os.path.abspath(a.out)}")
    else:
        terminal_report(d, a.view, a.width, norm(a.since), norm(a.until))


if __name__ == "__main__":
    main()
