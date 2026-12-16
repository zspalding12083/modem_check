# The SB8200 web interface: `getter.xml` and `setter.xml`

This is how `modem_check` talks to the ARRIS SURFboard SB8200. It works out how the modem's own web pages
talk to the modem, and makes the same requests. Everything here was observed on firmware
`AC01.01.008_122722_8200.03.07.733` (hardware 3.0, the CBN "HS:" web UI). Other firmware may number
things differently. The code is in the `Modem` class in [`modem_check.py`](../modem_check.py).

## Two endpoints, one number

The whole web UI runs on two URLs. The page says what it wants with a number in a form field called `fun`.

| URL | Purpose | Reply |
|---|---|---|
| `POST /xml/getter.xml` | Read data | XML |
| `POST /xml/setter.xml` | Do something (log in, log out, reboot, …) | Text, often empty |

Each request is a form POST (`application/x-www-form-urlencoded`). Two fields are always sent:

- **`token`**: the current value of the `sessionToken` cookie, which the modem sets when a page loads and
  can change during a session. It's a basic anti-forgery check: a request with a missing or old token is refused.
- **`fun`**: the function number.

Some calls add more fields. Login adds `Username` and `Password`, for example.

## Function codes

### `getter.xml` (read)

| `fun` | Returns | Used for |
|---|---|---|
| 1 | Global settings: model, firmware, status, uptime, modem clock | Status and uptime (`parse_global`) |
| 6 | Upstream OFDMA channels | Upstream table (DOCSIS 3.1) |
| 9 | Downstream OFDM channels | Downstream table (DOCSIS 3.1) |
| 10 | Downstream SC-QAM channels: lock, frequency, power, SNR | Downstream table |
| 11 | Upstream SC-QAM/ATDMA channels: lock (`usLocked`), frequency, power | Upstream table, stuck-modem check |
| 13 | Event log (the last 40 entries) | Event log |
| 19 | Downstream codeword counters (unerrored, corrected, uncorrectable) | Error counts |

Sample replies for each are in [`tests/fixtures/`](../tests/fixtures). An upstream channel from `fun 11` looks like this:

```xml
<upstream><usid>3</usid><freq>31000000</freq><power>42</power><srate>5.120</srate>
  <mod>64QAM</mod><channeltype>ATDMA</channeltype><bandwidth>6400000</bandwidth><usLocked>1</usLocked></upstream>
```

### `setter.xml` (actions)

| `fun` | Action | Where it comes from |
|---|---|---|
| 15 | Log in | The login page |
| 16 | Log out | `js/common_api.js` (special-cased in `ajaxSet`) |
| 8 | **Reboot** | The Reboot button on `Cmconfiguration.html` |
| 7 | **Restore factory defaults. Never send this.** | The Restore button on the same page |

The Configuration page wires its two buttons like this:

```js
$('#Restore').click(function () { ajaxSet({'fun':7}); ... });  // factory reset
$('#Reboot').click(function ()  { ajaxSet({'fun':8}); ... });  // "Device is rebooting, please wait a minute."
```

`ajaxSet` (in `js/common_api.js`) adds the token and POSTs the fields to `../xml/setter.xml`.

> **The modem checks nothing beyond the number.** `fun=7` instead of `fun=8` wipes the modem's settings.
> `modem_check.py` fixes `FUN_REBOOT = 8` as a constant, asserts it before sending, and has a test
> (`test_reboot_code_is_not_factory_reset`) that fails if it changes.

## A session, step by step

1. **Get a token.** `GET /` makes the modem set the `sessionToken` cookie.
2. **Read the model.** `getter.xml` with `fun=1`. Login needs `HwModel` (e.g. `SB8200v3`) from the reply.
3. **Log in.** `setter.xml` with `fun=15`, `Username` and `Password`, both encrypted (see below). A good
   reply contains `successful` and `SID=<value>`. Keep the `SID` as a cookie. That marks the session as
   logged in.
4. **Make calls.** Every `getter.xml` or `setter.xml` POST sends the **current** token (read the cookie
   again before each call, since it changes) plus the `SID` cookie.
5. **Log out.** `setter.xml` with `fun=16`. Skip this after a reboot: the modem has already gone.

### Password encryption

The login page encrypts the username and password in the browser (`CBN_Encrypt()` in
`js/encrypt_cryptoJS.js`). `Modem._encrypt` is a port of it:

```
key        = SHA-256(token)            # 32 bytes, so AES-256
iv         = MD5(token)                # 16 bytes
ciphertext = AES-CBC(key, iv, PKCS#7-padded text)
field      = base64("HS:" + HwModel + ":" + hex(ciphertext))
```

The key comes from the token, which travels in the clear, so this isn't real protection on its own.
The HTTPS connection is what protects the password. Pin the modem's self-signed certificate with
`cert_sha256` so the password only goes to the real modem (see Security in the README).

### Headers

The modem's web server ignores requests that don't look like the web UI's own. Send the headers a browser
sends for an in-page request:

```
X-Requested-With: XMLHttpRequest
Referer: https://192.168.100.1/common_page/login.html
Origin: https://192.168.100.1
User-Agent: <a normal browser user agent>
Connection: close
```

## Example

```python
import modem_check as m

modem = m.Modem("192.168.100.1", "admin", "your-password", interface="eth0")
pages = modem.fetch_all()            # login, getter fun 1, 6, 9, 10, 11, 13, 19, logout
print(m.parse_upstream(pages[m.FUN_US_QAM], pages[m.FUN_US_OFDMA]))

modem.reboot()                       # login, setter fun 8 (the modem drops off for ~3 minutes)
```

From the command line: `python3 modem_check.py check` (read only) and `python3 modem_check.py reboot`
(asks first).

## What to expect

- **Reboot.** The reply to `fun=8` is empty. The modem restarts about 35 seconds later and was back online
  within 3 minutes in testing. The site's own script waits 70 seconds before it tries to reconnect.
- **Event log entries.** Every login adds a "GUI Login Status - Login Sucess" line to the modem's 40-entry
  event log, which can push out the entries you care about. That's why the 5-minute checks only ping
  and never log in, and why the report leaves the tool's own logins out.
- **Pages.** The UI's HTML pages (`Cmconfiguration.html`, `Cmeventlog.html`, …) are served from the root
  (`/Cmconfiguration.html`), not `/common_page/`. They return 302 or 404 until you are logged in.
- **Who can do this.** The token stops another web site from making your browser send these requests.
  It doesn't stop anything on your network that knows the admin password.
- **After a firmware update.** Function numbers belong to this firmware. Check the Configuration page's
  script again before you trust `fun 8`.
