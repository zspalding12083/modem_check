"""Auto-reboot decision checks against an in-memory database (nothing is sent to a modem)."""
import configparser
import datetime as dt
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import modem_check as m  # noqa: E402

T0 = dt.datetime(2026, 12, 15, 13, 57, tzinfo=dt.timezone(dt.timedelta(hours=-5)))


class AutoReboot(unittest.TestCase):
    def setUp(self):
        import sqlite3
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(m.SCHEMA)
        self.cfg = configparser.ConfigParser()
        self.cfg.read_dict(m.DEFAULTS)
        self.cfg["autoreboot"]["mode"] = "on"
        self.sent = 0
        self.ip_answers = False

    def poll(self, minutes, locked):
        ts = T0 + dt.timedelta(minutes=minutes)
        pid = self.db.execute("INSERT INTO polls (ts, ok) VALUES (?,1)", (ts.isoformat(sep=" "),)).lastrowid
        for ch in (1, 2, 3, 4):
            self.db.execute("INSERT INTO upstream (poll_id, kind, chid, locked) VALUES (?,?,?,?)",
                            (pid, "ATDMA", ch, int(locked)))
        return pid, ts

    def ping(self, minutes, received):
        ts = T0 + dt.timedelta(minutes=minutes)
        self.db.execute("INSERT INTO pings (ts, target, sent, received) VALUES (?,?,?,?)",
                        (ts.isoformat(sep=" "), "google.com", 10, received))

    def run_check(self, pid, ts):
        def fake():
            self.sent += 1
            return ""
        return m.maybe_autoreboot(self.cfg, self.db, pid, now=ts, reboot_fn=fake,
                                  ip_ping_fn=lambda: self.ip_answers)

    def decisions(self):
        return [r[0] for r in self.db.execute("SELECT result FROM reboots ORDER BY id")]

    def test_healthy_upstream_never_reboots(self):
        self.poll(0, True)
        self.assertEqual(self.run_check(*self.poll(30, True)), "not stuck")

    def test_waits_then_reboots_like_dec_15(self):
        self.poll(-30, True)
        self.assertEqual(self.run_check(*self.poll(0, False)), "waiting")   # 13:57, just went down
        self.assertEqual(self.run_check(*self.poll(4, False)), "waiting")   # 14:01
        self.assertEqual(self.run_check(*self.poll(15, False)), "sent")     # 14:12
        self.assertEqual(self.sent, 1)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 1)

    def test_recovery_resets_the_clock(self):
        self.poll(0, False)
        self.poll(5, True)  # re-registered on its own
        self.assertEqual(self.run_check(*self.poll(20, False)), "waiting")

    def test_unreachable_modem_poll_does_not_break_streak(self):
        self.poll(0, False)
        self.db.execute("INSERT INTO polls (ts, ok) VALUES (?,0)", ((T0 + dt.timedelta(minutes=5)).isoformat(sep=" "),))
        self.assertEqual(self.run_check(*self.poll(12, False)), "sent")

    def test_cooldown_and_daily_limit(self):
        self.poll(0, False)
        self.assertEqual(self.run_check(*self.poll(15, False)), "sent")
        self.assertEqual(self.run_check(*self.poll(30, False)), "cooldown")
        self.assertEqual(self.run_check(*self.poll(140, False)), "sent")
        self.assertEqual(self.run_check(*self.poll(270, False)), "sent")
        self.assertEqual(self.run_check(*self.poll(400, False)), "daily limit")
        self.assertEqual(self.sent, 3)

    def test_dry_run_and_off_send_nothing(self):
        self.poll(0, False)
        self.cfg["autoreboot"]["mode"] = "dry-run"
        self.assertEqual(self.run_check(*self.poll(15, False)), "dry-run")
        self.cfg["autoreboot"]["mode"] = "off"
        self.assertEqual(self.run_check(*self.poll(200, False)), "off")
        self.assertEqual(self.sent, 0)

    def test_failed_send_is_logged_and_retried(self):
        self.poll(0, False)
        pid, ts = self.poll(15, False)
        r = m.maybe_autoreboot(self.cfg, self.db, pid, now=ts, reboot_fn=lambda: 1 / 0, ip_ping_fn=lambda: False)
        self.assertTrue(r.startswith("failed"))
        self.assertEqual(self.run_check(*self.poll(25, False)), "sent")

    def test_dashboard_setting_overrides_config(self):
        self.cfg["autoreboot"]["mode"] = "off"
        m.save_setting(self.db, "autoreboot", "mode", "on")
        self.poll(0, False)
        self.assertEqual(self.run_check(*self.poll(15, False)), "sent")
        with self.assertRaises(KeyError):
            m.save_setting(self.db, "modem", "password", "x")

    def test_no_traffic_with_locked_channels_like_dec_15_evening(self):
        # 22:03-22:25 on 2026-12-15: the modem re-registered, reported Operational with every channel
        # locked, but nothing got through. (T0 is 13:57, so minutes here are offsets from that.)
        self.ping(484, 10)                                                   # 22:01, fine
        self.poll(484, True)
        self.ping(490, 0)                                                    # 22:07, no replies
        self.assertEqual(self.run_check(*self.poll(490, True)), "waiting")
        self.ping(495, 0)                                                    # 22:12
        self.assertEqual(self.run_check(*self.poll(495, True)), "waiting")
        self.ping(500, 0)                                                    # 22:17
        self.assertEqual(self.run_check(*self.poll(500, True)), "sent")
        self.assertEqual(self.sent, 1)
        reason = self.db.execute("SELECT reason FROM reboots WHERE result LIKE 'sent%'").fetchone()[0]
        self.assertIn("upstream channels locked", reason)

    def test_a_ping_reply_resets_the_clock(self):
        self.ping(0, 0)
        self.ping(5, 10)
        self.ping(10, 0)
        self.assertEqual(self.run_check(*self.poll(15, True)), "waiting")

    def test_dns_only_failure_does_not_reboot(self):
        self.ping(0, 0)
        self.ping(15, 0)
        self.ip_answers = True
        self.assertEqual(self.run_check(*self.poll(15, True)), "ip ok")
        self.assertEqual(self.sent, 0)

    def test_every_decision_is_logged_and_skips_do_not_count_as_reboots(self):
        self.ping(0, 0)
        self.assertEqual(self.run_check(*self.poll(0, True)), "waiting")
        self.ping(5, 0)
        self.assertEqual(self.run_check(*self.poll(5, True)), "waiting")
        self.ping(10, 0)
        self.assertEqual(self.run_check(*self.poll(10, True)), "sent")
        self.assertEqual([d.split(" (")[0] for d in self.decisions()],
                         ["skipped: waiting", "skipped: waiting", "sent"])

    def test_reboot_code_is_not_factory_reset(self):
        self.assertEqual(m.FUN_REBOOT, 8)


class PingTrigger(unittest.TestCase):
    """The 5-minute ping test starts a full run; during a total outage the cooldown is shorter."""

    def setUp(self):
        import contextlib
        import sqlite3
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(m.SCHEMA)
        self.cfg = configparser.ConfigParser()
        self.cfg.read_dict(m.DEFAULTS)
        self.polls = []
        self.received = 0
        self.saved = {k: getattr(m, k) for k in ("open_db", "run_lock", "record_pings", "_poll", "now_local")}
        m.open_db = lambda cfg: self.db
        m.run_lock = lambda cfg: contextlib.nullcontext()
        m.record_pings = lambda cfg, db, src: [{"target": "google.com", "sent": 10, "received": self.received,
                                                "rtt_avg": None, "error": None}]
        m._poll = lambda cfg, no_tests, why: self.polls.append(why)
        m.now_local = lambda: T0

    def tearDown(self):
        for k, v in self.saved.items():
            setattr(m, k, v)

    def last_poll(self, minutes_ago):
        ts = T0 - dt.timedelta(minutes=minutes_ago)
        self.db.execute("INSERT INTO polls (ts, ok) VALUES (?,1)", (ts.isoformat(sep=" "),))

    def test_total_outage_uses_short_cooldown(self):
        self.last_poll(5)
        m.cmd_ping(self.cfg, None)
        self.assertEqual(len(self.polls), 1)

    def test_total_outage_still_waits_a_few_minutes(self):
        self.last_poll(2)
        m.cmd_ping(self.cfg, None)
        self.assertEqual(self.polls, [])

    def test_partial_loss_keeps_normal_cooldown(self):
        self.received = 7
        self.last_poll(5)
        m.cmd_ping(self.cfg, None)
        self.assertEqual(self.polls, [])


class Alerts(unittest.TestCase):
    def setUp(self):
        import sqlite3
        import tempfile
        self.tmp = Path(tempfile.mkdtemp())
        self.out = self.tmp / "mail.txt"
        fake = self.tmp / "sendmail"
        fake.write_text(f"#!/bin/sh\ncat >> {self.out}\n")
        fake.chmod(0o755)
        self.db = sqlite3.connect(":memory:")
        self.db.executescript(m.SCHEMA)
        self.cfg = configparser.ConfigParser()
        self.cfg.read_dict(m.DEFAULTS)
        self.cfg["alerts"]["sendmail"] = str(fake)

    def test_no_address_sends_nothing(self):
        self.assertEqual(m.send_alert(self.cfg, self.db, "x", "y"), "no address")
        self.assertFalse(self.out.exists())

    def test_sends_once_per_repeat_window(self):
        self.cfg["alerts"]["email_to"] = "me@example.com"
        self.assertEqual(m.send_alert(self.cfg, self.db, "Modem stuck", "body"), "sent")
        self.assertEqual(m.send_alert(self.cfg, self.db, "Modem stuck", "body"), "already sent")
        self.assertEqual(m.send_alert(self.cfg, self.db, "Modem stuck", "body", force=True), "sent")
        mail = self.out.read_text()
        self.assertIn("To: me@example.com", mail)
        self.assertIn("Subject: [modem_check] Modem stuck", mail)

    def test_sendmail_failure_is_reported(self):
        self.cfg["alerts"]["email_to"] = "me@example.com"
        self.cfg["alerts"]["sendmail"] = "/bin/false"
        self.assertTrue(m.send_alert(self.cfg, self.db, "x", "y").startswith("failed"))


if __name__ == "__main__":
    unittest.main()
