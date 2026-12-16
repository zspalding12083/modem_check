#!/usr/bin/env python3
"""Local dashboard: serves a freshly built report on every page load.

  python3 dashboard.py [--port 8520] [--bind 127.0.0.1]

  /                       report (query: range=24h|7d|30d|all, or since=...&until=...)
  /pdf?<same query>       same report as a PDF download
  /settings               auto-reboot on/off and alert email (POST saves; POST /settings/test-email sends a test)
"""
import argparse
import datetime as dt
import html
import os
import re
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlparse

from modem_check import (AUTOREBOOT_MODES, DEFAULT_CONFIG, HERE, apply_settings, load_config, open_db,
                         save_setting, send_alert)
from report import build_html, load, resolve_range, write_pdf

PRESETS = [("24h", "Last 24 h", dt.timedelta(hours=24)), ("7d", "Last 7 days", dt.timedelta(days=7)),
           ("30d", "Last 30 days", dt.timedelta(days=30)), ("all", "All data", None)]
LOCK = threading.Lock()  # matplotlib isn't thread-safe; build one report at a time

NAV_CSS = """
<style>
.dash-nav { display:flex; flex-wrap:wrap; gap:8px; align-items:center; padding:10px 0 14px;
            border-bottom:1px solid var(--grid); font-size:13px; }
.dash-nav a, .dash-nav button { color:var(--ink); text-decoration:none; border:1px solid var(--grid);
            background:#fff; border-radius:6px; padding:4px 10px; font:inherit; cursor:pointer; }
.dash-nav a.on { background:var(--ink); color:#fff; border-color:var(--ink); }
.dash-nav form { display:flex; gap:6px; align-items:center; margin-left:auto; flex-wrap:wrap; }
.dash-nav input { font:inherit; padding:3px 6px; border:1px solid var(--grid); border-radius:6px; }
@media print { .dash-nav { display:none; } }
</style>
"""


def nav(query, active):
    links = "".join(f'<a class="{"on" if key == active else ""}" href="/?range={key}">{label}</a>'
                    for key, label, _ in PRESETS)
    since = html.escape(query.get("since", ""))
    until = html.escape(query.get("until", ""))
    pdf_q = urlencode({k: v for k, v in query.items() if v})
    return (f'<nav class="dash-nav">{links}<a href="/pdf?{pdf_q}">Download PDF</a><a href="/settings">Settings</a>'
            f'<form method="get" action="/"><label>From <input type="date" name="since" value="{since}"></label>'
            f'<label>to <input type="date" name="until" value="{until}"></label><button>Show</button></form></nav>')


EMAIL_RE = re.compile(r"^[^@\s,;<>]+@[^@\s,;<>]+\.[^@\s,;<>]+$")
MODE_TEXT = {"off": "Off: never reboot the modem",
             "dry-run": "Dry run: email and log what it would do, but don't reboot",
             "on": "On: reboot the modem when it is stuck"}

SETTINGS_PAGE = """<!DOCTYPE html><html><head><meta charset="utf-8"><title>modem_check settings</title>
<meta name="viewport" content="width=device-width, initial-scale=1">
<style>
body {{ font: 14px/1.45 system-ui, sans-serif; color:#1d2330; max-width: 760px; margin: 24px auto; padding: 0 16px; }}
h1 {{ font-size: 20px; }} h2 {{ font-size: 16px; margin-top: 28px; }}
fieldset {{ border:1px solid #d6dae1; border-radius:8px; padding:12px 16px; margin: 0 0 14px; }}
label {{ display:block; margin: 6px 0; }}
input[type=email], input[type=text] {{ font: inherit; padding: 5px 8px; width: 100%; max-width: 380px;
  border:1px solid #c3c8d1; border-radius:6px; }}
button {{ font: inherit; padding: 6px 14px; border-radius: 6px; border:1px solid #1d2330; background:#1d2330;
  color:#fff; cursor:pointer; }}
button.secondary {{ background:#fff; color:#1d2330; }}
.msg {{ padding: 8px 12px; border-radius: 6px; margin: 12px 0; }}
.ok {{ background:#e6f4ea; }} .err {{ background:#fde8e8; }}
.hint {{ color:#5b6472; font-size: 13px; }}
table {{ border-collapse: collapse; width: 100%; font-size: 13px; }}
td, th {{ text-align: left; padding: 4px 8px; border-bottom: 1px solid #e6e8ec; vertical-align: top; }}
a {{ color: inherit; }}
</style></head><body>
<p><a href="/">&larr; Back to the report</a></p>
<h1>Settings</h1>
{msg}
<form method="post" action="/settings">
<fieldset><legend>Automatic modem reboot</legend>
{modes}
<p class="hint">Reboots the modem when pings have got no replies for {stuck_min} minutes or more while the modem
itself still answers (whether its channels look locked or not), unless {check_ip} still answers, which means only
name lookups are failing. At most once every {interval} minutes and {per_day} times a day.</p>
</fieldset>
<fieldset><legend>Alert email</legend>
<label>Send alerts to <input type="email" name="email_to" value="{email_to}" placeholder="you@example.com"></label>
<label>From address (optional) <input type="text" name="email_from" value="{email_from}"
  placeholder="left empty, the Pi's mail system picks one"></label>
<p class="hint">Sent through this computer's own mail system ({sendmail}). Alerts written during an outage wait in
its queue and go out when the connection is back. Leave the address empty for no alerts.</p>
</fieldset>
<button>Save</button>
</form>
<form method="post" action="/settings/test-email" style="margin-top:12px">
<button class="secondary" {test_disabled}>Send test email</button>
<span class="hint">{test_hint}</span>
</form>
<h2>Recent reboot decisions</h2>{reboots}
<h2>Recent alert emails</h2>{alerts}
<p class="hint">Anyone on the home network who can open this dashboard can change these settings.</p>
</body></html>"""


def _table(rows, heads):
    if not rows:
        return '<p class="hint">None yet.</p>'
    th = "".join(f"<th>{h}</th>" for h in heads)
    trs = "".join("<tr>" + "".join(f"<td>{html.escape(str(c or ''))}</td>" for c in r) + "</tr>" for r in rows)
    return f"<table><tr>{th}</tr>{trs}</table>"


class Handler(BaseHTTPRequestHandler):
    cfg = None

    def _range(self, query):
        db = open_db(self.cfg)
        if query.get("since") or query.get("until"):
            active = None
            since, until = resolve_range(db, query.get("since") or None, query.get("until") or None)
        else:
            active = query.get("range", "24h")
            delta = next((d for k, _, d in PRESETS if k == active), PRESETS[0][2])
            since, until = resolve_range(db)
            if delta:
                since = max(since, until - delta)
        return db, since, until, active

    def do_GET(self):
        url = urlparse(self.path)
        query = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            if url.path == "/":
                with LOCK:
                    db, since, until, active = self._range(query)
                    page = build_html(self.cfg, load(db, since, until), since, until)
                page = page.replace("</head>", NAV_CSS + "</head>", 1)
                page = page.replace("<body>", "<body>\n" + nav(query, active), 1)
                self._send(200, "text/html; charset=utf-8", page.encode())
            elif url.path == "/settings":
                msg = {"saved": ("ok", "Settings saved."), "test-sent": ("ok", "Test email handed to the mail system. "
                       "Check the inbox (and spam folder) in a minute or two."),
                       "test-failed": ("err", "The test email could not be sent: " + query.get("why", "")),
                       "no-address": ("err", "Save an alert email address first."),
                       "bad-email": ("err", "That doesn't look like an email address; nothing was saved."),
                       "bad-request": ("err", "That request was refused (it didn't come from this page).")
                       }.get(query.get("msg"))
                self._send(200, "text/html; charset=utf-8", self._settings_page(msg).encode())
            elif url.path == "/pdf":
                tmp_root = HERE / "data" / "tmp"
                tmp_root.mkdir(parents=True, exist_ok=True)
                with LOCK, tempfile.TemporaryDirectory(dir=tmp_root) as tmp:
                    db, since, until, _ = self._range(query)
                    src = Path(tmp) / "report.html"
                    src.write_text(build_html(self.cfg, load(db, since, until), since, until))
                    pdf = src.with_suffix(".pdf")
                    write_pdf(src, pdf)
                    body = pdf.read_bytes()
                name = f"modem_report_{since:%Y%m%d_%H%M}_{until:%Y%m%d_%H%M}.pdf"
                self._send(200, "application/pdf", body, {"Content-Disposition": f'attachment; filename="{name}"'})
            else:
                self._send(404, "text/plain", b"not found")
        except Exception as exc:  # show the error rather than a blank page
            self._send(500, "text/plain; charset=utf-8", f"error building report: {exc!r}".encode())

    def _settings_page(self, msg):
        db = open_db(self.cfg)
        cfg = apply_settings(load_config(self.config_path), db)
        a, al = cfg["autoreboot"], cfg["alerts"]
        mode = a.get("mode", "off")
        modes = "".join(f'<label><input type="radio" name="mode" value="{m}"{" checked" if m == mode else ""}> '
                        f'{html.escape(MODE_TEXT[m])}</label>' for m in AUTOREBOOT_MODES)
        reboots = db.execute("SELECT ts, mode, reason, result FROM reboots ORDER BY id DESC LIMIT 10").fetchall()
        alerts = db.execute("SELECT ts, to_addr, subject, result FROM alerts ORDER BY id DESC LIMIT 10").fetchall()
        to = al.get("email_to", "")
        return SETTINGS_PAGE.format(
            msg=f'<div class="msg {msg[0]}">{html.escape(msg[1])}</div>' if msg else "",
            modes=modes, stuck_min=a["stuck_min"], interval=a["min_interval_min"], per_day=a["max_per_day"],
            check_ip=html.escape(a.get("check_ip", "") or "the check address"),
            email_to=html.escape(to), email_from=html.escape(al.get("email_from", "")),
            sendmail=html.escape(al.get("sendmail", "")),
            test_disabled="" if to else "disabled",
            test_hint=f"Sends a test message to {html.escape(to)}." if to else "Save an address first.",
            reboots=_table([tuple(r) for r in reboots], ["When", "Mode", "Why", "Result"]),
            alerts=_table([tuple(r) for r in alerts], ["When", "To", "Subject", "Result"]))

    def _same_origin(self):
        """Refuse form posts from other web sites (there's no login, so this is the only guard)."""
        host = self.headers.get("Host", "")
        src = self.headers.get("Origin") or self.headers.get("Referer") or ""
        return bool(host) and urlparse(src).netloc == host

    def _redirect(self, where):
        self.send_response(303)
        self.send_header("Location", where)
        self.send_header("Content-Length", "0")
        self.end_headers()

    def do_POST(self):
        url = urlparse(self.path)
        try:
            n = min(int(self.headers.get("Content-Length") or 0), 10000)
            form = {k: v[-1].strip() for k, v in parse_qs(self.rfile.read(n).decode(errors="replace")).items()}
            if url.path not in ("/settings", "/settings/test-email"):
                return self._send(404, "text/plain", b"not found")
            if not self._same_origin():
                return self._redirect("/settings?msg=bad-request")
            db = open_db(self.cfg)
            if url.path == "/settings":
                to, frm = form.get("email_to", ""), form.get("email_from", "")
                if (to and not EMAIL_RE.match(to)) or (frm and not EMAIL_RE.match(frm)):
                    return self._redirect("/settings?msg=bad-email")
                if form.get("mode") in AUTOREBOOT_MODES:
                    save_setting(db, "autoreboot", "mode", form["mode"])
                save_setting(db, "alerts", "email_to", to)
                save_setting(db, "alerts", "email_from", frm)
                return self._redirect("/settings?msg=saved")
            cfg = apply_settings(load_config(self.config_path), db)
            mode = cfg["autoreboot"]["mode"]
            r = send_alert(cfg, db, "Test email", "This is a test from the modem_check dashboard. If you can read "
                           f"this, alerts work.\n\nAuto-reboot is currently: {MODE_TEXT.get(mode, mode)}.", force=True)
            if r == "sent":
                return self._redirect("/settings?msg=test-sent")
            if r == "no address":
                return self._redirect("/settings?msg=no-address")
            return self._redirect("/settings?" + urlencode({"msg": "test-failed", "why": r}))
        except Exception as exc:
            self._send(500, "text/plain; charset=utf-8", f"error: {exc!r}".encode())

    def _send(self, code, ctype, body, headers=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        sys.stderr.write(f"{self.address_string()} {fmt % args}\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default=os.environ.get("MODEM_CHECK_CONFIG", DEFAULT_CONFIG))
    ap.add_argument("--port", type=int, default=8520)
    ap.add_argument("--bind", default="127.0.0.1", help="use 0.0.0.0 to allow other devices on the LAN")
    args = ap.parse_args()
    Handler.cfg = load_config(args.config)
    Handler.config_path = args.config
    srv = ThreadingHTTPServer((args.bind, args.port), Handler)
    print(f"dashboard on http://{args.bind}:{args.port}/", flush=True)
    srv.serve_forever()


if __name__ == "__main__":
    main()
