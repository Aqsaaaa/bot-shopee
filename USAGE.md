# Shopee Flash-Sale Backend — Usage Guide

Practical runbook for the Python backend in `backend/`. Read this before
deploying; see `README.md` for architecture and the full endpoint list.

## 1. Quick start

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Download the browser (Debian/Ubuntu can add --with-deps; on Fedora skip it)
python -m playwright install chromium

python app.py          # → http://127.0.0.1:8000
```

**Rule: always run everything through the venv** (`source backend/.venv/bin/activate`
first, or call `backend/.venv/bin/python`). The Flask app imports `playwright`
lazily for the browser path; if it runs under a different Python,
`playwright_available` stays `false` and the backend silently falls back to
curl_cffi.

## 2. How the browser path works

With `SHOPEE_BROWSER_MODE=auto` (default) and playwright installed, uncached
requests open a real **headed** Chromium with a persistent profile
(`backend/.browser-profile/`, git-ignored) and capture the SPA's own API
responses. This is the most WAF-proof way to talk to Shopee — the site sees a
genuine browser session, not a bot.

- **Session**: the profile is seeded from `backend/cookies.txt` (the same
  session the Flutter app stores via `POST /api/cookies`). It re-seeds
  automatically whenever `cookies.txt` is newer than the last seed — insert a
  fresh cookie and the next request picks it up.
- **Captcha / verification wall**: when the WAF shows the traffic-verification
  page, the bot detects it (URL contains `verify/traffic` or `captcha`), waits
  up to `SHOPEE_BROWSER_WALL_WAIT` seconds, and **auto-continues** the moment
  you solve the captcha in the browser window. No restart needed.
- **Flash sale** is captured in two phases (sessions, then itemids + items);
  a partial capture still returns what the SPA loaded.
- **Failure modes**: a detected block returns an honest
  `{"error": "blocked"}` (HTTP 429) with a captcha-aware message; browser
  exceptions fall back to the curl_cffi path automatically.
- Force the old path with `SHOPEE_BROWSER_MODE=curl` (no browser at all).

### Flash-sale monitor (optional)

The monitor (`SHOPEE_MONITOR_ENABLED=1`) runs a background thread that polls
the flash sale for ultra-cheap items and collects them as "hot" (items priced
at or below `SHOPEE_MONITOR_MAX_PRICE`, default Rp 10.000, never re-flagged,
capped at 50). It polls the browser client **directly** — bypassing the 300s
result cache, because stale data is useless for flash-sale items that sell out
in seconds — and surfaces the list via `GET /api/monitor`; the Flutter app
polls that endpoint every 5s and shows the hot items. It only *watches*: it
never buys anything. **WAF note**: each poll is a real page load through the
browser; aggressive intervals can re-trigger the traffic-verification flag
(seen as a 24h block). Keep `SHOPEE_MONITOR_INTERVAL` at 15s or higher and
tune it up if the WAF starts flagging.

**Session-boundary fast polling**: the monitor extracts the flash-sale session
start times from the captured `get_all_sessions` body. When a session is about
to start (within 30s) or has just started (within 60s), it polls at
`SHOPEE_MONITOR_FAST_INTERVAL` (default 3s) instead of the normal interval —
gimmick items (1-10 units) sell out in seconds right at session start, so the
15s cadence is too slow there. Outside that window it falls back to the normal
interval, keeping the WAF-friendly cadence.

All monitor settings — on/off, poll interval, fast interval, max price, and
auto-checkout — can be changed **live** from the Flutter Monitor card
(toggles + max-price field) or via `POST /api/monitor/settings`; the
`SHOPEE_MONITOR_*` and `SHOPEE_AUTOCHECKOUT_ENABLED` env vars are only the
**initial defaults** at startup. Enabling the monitor at runtime starts its
poll thread on demand; disabling stops it.

### Auto-checkout (optional — stops before the final click)

With `SHOPEE_AUTOCHECKOUT_ENABLED=1`, the monitor auto-triggers checkout for
each new hot item (price ≤ `SHOPEE_MONITOR_MAX_PRICE`); you can also trigger
it manually at any time via `POST /api/checkout` or by tapping a hot item in
the Flutter Monitor card. What happens: the browser navigates to the product
page, clicks **"Beli Sekarang"**, waits for the checkout URL, and **stops** —
state becomes `waiting_user` and the browser executor is freed. **You** click
**"Buat Pesanan"** in the browser window to place the order; the final click
is never automated. The order uses the account's **default address and
payment method** (make sure ShopeePay balance or COD is set). Check the state
via `GET /api/checkout/status` or the Monitor card (green = waiting for you,
red = failed). **ToS / ban risk**: bot-assisted purchasing violates Shopee's
ToS and can get the account banned; checkout captcha/OTP may still need a
human. Use at your own risk.

## 2. First run: mint the challenge tokens

Shopee's WAF blocks non-browser traffic with error `90309999` unless the session
carries the `SPC_CDS`/`SPC_EC` cookies minted by its JS challenge. Your manual
login session (`backend/cookies.txt`) does **not** have them — mint them with a
real browser, headed first (a CAPTCHA may appear):

```bash
python -m backend.shopee_playwright --headed --force --wait 20
```

- Success: `✅ refreshed N cookies (SPC_CDS=yes, SPC_EC=yes)` and
  `backend/cookies_cache.json` is written.
- If a CAPTCHA appears, solve it inside the wait window.
- Then verify headless works too:

```bash
python -m backend.shopee_playwright --force --show-cookies
```

## 3. Verify health

```bash
curl http://127.0.0.1:8000/api/health
```

Expect (with playwright installed):

```json
{
  "cookie_status": "fresh",
  "has_spc_cds": true,
  "has_spc_ec": true,
  "playwright_available": true,
  "browser_available": true,
  "browser_mode": "auto",
  "auto_refresh_enabled": true,
  "refresh_failures": 0
}
```

`browser_available: true` means search/flash-sale go through the browser path.
Before the first mint you'll see `cookie_status: "missing"` — that is fine.
`has_cookies` refers to the manual `cookies.txt` session; `cookie_status` and
the token flags refer to the refresh cache (curl-fallback machinery).

## 4. Deploy

```bash
export SHOPEE_AUTO_REFRESH=1     # already the default; explicit for clarity
python backend/app.py
```

The backend then runs unattended: before every API call it refreshes the cache
when stale, and on a `90309999`/`429` response it force-refreshes once and
retries. Three consecutive refresh failures disable auto-refresh until restart
(the bot keeps working on the last good cookies — degradation, never a crash).

## 5. Endpoints

| Method | Path | Notes |
|---|---|---|
| GET | `/api/health` | Status above |
| POST | `/api/refresh-cookies` | `{"headless": false}` to watch. 502 = playwright/chromium missing, 409 = refresh already running |
| POST | `/api/cookies` | Store a manual session: `{"cookies": "a=1; b=2"}` |
| POST | `/api/reset-profile` | Close the browser + delete the profile; next request starts fresh (re-seeds from `cookies.txt`) |
| GET | `/api/search?q=...` | Search items |
| GET | `/api/flash_sale` | Flash-sale sessions + items + `cheapest` (top 20 items by price ascending) |
| GET | `/api/monitor` | Monitor status (`enabled`/`interval`/`fast_interval`/`max_price`) + `hot_items` + `auto_checkout` + `checkout` state (empty when disabled) |
| POST | `/api/monitor/settings` | Change monitor/auto-checkout settings at runtime — partial body `{"enabled": bool?, "interval": number?, "fast_interval": number?, "max_price": number?, "auto_checkout": bool?}`. 400 with an Indonesian message on invalid values; 200 with the applied `settings` + `auto_checkout` |
| POST | `/api/checkout` | Drive the browser to checkout for a hot item: `{"itemid": 1, "shopid": 2}`. Stops before "Buat Pesanan" — you click it in the window. 400 on missing ids; 200 with `ok:false` when busy or item unknown |
| GET | `/api/checkout/status` | Auto-checkout state (`idle`/`running`/`waiting_user`/`failed`) + item + message + `last_at` |

## 6. Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `SHOPEE_BROWSER_MODE` | `auto` | `auto`/`browser`/`curl` — when to use the browser path |
| `SHOPEE_HEADLESS` | `0` (browser client) / `1` (refresh) | `1` hides the browser window; headed is more WAF-proof |
| `SHOPEE_BROWSER_TIMEOUT` | `60` | Seconds to wait for the SPA's API responses |
| `SHOPEE_BROWSER_WALL_WAIT` | `90` | Extra wait when the captcha/verification wall appears |
| `SHOPEE_AUTO_REFRESH` | `1` | Auto-refresh on block. `0` disables |
| `SHOPEE_COOKIE_TTL` | `300` | Cache lifetime in seconds |
| `SHOPEE_REFRESH_ATTEMPTS` | `3` | Browser runs per refresh until tokens appear |
| `SHOPEE_MONITOR_ENABLED` | `0` | `1` turns on the flash-sale monitor (background thread) |
| `SHOPEE_MONITOR_INTERVAL` | `15` | Seconds between monitor polls — the normal cadence; keep ≥15 to avoid re-triggering the WAF |
| `SHOPEE_MONITOR_FAST_INTERVAL` | `3` | Seconds between monitor polls around session start times (within 30s before / 60s after a session start); validated 2-30 |
| `SHOPEE_MONITOR_MAX_PRICE` | `10000` | Rupiah threshold; items at or below this are flagged as "hot" |
| `SHOPEE_AUTOCHECKOUT_ENABLED` | `0` | `1` auto-triggers checkout for hot items (stops before the final "Buat Pesanan" click — you finish in the browser) |

## 7. Troubleshooting

- **`apt-get: command not found` from `playwright install --with-deps`** — you
  are on Fedora; drop `--with-deps` (`python -m playwright install chromium`).
  If the launch still fails with a missing shared library, install it with
  `sudo dnf install <lib>`.
- **`50309099`/`90309999` even with `cookie_status: fresh`** — re-mint with
  `--headed --force --wait 20`; some challenge variants only pass in a visible
  tab.
- **Health shows `playwright_available: false`** — the app is running under a
  Python that lacks playwright (venv mismatch, see Quick start).
- **No tokens after several headed runs** — the session itself may be flagged;
  log in to Shopee manually in Chrome, copy `cookies.txt` fresh, and re-mint.
- **CLI says `❌ no SPC_CDS/SPC_EC after N attempts`** — previous cookies were
  kept; run again headed with a longer `--wait`.
- **Browser path returns `blocked` with a captcha message** — the WAF flagged
  the IP/account (the same captcha appears in your normal browser). Solve it
  in the browser window (the bot auto-continues), or wait it out (hours to a
  day), or switch network (VPN/mobile hotspot). If the flag persists, delete
  the profile (`rm -rf backend/.browser-profile/`, or programmatically via
  `POST /api/reset-profile`) so the next run starts fresh.
- **Browser path returns `blocked` with a rate-limit message** — genuine
  rate-limiting; wait 5–10 minutes and retry.

## 8. Security

`backend/cookies.txt`, `backend/cookies_cache.json` and
`backend/.browser-profile/` contain live session credentials and are
git-ignored. They are never committed; re-capture them on any new machine.
