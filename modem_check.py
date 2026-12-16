#!/usr/bin/env python3
"""Collect evidence of cable-modem / upload problems (ARRIS SB8200, CBN web UI).

Commands:
  poll                 log in to the modem, record status/channels/event log, run ping + speed test
  ping                 ping test only; starts a full poll if it sees loss or high latency
  note TEXT [--at T]   add a manual timeline note (e.g. "Tech visit")
  report [--since D] [--until D] [-o FILE] [--pdf]   write an HTML (and PDF) report
  check                log in and print a short status summary (no DB writes)
  reboot [--yes]       reboot the modem now (asks first unless --yes)
"""
import argparse
import base64
import configparser
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import re
import socket
import sqlite3
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_CONFIG = HERE / "config.ini"

DEFAULTS = {
    # cert_sha256: optional pin for the modem's self-signed certificate (see `check`); empty = not checked
    "modem": {"host": "192.168.100.1", "username": "admin", "password": "", "interface": "", "cert_sha256": ""},
    "tests": {
        "ping_targets": "google.com",
        "ping_count": "10",
        "download_bytes": "100000000",
        "upload_bytes": "25000000",
        "speedtest_timeout": "30",
        "upload_outage_mbps": "1.0",
        # `ping` command: start a full poll when a ping test loses packets or averages above this,
        # unless a full poll already ran within trigger_cooldown_min. When the ping test gets no replies at all,
        # the shorter outage_cooldown_min applies, so every 5-minute ping during an outage takes modem readings
        # (and can lead to an automatic reboot).
        "ping_trigger_ms": "100",
        # Report: a ping test losing at least this % of packets counts toward an outage.
        "ping_outage_loss_pct": "50",
        "trigger_cooldown_min": "10",
        "outage_cooldown_min": "4",
    },
    # Reference ranges used to flag readings in the report's outage snapshots (commonly published
    # guidance for DOCSIS 3.0/3.1 cable modems; adjust if your ISP gives you different numbers).
    "ranges": {
        "ds_power_min": "-15", "ds_power_max": "15",   # dBmV, downstream receive power
        "ds_snr_min": "33",                            # dB, SC-QAM 256-QAM SNR
        "us_power_min": "35", "us_power_max": "51",    # dBmV, upstream transmit power
        "power_change_db": "2",                        # report power changes at least this big
        "snr_drop_db": "4",                            # report SNR/MER drops at least this big (SB8200 reports SNR in ~3 dB steps)
    },
    "storage": {"db": "data/modem.db", "reports": "reports"},
    # Reboot the modem when it is stuck: for at least stuck_min minutes, every ping test got no replies (or every
    # upstream channel was unlocked), while the modem itself still answers. Not when check_ip answers (then only
    # name lookups are failing). mode: off | dry-run (log what it would do) | on.
    "autoreboot": {"mode": "off", "stuck_min": "10", "min_interval_min": "120", "max_per_day": "3",
                   "check_ip": "1.1.1.1"},
    # Email alerts, handed to the local mail system (Postfix's sendmail), which queues them while the
    # line is down. email_to empty = no alerts.
    "alerts": {"email_to": "", "email_from": "", "sendmail": "/usr/sbin/sendmail", "repeat_hours": "6"},
}

# Settings the dashboard can change. They are stored in the database and override config.ini.
DB_SETTINGS = {("autoreboot", "mode"), ("alerts", "email_to"), ("alerts", "email_from")}
AUTOREBOOT_MODES = ("off", "dry-run", "on")

# getter.xml function codes used by the SB8200 (firmware AC01.01.008_122722_8200.03.07.733) web UI
FUN_GLOBAL, FUN_US_OFDMA, FUN_DS_OFDM, FUN_DS_QAM, FUN_US_QAM, FUN_EVENTLOG, FUN_DS_CODEWORDS = 1, 6, 9, 10, 11, 13, 19
FUN_LOGIN, FUN_LOGOUT = 15, 16
# setter.xml fun 8 is the Reboot button on Cmconfiguration.html. Fun 7, next to it, is "Restore factory
# defaults": never send it.
FUN_REBOOT = 8


def load_config(path):
    cfg = configparser.ConfigParser()
    cfg.read_dict(DEFAULTS)
    if not cfg.read(path):
        sys.exit(f"config file not found: {path}")
    if os.environ.get("MODEM_PASSWORD"):
        cfg["modem"]["password"] = os.environ["MODEM_PASSWORD"]
    return cfg


def now_local():
    return dt.datetime.now().astimezone().replace(microsecond=0)


# ---------------------------------------------------------------------------
# Modem client
# ---------------------------------------------------------------------------

class Modem:
    def __init__(self, host, username, password, interface="", cert_sha256=""):
        import requests
        import urllib3
        from requests.adapters import HTTPAdapter

        urllib3.disable_warnings()

        class BoundAdapter(HTTPAdapter):
            def init_poolmanager(self, *a, **k):
                if interface:
                    k["socket_options"] = [(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, interface.encode())]
                if cert_sha256:
                    # The certificate can't be verified against a CA, but it can be pinned: urllib3 refuses
                    # the connection (before any password is sent) if the fingerprint doesn't match.
                    k["assert_fingerprint"] = cert_sha256.replace(":", "").lower()
                super().init_poolmanager(*a, **k)

        self.base = f"https://{host}"
        self.host = host
        self.username, self.password = username, password
        self.s = requests.Session()
        self.s.verify = False  # modem uses a self-signed certificate; set cert_sha256 to pin it
        # The modem's web server drops requests that don't look like the browser UI's XHRs.
        self.s.headers.update({
            "Connection": "close",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": self.base + "/common_page/login.html",
            "Origin": self.base,
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) Gecko/20100101 Firefox/130.0",
        })
        adapter = BoundAdapter()
        self.s.mount("https://", adapter)
        self.s.mount("http://", adapter)
        self.hw_model = None
        self.interface = interface

    def cert_fingerprint(self):
        """SHA-256 fingerprint of the certificate the modem presents (for the cert_sha256 setting)."""
        import ssl
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(15)
        if self.interface:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, self.interface.encode())
        sock.connect((self.host, 443))
        with ctx.wrap_socket(sock) as tls:
            der = tls.getpeercert(binary_form=True)
        return ":".join(f"{b:02x}" for b in hashlib.sha256(der).digest())

    def _token(self):
        return self.s.cookies.get("sessionToken", domain=self.host) or self.s.cookies.get("sessionToken")

    def _encrypt(self, text):
        """Port of CBN_Encrypt() from js/encrypt_cryptoJS.js."""
        from cryptography.hazmat.primitives import padding
        from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

        tok = self._token().encode()
        key, iv = hashlib.sha256(tok).digest(), hashlib.md5(tok).digest()
        padder = padding.PKCS7(128).padder()
        data = padder.update(text.encode()) + padder.finalize()
        enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
        ct = enc.update(data) + enc.finalize()
        return base64.b64encode(f"HS:{self.hw_model}:{ct.hex()}".encode()).decode()

    def get(self, fun):
        r = self.s.post(self.base + "/xml/getter.xml", data={"token": self._token(), "fun": fun}, timeout=30)
        r.raise_for_status()
        return r.text

    def login(self):
        self.s.get(self.base + "/", timeout=30)  # sets sessionToken cookie
        g = self.get(FUN_GLOBAL)
        self.hw_model = ET.fromstring(g).findtext("HwModel")
        r = self.s.post(self.base + "/xml/setter.xml", timeout=30, data={
            "token": self._token(), "fun": FUN_LOGIN,
            "Username": self._encrypt(self.username), "Password": self._encrypt(self.password),
        })
        if "successful" not in r.text:
            raise RuntimeError(f"modem login failed: {r.text[:200]!r}")
        self.s.cookies.set("SID", r.text.split("SID=")[1].strip(), domain=self.host, path="/")

    def logout(self):
        try:
            self.s.post(self.base + "/xml/setter.xml", data={"token": self._token(), "fun": FUN_LOGOUT}, timeout=15)
        except Exception:
            pass

    def reboot(self):
        """Log in and press Reboot. The modem drops off the network for a few minutes."""
        assert FUN_REBOOT == 8  # 7 would be a factory reset
        self.login()
        r = self.s.post(self.base + "/xml/setter.xml", data={"token": self._token(), "fun": FUN_REBOOT}, timeout=30)
        r.raise_for_status()
        return r.text.strip()

    def fetch_all(self):
        """Returns {fun: xml_text} for every page we record."""
        self.login()
        try:
            return {f: self.get(f) for f in (FUN_GLOBAL, FUN_DS_QAM, FUN_DS_CODEWORDS, FUN_DS_OFDM,
                                              FUN_US_QAM, FUN_US_OFDMA, FUN_EVENTLOG)}
        finally:
            self.logout()


# ---------------------------------------------------------------------------
# Parsers (written against tests/fixtures/*.xml)
# ---------------------------------------------------------------------------

def _num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def _int(s):
    try:
        return int(s)
    except (TypeError, ValueError):
        return None


def parse_uptime(s):
    """'0day(s)3h:44m:40s' -> seconds"""
    m = re.match(r"\s*(\d+)\s*day\(s\)\s*(\d+)h:(\d+)m:(\d+)s", s or "")
    if not m:
        return None
    d, h, mi, se = map(int, m.groups())
    return ((d * 24 + h) * 60 + mi) * 60 + se


def parse_global(xml):
    root = ET.fromstring(xml)
    t = {c.tag: (c.text or "").strip() for c in root}
    modem_time = None
    if t.get("CurrentTime"):
        try:
            modem_time = dt.datetime.strptime(" ".join(t["CurrentTime"].split()), "%a %b %d %H:%M:%S %Y")
        except ValueError:
            pass
    return {
        "modem_time_raw": t.get("CurrentTime"),
        "modem_time": modem_time,
        "uptime_raw": t.get("cm_system_uptime"),
        "uptime_s": parse_uptime(t.get("cm_system_uptime")),
        "cm_status": t.get("cm_status"),
        "cm_connected": t.get("cm_connected"),
        "network_access": t.get("cm_network_access"),
        "config_file": t.get("configuration_file"),
        "docsis_mode": t.get("cm_docsis_mode"),
        "sw_version": t.get("SwVersion"),
        "hw_model": t.get("HwModel"),
        "hw_version": t.get("cm_hardware_version"),
        "mac": t.get("cm_mac_addr"),
        "serial": t.get("cm_serial_number"),
    }


def parse_downstream(qam_xml, codeword_xml, ofdm_xml):
    cw = {}
    for sig in ET.fromstring(codeword_xml).iter("signal"):
        cw[_int(sig.findtext("dsid"))] = sig
    rows = []
    for d in ET.fromstring(qam_xml).iter("downstream"):
        chid = _int(d.findtext("chid"))
        c = cw.get(chid)
        rows.append({
            "kind": "SC-QAM", "chid": chid, "locked": d.findtext("IsLocked") == "1",
            "modulation": d.findtext("mod"), "freq_hz": _int(d.findtext("freq")),
            "power_dbmv": _num(d.findtext("pow")), "snr_db": _num(d.findtext("snr")),
            "unerrored": _int(c.findtext("unerrored")) if c is not None else None,
            "corrected": _int(c.findtext("correctable")) if c is not None else None,
            "uncorrectable": _int(c.findtext("uncorrectable")) if c is not None else None,
        })
    for d in ET.fromstring(ofdm_xml).iter("downstream"):
        rows.append({
            "kind": "OFDM", "chid": _int(d.findtext("dsid")), "locked": d.findtext("ofdmIsLocked") == "1",
            "modulation": d.findtext("ofdmModulation"), "freq_hz": _int(d.findtext("plcFrequency")),
            "power_dbmv": _num(d.findtext("PLCPower")), "snr_db": _num(d.findtext("DataScAvgMer")),
            "unerrored": None,
            "corrected": _int(d.findtext("ofdmCorrected")),
            "uncorrectable": _int(d.findtext("ofdmUncorrectable")),
        })
    return rows


def parse_upstream(qam_xml, ofdma_xml):
    rows = []
    for u in ET.fromstring(qam_xml).iter("upstream"):
        rows.append({
            "kind": u.findtext("channeltype") or "SC-QAM", "chid": _int(u.findtext("usid")),
            "locked": u.findtext("usLocked") == "1", "modulation": u.findtext("mod"),
            "freq_hz": _int(u.findtext("freq")), "width_hz": _int(u.findtext("bandwidth")),
            "power_dbmv": _num(u.findtext("power")),
        })
    for u in ET.fromstring(ofdma_xml).iter("upstream"):
        if u.findtext("ofdmaLocked") != "1":
            continue
        rows.append({
            "kind": "OFDMA", "chid": _int(u.findtext("usid")), "locked": True,
            "modulation": u.findtext("ofdmaModulation"),
            "freq_hz": int((_num(u.findtext("centerFreq")) or 0) * 1e6),
            "width_hz": int((_num(u.findtext("width")) or 0) * 1e6),
            "power_dbmv": _num(u.findtext("repPower1_6")),
        })
    return rows


def parse_eventlog(xml):
    rows = []
    for e in ET.fromstring(xml).iter("eventlog"):
        raw_time = (e.findtext("time") or "").strip()
        text = (e.findtext("text") or "").strip()
        try:
            t = dt.datetime.strptime(raw_time, "%d/%m/%Y %H:%M:%S")  # modem uses DD/MM/YYYY
        except ValueError:
            t = None
        rows.append({
            "time_raw": raw_time,
            "time": t if (t and t.year > 1970) else None,  # 31/12/1969 = before clock sync
            "priority": (e.findtext("prior") or "").strip(),
            "text": text,
        })
    return rows


def short_event_text(text):
    """Drop the ';CM-MAC=...;CMTS-MAC=...;CM-QOS=...;CM-VER=...;' suffix."""
    return re.split(r";\s*CM-MAC=", text)[0].strip().rstrip(";")


# ---------------------------------------------------------------------------
# Network tests
# ---------------------------------------------------------------------------

def run_ping(target, count, interface=""):
    cmd = ["ping", "-n", "-c", str(count), "-i", "0.5", "-W", "2"]
    if interface:
        cmd += ["-I", interface]
    cmd.append(target)
    res = {"target": target, "sent": count, "received": 0, "loss_pct": 100.0,
           "rtt_min": None, "rtt_avg": None, "rtt_max": None, "error": None}
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=count * 3 + 15)
        out = p.stdout + p.stderr
    except subprocess.TimeoutExpired:
        res["error"] = "ping timed out"
        return res
    m = re.search(r"(\d+) packets transmitted, (\d+) (?:packets )?received.*?([\d.]+)% packet loss", out)
    if m:
        res["sent"], res["received"], res["loss_pct"] = int(m[1]), int(m[2]), float(m[3])
    m = re.search(r"= ([\d.]+)/([\d.]+)/([\d.]+)/", out)
    if m:
        res["rtt_min"], res["rtt_avg"], res["rtt_max"] = map(float, m.groups())
    if p.returncode not in (0, 1) or not m and res["received"] == 0:
        res["error"] = out.strip().splitlines()[-1][:200] if out.strip() else f"exit {p.returncode}"
    return res


def _curl(args, timeout, interface="", stdin=None):
    cmd = ["curl", "-s", "-o", "/dev/null", "-m", str(timeout), "-w", "%{json}"]
    if interface:
        cmd += ["--interface", interface]
    try:
        p = subprocess.run(cmd + args, input=stdin, capture_output=True, timeout=timeout + 15)
    except subprocess.TimeoutExpired:
        # curl can hang past its own -m limit (seen while name lookups were failing during an outage);
        # report it like curl's own time-out instead of crashing the run.
        return 28, {"errormsg": f"no response within {timeout + 15} s (curl did not exit)"}
    try:
        info = json.loads(p.stdout.decode() or "{}")
    except json.JSONDecodeError:
        info = {}
    return p.returncode, info


def run_speedtest(cfg):
    """Download/upload test against speed.cloudflare.com using curl (time-capped)."""
    t = cfg["tests"]
    iface = cfg["modem"].get("interface", "")
    timeout = t.getint("speedtest_timeout")
    res = {"server": "speed.cloudflare.com", "down_mbps": None, "up_mbps": None,
           "latency_ms": None, "down_bytes": None, "up_bytes": None, "error": None}
    errors = []

    rc, info = _curl(["https://speed.cloudflare.com/__down?bytes=0"], 15, iface)
    if rc == 0 and info.get("time_starttransfer"):
        res["latency_ms"] = round((info["time_starttransfer"] - info.get("time_appconnect", 0)) * 1000, 1)

    # Cloudflare caps one download at ~25 MB, so fetch chunks until download_bytes or the time cap is reached.
    chunk = min(t.getint("download_bytes"), 25_000_000)
    got, spent = 0, 0.0
    while got < t.getint("download_bytes") and spent < timeout:
        rc, info = _curl([f"https://speed.cloudflare.com/__down?bytes={chunk}"],
                         max(5, int(timeout - spent)), iface)
        got += info.get("size_download") or 0
        spent += info.get("time_total") or 0
        if rc not in (0, 28) or info.get("http_code") not in (200, None):
            # 28 = hit the time cap; partial result is still a valid measurement
            errors.append(f"download: curl exit {rc} http {info.get('http_code')} {info.get('errormsg') or ''}".strip())
            break
        if rc == 28:
            break
    res["down_bytes"] = got
    res["down_mbps"] = round(got * 8 / spent / 1e6, 2) if spent and got else 0.0
    if not got and not errors:
        errors.append("download: no data received")

    payload = os.urandom(t.getint("upload_bytes"))
    rc, info = _curl(["-X", "POST", "-H", "Content-Type: application/octet-stream",
                      "--data-binary", "@-", "https://speed.cloudflare.com/__up"], timeout, iface, stdin=payload)
    up_bytes = info.get("size_upload") or 0
    elapsed = info.get("time_total") or 0
    res["up_bytes"] = up_bytes
    if info.get("speed_upload"):
        res["up_mbps"] = round(info["speed_upload"] * 8 / 1e6, 2)
    elif elapsed:
        res["up_mbps"] = round(up_bytes * 8 / elapsed / 1e6, 2)
    else:
        res["up_mbps"] = 0.0
    if rc not in (0, 28) or info.get("http_code") not in (200, None):
        errors.append(f"upload: curl exit {rc} http {info.get('http_code')} {info.get('errormsg') or ''}".strip())
    elif rc == 28 and up_bytes < t.getint("upload_bytes"):
        errors.append(f"upload: {up_bytes} of {t.getint('upload_bytes')} bytes sent before {timeout}s limit")

    res["error"] = "; ".join(errors) or None
    return res


# ---------------------------------------------------------------------------
# Storage
# ---------------------------------------------------------------------------

SCHEMA = """
CREATE TABLE IF NOT EXISTS polls (
    id INTEGER PRIMARY KEY, ts TEXT NOT NULL, ok INTEGER NOT NULL, error TEXT,
    modem_time_raw TEXT, modem_time TEXT, clock_offset_s INTEGER,
    uptime_raw TEXT, uptime_s INTEGER, cm_status TEXT, cm_connected TEXT, network_access TEXT,
    config_file TEXT, docsis_mode TEXT, sw_version TEXT, hw_model TEXT, hw_version TEXT, mac TEXT, serial TEXT
);
CREATE TABLE IF NOT EXISTS raw_xml (poll_id INTEGER, fun INTEGER, xml TEXT, PRIMARY KEY (poll_id, fun));
CREATE TABLE IF NOT EXISTS downstream (
    poll_id INTEGER, kind TEXT, chid INTEGER, locked INTEGER, modulation TEXT, freq_hz INTEGER,
    power_dbmv REAL, snr_db REAL, unerrored INTEGER, corrected INTEGER, uncorrectable INTEGER
);
CREATE TABLE IF NOT EXISTS upstream (
    poll_id INTEGER, kind TEXT, chid INTEGER, locked INTEGER, modulation TEXT, freq_hz INTEGER,
    width_hz INTEGER, power_dbmv REAL
);
CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY, time_raw TEXT, time TEXT, priority TEXT, text TEXT,
    first_seen_poll INTEGER, first_seen_ts TEXT, UNIQUE (time_raw, text)
);
CREATE TABLE IF NOT EXISTS pings (
    id INTEGER PRIMARY KEY, ts TEXT, target TEXT, sent INTEGER, received INTEGER, loss_pct REAL,
    rtt_min REAL, rtt_avg REAL, rtt_max REAL, error TEXT
);
CREATE TABLE IF NOT EXISTS speedtests (
    id INTEGER PRIMARY KEY, ts TEXT, server TEXT, down_mbps REAL, up_mbps REAL, latency_ms REAL,
    down_bytes INTEGER, up_bytes INTEGER, error TEXT
);
CREATE TABLE IF NOT EXISTS notes (id INTEGER PRIMARY KEY, ts TEXT, text TEXT, added TEXT);
CREATE TABLE IF NOT EXISTS reboots (id INTEGER PRIMARY KEY, ts TEXT, mode TEXT, reason TEXT, result TEXT);
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT, updated TEXT);
CREATE TABLE IF NOT EXISTS alerts (id INTEGER PRIMARY KEY, ts TEXT, to_addr TEXT, subject TEXT, result TEXT);
CREATE INDEX IF NOT EXISTS ds_poll ON downstream(poll_id);
CREATE INDEX IF NOT EXISTS us_poll ON upstream(poll_id);
"""


def open_db(cfg):
    path = Path(cfg["storage"]["db"])
    if not path.is_absolute():
        path = HERE / path
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.row_factory = sqlite3.Row
    db.executescript(SCHEMA)
    for table, col in (("polls", "trigger"), ("speedtests", "trigger"), ("pings", "source")):
        if col not in {r[1] for r in db.execute(f"PRAGMA table_info({table})")}:
            db.execute(f"ALTER TABLE {table} ADD COLUMN {col} TEXT")
    return db


@contextlib.contextmanager
def run_lock(cfg, wait_s=240):
    """One test run at a time: a ping during a speed test would measure the speed test, not the line."""
    path = Path(cfg["storage"]["db"])
    path = (path if path.is_absolute() else HERE / path).with_suffix(".lock")
    with open(path, "w") as f:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() > deadline:
                    raise TimeoutError("another run is still in progress")
                time.sleep(1)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def record_pings(cfg, db, source):
    """Ping every target; returns the result dicts."""
    out = []
    for target in cfg["tests"]["ping_targets"].split(","):
        target = target.strip()
        if not target:
            continue
        p = run_ping(target, cfg["tests"].getint("ping_count"), cfg["modem"].get("interface", ""))
        db.execute("INSERT INTO pings (ts, target, sent, received, loss_pct, rtt_min, rtt_avg, rtt_max, error, source)"
                   " VALUES (?,?,?,?,?,?,?,?,?,?)",
                   (_iso(now_local()), target, p["sent"], p["received"], p["loss_pct"],
                    p["rtt_min"], p["rtt_avg"], p["rtt_max"], p["error"], source))
        print(f"  ping {target}: {p['received']}/{p['sent']} received, avg {p['rtt_avg']} ms"
              + (f" ({p['error']})" if p["error"] else ""))
        out.append(p)
    db.commit()
    return out


def apply_settings(cfg, db):
    """Overlay the dashboard's saved settings (settings table) onto cfg."""
    for key, value in db.execute("SELECT key, value FROM settings"):
        section, _, name = key.partition(".")
        if (section, name) in DB_SETTINGS:
            cfg[section][name] = value
    return cfg


def save_setting(db, section, name, value):
    if (section, name) not in DB_SETTINGS:
        raise KeyError(f"{section}.{name} can't be set from the dashboard")
    db.execute("INSERT INTO settings (key, value, updated) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE"
               " SET value=excluded.value, updated=excluded.updated", (f"{section}.{name}", value, _iso(now_local())))
    db.commit()


def send_alert(cfg, db, subject, body, force=False):
    """Email an alert through the local sendmail. Never raises; returns what happened.
    The same subject is not re-sent within repeat_hours unless force=True."""
    a = cfg["alerts"]
    to = a.get("email_to", "").strip()
    if not to:
        return "no address"
    now = now_local()
    if not force:
        cutoff = _iso(now - dt.timedelta(hours=a.getfloat("repeat_hours")))
        if db.execute("SELECT 1 FROM alerts WHERE subject=? AND ts>=? AND result='sent'", (subject, cutoff)).fetchone():
            return "already sent"
    from email.message import EmailMessage
    msg = EmailMessage()
    msg["Subject"], msg["To"] = f"[modem_check] {subject}", to
    if a.get("email_from", "").strip():
        msg["From"] = a["email_from"].strip()
    msg.set_content(body + f"\n\n-- modem_check on {socket.gethostname()}, {now:%Y-%m-%d %H:%M %Z}\n")
    try:
        r = subprocess.run([a.get("sendmail") or "/usr/sbin/sendmail", "-t", "-oi"], input=msg.as_bytes(),
                           capture_output=True, timeout=60)
        result = "sent" if r.returncode == 0 else \
            f"failed: sendmail exit {r.returncode}: {r.stderr.decode(errors='replace').strip()}"[:300]
    except Exception as exc:
        result = f"failed: {type(exc).__name__}: {exc}"[:300]
    db.execute("INSERT INTO alerts (ts, to_addr, subject, result) VALUES (?,?,?,?)", (_iso(now), to, subject, result))
    db.commit()
    print(f"  alert email {result}: {subject}")
    return result


def _iso(t):
    return t.isoformat(sep=" ") if t else None


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------

def cmd_poll(cfg, args):
    with run_lock(cfg):
        _poll(cfg, args.no_tests, args.trigger)


def _poll(cfg, no_tests, trigger):
    db = open_db(cfg)
    m = cfg["modem"]
    ts = now_local()
    poll_id = None
    try:
        modem = Modem(m["host"], m["username"], m["password"], m.get("interface", ""), m.get("cert_sha256", ""))
        pages = modem.fetch_all()
        g = parse_global(pages[FUN_GLOBAL])
        offset = None
        if g["modem_time"]:
            offset = int((ts.replace(tzinfo=None) - g["modem_time"]).total_seconds())
        cur = db.execute(
            "INSERT INTO polls (ts, ok, trigger, modem_time_raw, modem_time, clock_offset_s, uptime_raw, uptime_s,"
            " cm_status, cm_connected, network_access, config_file, docsis_mode, sw_version, hw_model, hw_version,"
            " mac, serial) VALUES (?,1,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (_iso(ts), trigger, g["modem_time_raw"], _iso(g["modem_time"]), offset, g["uptime_raw"], g["uptime_s"],
             g["cm_status"], g["cm_connected"], g["network_access"], g["config_file"], g["docsis_mode"],
             g["sw_version"], g["hw_model"], g["hw_version"], g["mac"], g["serial"]))
        poll_id = cur.lastrowid
        db.executemany("INSERT INTO raw_xml VALUES (?,?,?)", [(poll_id, f, x) for f, x in pages.items()])
        for r in parse_downstream(pages[FUN_DS_QAM], pages[FUN_DS_CODEWORDS], pages[FUN_DS_OFDM]):
            db.execute("INSERT INTO downstream VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                       (poll_id, r["kind"], r["chid"], r["locked"], r["modulation"], r["freq_hz"],
                        r["power_dbmv"], r["snr_db"], r["unerrored"], r["corrected"], r["uncorrectable"]))
        for r in parse_upstream(pages[FUN_US_QAM], pages[FUN_US_OFDMA]):
            db.execute("INSERT INTO upstream VALUES (?,?,?,?,?,?,?,?)",
                       (poll_id, r["kind"], r["chid"], r["locked"], r["modulation"], r["freq_hz"],
                        r["width_hz"], r["power_dbmv"]))
        new_events = 0
        for e in parse_eventlog(pages[FUN_EVENTLOG]):
            cur = db.execute("INSERT OR IGNORE INTO events (time_raw, time, priority, text, first_seen_poll, first_seen_ts)"
                             " VALUES (?,?,?,?,?,?)",
                             (e["time_raw"], _iso(e["time"]), e["priority"], e["text"], poll_id, _iso(ts)))
            new_events += cur.rowcount
        db.commit()
        print(f"{ts} modem: {g['cm_status']}, uptime {g['uptime_raw']}, {new_events} new log entries")
    except Exception as exc:
        db.execute("INSERT INTO polls (ts, ok, error, trigger) VALUES (?,0,?,?)",
                   (_iso(ts), f"{type(exc).__name__}: {exc}"[:500], trigger))
        db.commit()
        print(f"{ts} modem poll failed: {exc}", file=sys.stderr)

    if not no_tests:
        pings = record_pings(cfg, db, "full run")
        if poll_id is not None and pings and all(p["received"] == 0 for p in pings):
            maybe_autoreboot(cfg, db, poll_id)
        try:
            s = run_speedtest(cfg)
        except Exception as exc:  # record the failure; never lose the rest of the run
            s = {"server": "speed.cloudflare.com", "down_mbps": 0.0, "up_mbps": 0.0, "latency_ms": None,
                 "down_bytes": 0, "up_bytes": 0, "error": f"speed test failed: {type(exc).__name__}: {exc}"[:300]}
        db.execute("INSERT INTO speedtests (ts, server, down_mbps, up_mbps, latency_ms, down_bytes, up_bytes, error,"
                   " trigger) VALUES (?,?,?,?,?,?,?,?,?)",
                   (_iso(now_local()), s["server"], s["down_mbps"], s["up_mbps"], s["latency_ms"],
                    s["down_bytes"], s["up_bytes"], s["error"], trigger))
        db.commit()
        print(f"  speed: {s['down_mbps']} down / {s['up_mbps']} up Mbps, latency {s['latency_ms']} ms"
              + (f" ({s['error']})" if s["error"] else ""))


def upstream_stuck(db, poll_id):
    """True when the poll listed upstream channels and none of them was locked."""
    locked = [r[0] for r in db.execute("SELECT locked FROM upstream WHERE poll_id=?", (poll_id,))]
    return bool(locked) and not any(locked)


def stuck_since(db, poll_id):
    """Time of the first poll in the unbroken run of stuck polls ending at poll_id (None if not stuck).
    Polls that could not reach the modem are skipped, not counted as a break."""
    first = None
    for pid, ts in db.execute("SELECT id, ts FROM polls WHERE ok=1 AND id<=? ORDER BY id DESC", (poll_id,)):
        if not upstream_stuck(db, pid):
            break
        first = ts
    return dt.datetime.fromisoformat(first) if first else None


def offline_since(db, now):
    """Time of the first ping test in the unbroken run of ping tests (at or before now) that got no replies
    at all, or None if the latest ping test got a reply."""
    first = None
    for ts, received in db.execute("SELECT ts, received FROM pings ORDER BY id DESC"):
        t = dt.datetime.fromisoformat(ts)
        if t > now:
            continue
        if received:
            break
        first = t
    return first


def ip_ping_ok(cfg):
    """True when the check_ip address (e.g. 1.1.1.1) answers: the internet works and only name lookups fail."""
    ip = cfg["autoreboot"].get("check_ip", "").strip()
    if not ip:
        return False
    p = run_ping(ip, 5, cfg["modem"].get("interface", ""))
    print(f"  ping {ip}: {p['received']}/{p['sent']} received")
    return p["received"] > 0


def _log_decision(db, now, mode, reason, result):
    db.execute("INSERT INTO reboots (ts, mode, reason, result) VALUES (?,?,?,?)", (_iso(now), mode, reason, result))
    db.commit()


def maybe_autoreboot(cfg, db, poll_id, now=None, reboot_fn=None, ip_ping_fn=None):
    """Called after a full run whose pings all failed and that could log in to the modem (so the problem is
    past the modem, not in the LAN). Reboots when, for at least stuck_min minutes, every ping test got no
    replies or every upstream channel was unlocked. Every decision is logged in the reboots table.
    Returns what it did (for tests and the log)."""
    apply_settings(cfg, db)
    a = cfg["autoreboot"]
    mode = a.get("mode", "off").strip().lower()
    if mode not in ("dry-run", "on"):
        return "off"
    now = now or now_local()
    limit = a.getfloat("stuck_min")
    unlocked = stuck_since(db, poll_id)
    offline = offline_since(db, now)
    starts = [t for t in (unlocked, offline) if t is not None]
    if not starts:
        _log_decision(db, now, mode, "no failed ping tests or unlocked upstream channels recorded", "skipped: not stuck")
        return "not stuck"
    since = min(starts)
    stuck_min = (now - since).total_seconds() / 60
    if unlocked is not None:
        what = "all upstream channels unlocked and pings failing"
    else:
        status = db.execute("SELECT cm_status FROM polls WHERE id=?", (poll_id,)).fetchone()
        what = (f"no ping replies while the modem reports {status[0] if status and status[0] else 'no status'}"
                " with upstream channels locked")
    reason = f"{what} for {stuck_min:.0f} min (since {since:%H:%M})"
    if stuck_min < limit:
        print(f"  {reason}; reboot after {limit:g} min")
        _log_decision(db, now, mode, reason, f"skipped: waiting ({limit:g} min needed)")
        return "waiting"
    if (ip_ping_fn or (lambda: ip_ping_ok(cfg)))():
        print(f"  {a.get('check_ip')} answers, so only name lookups fail; not rebooting the modem")
        _log_decision(db, now, mode, reason, f"skipped: {a.get('check_ip')} answers (DNS problem, not the modem)")
        return "ip ok"
    recent = [dt.datetime.fromisoformat(r[0]) for r in
              db.execute("SELECT ts FROM reboots WHERE result LIKE 'sent%' OR result = 'not sent (dry run)'")]
    if any((now - t).total_seconds() / 60 < a.getfloat("min_interval_min") for t in recent):
        print("  modem stuck, but it was rebooted recently; not rebooting again yet")
        _log_decision(db, now, mode, reason, "skipped: rebooted recently")
        return "cooldown"
    if sum((now - t).total_seconds() < 86400 for t in recent) >= a.getint("max_per_day"):
        print(f"  modem stuck, but {a.getint('max_per_day')} reboots already in the last 24 h")
        _log_decision(db, now, mode, reason, "skipped: daily limit reached")
        send_alert(cfg, db, "Modem stuck, reboot limit reached",
                   f"The modem is stuck ({reason}), but it was already rebooted {a.getint('max_per_day')} times "
                   "in the last 24 hours, so it was not rebooted again. It may need a manual power cycle or a "
                   "call to the ISP.")
        return "daily limit"
    if mode == "dry-run":
        db.execute("INSERT INTO reboots (ts, mode, reason, result) VALUES (?,?,?,?)",
                   (_iso(now), mode, reason, "not sent (dry run)"))
        db.commit()
        print(f"  DRY RUN: would reboot the modem: {reason}")
        send_alert(cfg, db, "Modem stuck (dry run: not rebooted)",
                   f"Auto-reboot is in dry-run mode, so nothing was sent. It would have rebooted the modem because "
                   f"{reason}.\n\nSwitch auto-reboot to On in the dashboard's Settings to let it act.")
        return "dry-run"
    try:
        if reboot_fn is None:
            m = cfg["modem"]
            reboot_fn = Modem(m["host"], m["username"], m["password"], m.get("interface", ""),
                              m.get("cert_sha256", "")).reboot
        resp = reboot_fn()
        result = "sent" + (f": {resp[:200]}" if resp else "")
    except Exception as exc:
        result = f"failed: {type(exc).__name__}: {exc}"[:300]
    db.execute("INSERT INTO reboots (ts, mode, reason, result) VALUES (?,?,?,?)", (_iso(now), mode, reason, result))
    if not result.startswith("failed"):
        db.execute("INSERT INTO notes (ts, text, added) VALUES (?,?,?)",
                   (_iso(now), f"Automatic modem reboot: {reason}", _iso(now)))
    db.commit()
    print(f"  auto-reboot {result}: {reason}")
    if result.startswith("failed"):
        send_alert(cfg, db, "Modem stuck, automatic reboot FAILED",
                   f"Tried to reboot the modem because {reason}, but the reboot could not be sent:\n{result}\n\n"
                   "It will try again on the next check.")
    else:
        send_alert(cfg, db, "Modem rebooted automatically",
                   f"The modem was rebooted because {reason}.\n\nThis email was queued during the outage and "
                   "sent once the connection came back.")
    return result


def cmd_reboot(cfg, args):
    if not args.yes and input("Reboot the modem now? Internet drops for a few minutes. [y/N] ").lower() != "y":
        return
    m = cfg["modem"]
    with run_lock(cfg):
        resp = Modem(m["host"], m["username"], m["password"], m.get("interface", ""), m.get("cert_sha256", "")).reboot()
        db = open_db(cfg)
        now = now_local()
        db.execute("INSERT INTO reboots (ts, mode, reason, result) VALUES (?,?,?,?)",
                   (_iso(now), "manual", "reboot command", "sent" + (f": {resp[:200]}" if resp else "")))
        db.execute("INSERT INTO notes (ts, text, added) VALUES (?,?,?)", (_iso(now), "Modem rebooted (reboot command)", _iso(now)))
        db.commit()
    print("reboot sent" + (f" (modem replied: {resp[:200]})" if resp else ""))


def cmd_ping(cfg, args):
    """Light check (no modem login). Starts a full poll when the line looks unhealthy."""
    t = cfg["tests"]
    db = open_db(cfg)
    with run_lock(cfg):
        print(f"{now_local()} ping test")
        results = record_pings(cfg, db, "5-min ping")
    bad = [p for p in results if p["received"] < p["sent"] or p["error"]
           or (p["rtt_avg"] or 0) > t.getfloat("ping_trigger_ms")]
    if not bad:
        return
    last = db.execute("SELECT MAX(ts) FROM polls").fetchone()[0]
    since = (now_local() - dt.datetime.fromisoformat(last)).total_seconds() / 60 if last else None
    no_replies = all(p["received"] == 0 for p in results)
    cooldown = t.getfloat("outage_cooldown_min" if no_replies else "trigger_cooldown_min")
    if since is not None and since < cooldown:
        print(f"  ping looks unhealthy, but a full run already happened {since:.0f} min ago")
        return
    p = bad[0]
    why = (f"ping {p['target']}: {p['received']}/{p['sent']} received"
           + (f", avg {p['rtt_avg']:.0f} ms" if p["rtt_avg"] is not None else ""))
    print(f"  starting full run ({why})")
    with run_lock(cfg):
        _poll(cfg, False, why)


def cmd_note(cfg, args):
    db = open_db(cfg)
    at = dt.datetime.fromisoformat(args.at) if args.at else now_local()
    if at.tzinfo is None:
        at = at.astimezone()
    db.execute("INSERT INTO notes (ts, text, added) VALUES (?,?,?)", (_iso(at.replace(microsecond=0)), args.text, _iso(now_local())))
    db.commit()
    print(f"note added at {at}: {args.text}")


def cmd_check(cfg, args):
    m = cfg["modem"]
    modem = Modem(m["host"], m["username"], m["password"], m.get("interface", ""), m.get("cert_sha256", ""))
    fp = modem.cert_fingerprint()
    pinned = m.get("cert_sha256", "").replace(":", "").lower()
    print(f"modem certificate sha256: {fp}"
          + (" (matches cert_sha256)" if pinned == fp.replace(":", "") else
             " (does NOT match cert_sha256)" if pinned else " (not pinned: add as cert_sha256 in config.ini)"))
    pages = modem.fetch_all()
    g = parse_global(pages[FUN_GLOBAL])
    print(f"{g['hw_model']} hw {g['hw_version']} fw {g['sw_version']}")
    print(f"status {g['cm_status']} / {g['cm_connected']}, uptime {g['uptime_raw']}, modem clock {g['modem_time_raw']}")
    ds = parse_downstream(pages[FUN_DS_QAM], pages[FUN_DS_CODEWORDS], pages[FUN_DS_OFDM])
    us = parse_upstream(pages[FUN_US_QAM], pages[FUN_US_OFDMA])
    print(f"{len(ds)} downstream, {len(us)} upstream channels; upstream power "
          + ", ".join(f"ch{u['chid']} {u['power_dbmv']}" for u in us))
    ev = parse_eventlog(pages[FUN_EVENTLOG])
    t3 = sum("T3 time-out" in e["text"] for e in ev)
    print(f"event log: {len(ev)} entries, {t3} T3 time-outs")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-c", "--config", default=os.environ.get("MODEM_CHECK_CONFIG", DEFAULT_CONFIG))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("poll")
    p.add_argument("--no-tests", action="store_true", help="only read the modem; skip ping and speed test")
    p.add_argument("--trigger", default="manual", help="why this run happened (recorded with the results)")
    sub.add_parser("ping")
    p = sub.add_parser("reboot")
    p.add_argument("--yes", action="store_true", help="don't ask for confirmation")
    p = sub.add_parser("note")
    p.add_argument("text")
    p.add_argument("--at", help="when it happened, e.g. '2026-10-08 14:37' (default: now)")
    p = sub.add_parser("report")
    p.add_argument("--since", help="start date/time (default: first record)")
    p.add_argument("--until", help="end date/time (default: now)")
    p.add_argument("-o", "--output", help="output .html path")
    p.add_argument("--pdf", action="store_true", help="also write a PDF next to the HTML (needs Chrome/Chromium)")
    sub.add_parser("check")
    args = ap.parse_args(argv)
    cfg = load_config(args.config)
    if args.cmd == "report":
        from report import cmd_report
        cmd_report(cfg, args)
    else:
        {"poll": cmd_poll, "ping": cmd_ping, "note": cmd_note, "check": cmd_check, "reboot": cmd_reboot}[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
