<p align="left">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="assets/brand/zs-logo-horizontal-dark-bg.svg">
    <img alt="ZS Tech | Zachary Spalding Technology Services" src="assets/brand/zs-logo-horizontal-light-bg.svg" height="64">
  </picture>
</p>

# modem_check

Monitors an **ARRIS SURFboard SB8200** cable modem and your internet connection, and builds a
factual report you can hand to your ISP: outages with start/end windows, modem conditions during
each outage, channel levels and errors, speed and ping results, and the modem's event log.

It was written to document an intermittent upload outage on a DOCSIS 3.1 connection (T3 time-outs,
upstream channels losing lock), where the ISP needed evidence collected while the problem was happening.

- Logs in to the modem's web UI (the newer CBN "HS:" firmware with AES-encrypted login) and records
  status, uptime, the modem clock, every downstream/upstream channel (lock, power, SNR, codeword
  counters) and the event log.
- Runs a ping test every 5 minutes and a full run (modem + ping + speed test) every 30 minutes. A
  failed ping test starts a full run right away, so outages get modem readings taken during them.
- Stores everything in SQLite.
- Serves a dashboard on your LAN and produces HTML/PDF reports with an outage summary, per-outage
  snapshots, charts, and daily speed/ping summaries. Wording sticks to what was measured.

Tested with an SB8200 (hardware 3.0, firmware AC01.01.008_122722_8200.03.07.733) on an Orange Pi 5
(Ubuntu 22.04, then Armbian 26.11 on Ubuntu 26.04) and an Ubuntu 26.04 desktop, Python 3.10 to 3.14. Other firmware versions may use different pages.

## Screenshots

Seven days of real data from the dashboard (identifiers replaced with documentation values).

**Outage summary.** Each outage has a start and end window, a length range and what was measured.

![Outage summary table](docs/screenshots/dashboard-outages.png)

**Conditions during an outage.** Modem readings taken during the outage, compared with the last reading before it.

![Modem conditions during an outage](docs/screenshots/outage-snapshot.png)

**Speed tests.** Shaded spans are outages. Values show on hover or tap in the dashboard.

![Upload and download speed charts](docs/screenshots/speed-charts.png)

**Upstream transmit power per channel.** The drop on Nov 14 is the modem losing its upstream channels.

![Upstream power per channel](docs/screenshots/upstream-power.png)

## Setup

```bash
sudo apt install git curl iputils-ping python3-requests python3-cryptography python3-matplotlib
git clone https://github.com/zspalding12083/modem_check.git ~/modem_check
cd ~/modem_check
cp config.example.ini config.ini && chmod 600 config.ini   # then edit: modem password, interface
ip -br link                                                  # find the wired NIC's name for `interface`
python3 modem_check.py check                                 # test the login; prints the modem's certificate fingerprint
python3 -m unittest discover -s tests                        # parser tests against saved sample pages
```

On Ubuntu 24.04 and later (and Debian 12+), `pip3 install --user` is blocked for the system Python
("externally-managed-environment"), so install the Python libraries from apt as above. On older
releases `pip3 install --user requests cryptography matplotlib` works too.

The wired NIC isn't always `eth0`: Armbian names the Orange Pi 5's port `end0`, and desktops often use
`enp…`. If `interface` names a NIC that doesn't exist, every ping and speed test fails.

### PDFs

PDFs (`report --pdf` and the dashboard's **Download PDF**) need Chrome/Chromium. If a snap-packaged
Chromium does not start (some ARM boards), use Playwright's headless build, which is found
automatically in `~/.cache/ms-playwright`:

```bash
sudo apt install pipx && pipx install playwright      # or: pip3 install --user playwright on older releases
playwright install chromium-headless-shell
```

Playwright's download doesn't include the system libraries it needs. Without them PDFs fail
(the dashboard's Download PDF returns an error) while everything else keeps working. Install them:

```bash
sudo apt install libnss3 libnspr4 libatk1.0-0t64 libatspi2.0-0t64 libxcomposite1 libxdamage1 \
  libxfixes3 libxrandr2 libgbm1 libxkbcommon0 libasound2t64 fonts-liberation
```

(On releases before Ubuntu 24.04, drop the `t64` from the package names.) To check that nothing is missing:

```bash
ldd ~/.cache/ms-playwright/chromium_headless_shell-*/chrome-*/chrome-headless-shell | grep "not found"
```

If `check` cannot reach the modem, see [Reaching the modem through your router](#reaching-the-modem-through-your-router).

Run it on schedule with systemd user units (they expect the project at `~/modem_check`):

```bash
mkdir -p ~/.config/systemd/user
systemctl --user link ~/modem_check/systemd/*.service ~/modem_check/systemd/*.timer
systemctl --user daemon-reload
systemctl --user enable --now modem-check.timer modem-ping.timer modem-dashboard.service
loginctl enable-linger "$USER"     # keep running when you are logged out
```

### Moving to a new machine or reinstalling

Restoring the old home directory, or copying `~/modem_check` across, brings back the code, `config.ini`
and `data/modem.db` (all history plus the dashboard's Settings). It does not bring back the system
packages. After a reinstall:

1. Install the apt packages from [Setup](#setup), and the [PDF libraries](#pdfs) if you use Playwright's
   Chromium. A restored `~/.cache/ms-playwright` still needs those libraries.
2. Check `interface` in `config.ini` against `ip -br link`. The NIC name can change between OS images.
3. Re-link and enable the systemd units and run `loginctl enable-linger "$USER"` (above). If you
   opened the dashboard to the LAN, the `systemctl --user edit` override lives in `~/.config/systemd/user`,
   so it comes back only if that folder did.
4. Set up the mail system again if you use [email alerts](#dashboard-settings-and-email-alerts), then use
   **Send test email** on the Settings page.
5. Check the whole setup: `python3 modem_check.py check`, `python3 modem_check.py report --since $(date +%F) --pdf`,
   and `systemctl --user list-timers 'modem*'`.

Armbian keeps the journal in memory only (`Storage=volatile`), so `journalctl --user` may show nothing.
Use `systemctl --user status modem-check.service` for the last run's result.

## Commands

```bash
python3 modem_check.py check                 # read-only status, no database writes
python3 modem_check.py poll                  # full run: modem + ping + speed test
python3 modem_check.py poll --no-tests       # modem only
python3 modem_check.py ping                  # ping test; starts a full run if the line looks unhealthy
python3 modem_check.py note "Tech visit: replaced drop" --at "2026-10-06 10:00"
python3 modem_check.py reboot                # reboot the modem now (asks first; --yes to skip)
python3 modem_check.py report --pdf          # everything so far -> reports/*.html + .pdf
python3 modem_check.py report --since 2026-10-09 --until 2026-10-10 --pdf
python3 dashboard.py --port 8520                  # dashboard on 127.0.0.1 (also installed as a service)
```

## Configuration (`config.ini`)

| Section / key | Default | Meaning |
|---|---|---|
| `[modem] host`, `username`, `password` | 192.168.100.1, admin | Modem web UI login (`MODEM_PASSWORD` env var overrides) |
| `[modem] cert_sha256` | (none) | Pin the modem's self-signed certificate (fingerprint from `check`); recommended, see Security |
| `[modem] interface` | (none) | Bind every test to this NIC (e.g. `eth0`), so tests use the cable connection even when a VPN is up |
| `[tests] ping_targets`, `ping_count` | google.com, 10 | Ping test |
| `[tests] download_bytes`, `upload_bytes`, `speedtest_timeout` | 100 MB, 25 MB, 30 s | Speed test size and time cap |
| `[tests] upload_outage_mbps`, `ping_outage_loss_pct` | 1, 50 | What counts as an outage in the report |
| `[tests] ping_trigger_ms`, `trigger_cooldown_min`, `outage_cooldown_min` | 100, 10, 4 | When a ping test starts an extra full run; the shorter cooldown applies when it got no replies at all |
| `[autoreboot] mode` | off | `off`, `dry-run` (log what it would do) or `on`; see [Automatic reboot](#automatic-reboot). The dashboard's Settings page overrides it |
| `[autoreboot] stuck_min`, `min_interval_min`, `max_per_day` | 10, 120, 3 | How long the modem must be stuck, and limits on how often it is rebooted |
| `[autoreboot] check_ip` | 1.1.1.1 | Pinged by IP address before a reboot; if it answers, only name lookups are failing and the modem is left alone. Empty = skip this check |
| `[alerts] email_to`, `email_from` | (none) | Where alert emails go; also set on the dashboard's Settings page |
| `[alerts] sendmail`, `repeat_hours` | /usr/sbin/sendmail, 6 | Local mail command; the same alert isn't re-sent within this many hours |
| `[ranges] …` | DS power −15…+15 dBmV, SNR ≥ 33 dB, US power 35…51 dBmV | Reference ranges flagged in outage snapshots |

## How the measurements work

All tests run one after another (a shared lock keeps a ping from measuring a speed test in progress).

| Test | What it does |
|---|---|
| Ping | `ping -c 10 -i 0.5 -W 2` to each target; records loss and min/avg/max RTT |
| Download | `curl` GETs of 25 MB blocks from `speed.cloudflare.com/__down` until 100 MB or 30 s; Mbps = bytes × 8 ÷ time |
| Upload | One `curl` POST of 25 MB of random data to `speed.cloudflare.com/__up`, capped at 30 s; failures record curl's error (timed out, connection reset, …) |
| Modem | `xml/getter.xml` functions 1, 6, 9, 10, 11, 13, 19 after an encrypted login via `xml/setter.xml` (fun 15); logs out after each run ([how the modem's web interface works](docs/modem-web-api.md)) |

Notes:
- Single-connection tests can read lower than multi-connection tests (e.g. Ookla) on fast lines.
- A full run uses up to 100 MB down + 25 MB up (about 6 GB / 1.2 GB per day at 48 runs).
- Each modem login adds a line to the modem's small event log; that's why the 5-minute check is a
  ping test only. The report leaves the tool's own login entries out.
- Codeword counters are cumulative and reset on modem restart or re-initialization; the report works
  with increases between readings and skips intervals where a channel had no signal (the modem keeps
  counting failed decodes on a channel it can't receive).
- The modem's clock may differ from local time; each poll records the difference and the report shows
  event times both as logged and converted.

## Automatic reboot

The SB8200 sometimes gets stuck in a way only a reboot fixes, while its status page still says *Operational*.
Two kinds have been seen on 2026-12-15:

- **Every upstream channel unlocked** (13:57 to 14:56, until a manual reboot).
- **Everything looks fine but nothing gets through** (22:03 to 22:21). Spectrum's equipment aborted the
  modem's ranging, the modem re-registered within a minute with every channel locked at normal levels, and
  still no traffic passed until it was rebooted by hand.

With `[autoreboot] mode = on`, the tool reboots the modem itself when:

- a full run's ping test gets no replies at all, while the same run could still log in to the modem (so the
  problem is past the modem, not in your own network), **and**
- for at least `stuck_min` (10) minutes, every ping test got no replies, or every full run found all
  upstream channels unlocked, **and**
- `check_ip` (1.1.1.1) doesn't answer a ping either (if it does, the internet works and only name lookups
  are failing, which a modem reboot won't fix), **and**
- the last automatic reboot was at least `min_interval_min` (120) minutes ago, with no more than
  `max_per_day` (3) in 24 hours.

A ping test that gets no replies starts a full run unless one ran in the last `outage_cooldown_min` (4)
minutes, so during an outage every 5-minute ping takes modem readings. A stuck modem is usually rebooted
10 to 15 minutes after the outage starts.

"Config File Rejected due to Invalid or Unexpected TLV 11" is **not** used as a trigger. The modem
logs it every time it registers, including right after a reboot that fixed things.

Every decision during an outage goes in the `reboots` table, including the times it waited or held back
(`skipped: …`), and each reboot sent is added to the report as a note. Start with `mode = dry-run` to see what
it would have done. The reboot is the modem web UI's Reboot button
(`setter.xml` function 8; see [the modem web interface](docs/modem-web-api.md)).

### Dashboard settings and email alerts

The dashboard's **Settings** page (`/settings`) turns auto-reboot off, to dry-run, or on, and sets the
alert email address. It also has a **Send test email** button and lists recent reboot decisions and alerts. These
settings are stored in the database and override `config.ini`. There is no login: anyone on the LAN who
can open the dashboard can change them. Posts from other web sites are refused.

Alerts go out through the computer's own mail system (`/usr/sbin/sendmail`, provided by Postfix or a
similar MTA), so no password is stored here. An alert is sent when the modem is rebooted automatically,
when a reboot fails, when it is stuck but the daily reboot limit has been reached, and, in dry-run mode,
when it would have rebooted. While the line is down, the mail system keeps the message queued and sends
it once the connection is back.

Many ISPs block outgoing mail on port 25, and big providers often reject mail sent straight from a home
connection. If test emails don't arrive, point Postfix at a relay you have an account with (for
example `relayhost = [smtp.mail.me.com]:587` with SASL login and `smtp_tls_security_level = encrypt`).
The relay password then goes in `/etc/postfix/sasl_passwd` (root-only), not in this project.

## Reaching the modem through your router

The SB8200 answers at `192.168.100.1` even though your router's WAN port has a public address from the
ISP. Your LAN does not include that address, so a request to it goes to your router, out the WAN port, and
the modem picks it up. Test first from the machine that will run the tool:

```bash
ping -c 3 192.168.100.1
curl -sk -o /dev/null -w '%{http_code}\n' https://192.168.100.1/    # 200 means the web UI is reachable
```

Many consumer routers pass this through with no changes. If yours does not, the router needs an address
on the modem's `192.168.100.0/24` network on its WAN side, and needs to NAT traffic for that network
to that address.

### pfSense / Netgate (the setup this project runs behind)

1. **Firewall → Virtual IPs → Add**
   - Type **IP Alias**, Interface **WAN**.
   - Address **192.168.100.2 / 24**. Pick an address that is not `.1`.
   - Description "Modem access", then **Save** and **Apply Changes**.
2. **Firewall → NAT → Outbound**
   - Switch mode from Automatic to **Hybrid** and **Save**.
   - **Add** a mapping: Interface **WAN**, Address Family **IPv4**, Protocol **any**.
   - Source **LAN subnets**, or just the monitoring machine's address as `/32`.
   - Destination **Network 192.168.100.0 / 24**.
   - Translation Address **192.168.100.2 (Modem access)**.
   - **Save** and **Apply Changes**.
3. **Firewall rules.** If the monitoring machine is on a VLAN whose rules block private networks
   (RFC 1918), add a pass rule to `192.168.100.1` above the block rule.

Once this is set up, the modem's event log shows the tool's logins as `client ip=[192.168.100.2]`.

### OPNsense

The same two steps:
1. **Interfaces → Virtual IPs → Settings**: add an IP Alias on WAN, `192.168.100.2/24`.
2. **Firewall → NAT → Outbound**: choose Hybrid mode and add a rule. Interface WAN, destination
   `192.168.100.0/24`, translation the new virtual IP.

### Other home routers

- **Netgear, TP-Link, ASUS, Linksys, eero, Google/Nest Wifi, UniFi gateways:** in router mode these usually
  reach the modem without any changes. Run the test above before changing anything.
- **A mesh system or second router behind the main one (double NAT):** this also works, because each
  router forwards the traffic upstream. Run the tool on any machine that can reach the internet.
- **Routers that block private destinations on the WAN** (some security or "anti-spoofing" options): look
  for a setting such as "Block private networks", "RFC 1918 filter" or "Bogon filter" on the WAN and
  turn it off. pfSense and OPNsense apply these filters to incoming traffic only, so they do not
  get in the way here.
- **Routers with a static route or WAN alias option:** add the alias the same way as on pfSense, if the
  router offers one.
- **ASUS with Asuswrt-Merlin:** a `wan-event` script can add the alias, for example
  `ip addr add 192.168.100.2/24 dev eth0`. Use your WAN interface name.
- **VPN on the monitoring machine:** a full-tunnel VPN sends `192.168.100.1` into the tunnel. Set
  `[modem] interface = eth0` (your wired NIC) so the tool goes around it.
- **Guest, IoT or isolated networks:** these often block everything except the internet. Run the tool
  from your main LAN, or allow `192.168.100.1` from that network.

Use the IP address, not a hostname. Once it works, set `cert_sha256` (see Security), so the password
is only ever sent to your modem.

## Dashboard

`dashboard.py` serves the report at `http://127.0.0.1:8520/`, rebuilt from the database on every page load,
with range buttons (24 h / 7 days / 30 days / all / custom) and a "Download PDF" link. Chart values show on
hover or tap.

It has **no login**, and the report includes your modem's MAC, serial number and connection history, so
the service listens on localhost only. To view it from other devices on your LAN (e.g. a phone), opt in:

```bash
systemctl --user edit modem-dashboard.service
# add:
#   [Service]
#   ExecStart=
#   ExecStart=/usr/bin/python3 %h/modem_check/dashboard.py --port 8520 --bind 0.0.0.0
systemctl --user restart modem-dashboard.service
```

Only do this on a network you trust, and never forward the port to the internet.

## Security

- **Modem password.** The SB8200 serves HTTPS with a self-signed certificate, and its login "encryption"
  is keyed from a token the modem sends, so it only protects against casual viewing. Anything that can
  impersonate the modem on your network could capture the password. Run the tool on a trusted wired LAN,
  and set `cert_sha256` (printed by `python3 modem_check.py check`): connections to anything presenting a
  different certificate are then refused before the password is sent. If the modem's certificate changes
  (e.g. after a firmware update), `check` reports the mismatch and shows the new fingerprint.
- **Secrets.** `config.ini` is git-ignored; keep it `chmod 600`. The password can come from the
  `MODEM_PASSWORD` environment variable instead.
- **Reports and database** (`reports/`, `data/`) contain your modem's identifiers and connection
  history; they are git-ignored. Review a report before sharing it.

## Related

- **[netdash](https://github.com/zspalding12083/netdash)**: a network dashboard for pfSense and UniFi (internet
  health, traffic per network and device, Wi-Fi, firewall blocks), with logins and HTTPS. On a box that also
  runs modem_check, it reads `data/modem.db` (read-only, it never logs in to the modem) and shows the modem's
  status, signal, speed tests and outages next to the router and Wi-Fi data, with a link back to this
  dashboard for the full report. modem_check needs no changes for this.

## License

MIT, see [LICENSE](LICENSE). The ZS Tech mark files in `assets/brand/` are not covered by the MIT
License: they are all rights reserved and may be used only to identify ZS Tech (Zachary Spalding Technology Services) and its projects.

---

<img src="assets/brand/zs-mark.svg" alt="" height="20" align="top"> A **ZS Tech** project · Zachary Spalding Technology Services · [zspalding12083](https://github.com/zspalding12083). Systems · Networks · Cloud · Open source.
