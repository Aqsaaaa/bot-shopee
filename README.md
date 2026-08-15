# shopee

Flutter UI + Python backend for Shopee flash-sale search and monitoring.

## Backend (`backend/`)

Flask API (port 8000) that talks to Shopee. Primary path: a **real headed
browser** (persistent profile, your logged-in session) whose own API calls are
captured via response interception — Shopee's WAF sees a genuine browser, not
a bot. Fallback path: `curl_cffi` (Chrome-impersonating TLS) with automatic
session refresh when Shopee's JS challenge blocks it.

### Setup

Use the project venv so the Flask app, the tests and Playwright all share one
Python environment (the app must import `playwright` for auto-refresh to work):

```bash
cd backend
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

# Browser for cookie auto-refresh. Debian/Ubuntu:
python -m playwright install --with-deps chromium
# Fedora/other apt-less distros: `--with-deps` needs apt-get, so just download
# the browser and install any missing libraries via dnf if the launch fails:
python -m playwright install chromium

python app.py   # serves 127.0.0.1:8000
```

Run tests (hermetic — no real browser):

```bash
python -m pytest backend/ -q
```

The backend works without Playwright too — it just logs a warning and keeps
using the curl_cffi path with the manually stored session
(`backend/cookies.txt`). The browser is a bonus, not a requirement. Manual
session and browser profile are git-ignored.

### Browser-first routing

By default (`SHOPEE_BROWSER_MODE=auto`) uncached requests go through a real
headed Chromium with a persistent profile (`backend/.browser-profile/`):

```
request to /api/search or /api/flash_sale
        │
        ▼
 cache hit? ──yes──▶ return cached result (no Shopee traffic)
        │no
        ▼
 browser available? (playwright installed && mode != curl)
        │yes                                          │no
        ▼                                             ▼
 open profile browser → navigate to the real page →   curl_cffi path
 capture the SPA's own API responses (interception)   (auto-refresh, below)
        │
        ▼
 90309999/captcha wall? ──yes──▶ wait up to SHOPEE_BROWSER_WALL_WAIT,
        │no                       auto-continue once the user solves it
        ▼
 normalize → cache → return
```

- **Profile & cookies**: the profile is seeded from `backend/cookies.txt`
  (kept in sync with the app's `/api/cookies`), and re-seeds automatically
  whenever `cookies.txt` is newer than the last seed.
- **Reset**: `POST /api/reset-profile` is the explicit clean slate — it
  closes the browser and deletes the profile; the next request starts fresh
  (re-seeds from `cookies.txt`).
- **Headed by default**: `SHOPEE_HEADLESS=0` is the browser client's default
  because Shopee's WAF flags headless Chromium. The verification wall is
  detected by URL (`verify/traffic`, `captcha`); the bot waits and continues
  automatically once you solve it in the window.
- **Flash sale** is captured in two phases (sessions → itemids + items), so a
  partial capture still returns what the SPA loaded.
- **Sorting**: the SPA ignores URL sort params, so browser results are sorted
  client-side (price / sales / recency) to keep the API contract.
- Browser exceptions fall back to the curl_cffi path; a detected block returns
  an honest 429-style `{"error": "blocked"}` result instead.

### Environment variables

| Variable                 | Default | Purpose                                                        |
|--------------------------|---------|----------------------------------------------------------------|
| `SHOPEE_BROWSER_MODE`    | `auto`  | `auto`/`browser`/`curl` — when to use the browser path |
| `SHOPEE_HEADLESS`        | `0` (browser client) / `1` (refresh) | `1` hides the browser window; headed is more WAF-proof |
| `SHOPEE_BROWSER_TIMEOUT` | `60`    | Seconds to wait for the SPA's API responses before giving up |
| `SHOPEE_BROWSER_WALL_WAIT` | `90`  | Extra seconds to wait when the traffic-verification/captcha wall appears |
| `SHOPEE_AUTO_REFRESH`    | `1`     | Auto-refresh cookies (via Playwright) on 90309999/429 blocks. Set `0` to disable |
| `SHOPEE_COOKIE_TTL`      | `300`   | Cookie-cache lifetime in seconds. Refreshes at most once per TTL |
| `SHOPEE_REFRESH_ATTEMPTS`| `3`     | Browser runs per refresh when the challenge tokens don't appear |
| `SHOPEE_MONITOR_ENABLED` | `0`     | `1` turns on the flash-sale monitor (background thread) |
| `SHOPEE_MONITOR_INTERVAL`| `15`    | Seconds between monitor polls of the flash sale (the "normal" cadence) |
| `SHOPEE_MONITOR_FAST_INTERVAL` | `3` | Seconds between monitor polls **around session start times** (within 30s before / 60s after a session start) — gimmick items sell out in seconds, so the monitor speeds up there and falls back to the normal interval otherwise |
| `SHOPEE_MONITOR_MAX_PRICE` | `10000` | Rupiah threshold — items at or below this are flagged as "hot" |
| `SHOPEE_AUTOCHECKOUT_ENABLED` | `0` | `1` auto-triggers checkout for hot items (stops before the final "Buat Pesanan" click — you finish in the browser) |

The monitor extracts the flash-sale session start times from the captured
`get_all_sessions` body and polls at `SHOPEE_MONITOR_FAST_INTERVAL` (default
3s) whenever a session is about to start (within 30s) or has just started
(within 60s); otherwise it polls at `SHOPEE_MONITOR_INTERVAL` (default 15s).

### API endpoints

| Method | Path                  | Purpose                                             |
|--------|-----------------------|-----------------------------------------------------|
| GET    | `/api/health`         | Cookie status (`fresh`/`stale`/`missing`/`unknown`), Playwright availability, `browser_available`/`browser_mode`, `auto_refresh_enabled`, `refresh_failures`, ISO `last_refresh_at`, `last_refresh_age_seconds`, SPC_CDS/SPC_EC presence, cookie count |
| POST   | `/api/refresh-cookies`| Force a cookie refresh (`{"headless": false}` to watch). Blocks ~10-30s. 502 when playwright/chromium missing, 409 when a refresh is already running |
| POST   | `/api/cookies`        | Store a manually captured session (`{"cookies": "..."}`) |
| POST   | `/api/reset-profile`  | Close the browser and delete the profile (`backend/.browser-profile/`) so the next request starts fresh (re-seeds from `cookies.txt`) |
| GET    | `/api/search?q=...`   | Search items (default sort: price ascending)        |
| GET    | `/api/flash_sale`     | Flash-sale sessions + items + `cheapest` (top 20 items by price ascending) |
| GET    | `/api/monitor`        | Flash-sale monitor status (`enabled`/`interval`/`fast_interval`/`max_price`) + `hot_items` + `auto_checkout` + `checkout` state (empty when disabled) |
| POST   | `/api/monitor/settings`| Change monitor/auto-checkout settings at runtime — partial body `{"enabled": bool?, "interval": number?, "fast_interval": number?, "max_price": number?, "auto_checkout": bool?}`. 400 with an Indonesian message on invalid values (interval 5-3600s, fast_interval 2-30s, max_price >0 and ≤100.000.000); 200 with the applied `settings` + `auto_checkout` |
| POST   | `/api/checkout`       | Drive the browser to the checkout page for a hot item (`{"itemid": int, "shopid": int}`) — STOPS before the final "Buat Pesanan" click; the user clicks it in the browser window. 400 on missing ids, 200 with `ok:false` when busy/item unknown |
| GET    | `/api/checkout/status`| Auto-checkout state (`idle`/`running`/`waiting_user`/`failed`) + item + message + `last_at` |

### Auto-checkout (stops before the final click)

`POST /api/checkout` (or the monitor with `SHOPEE_AUTOCHECKOUT_ENABLED=1`)
drives the browser to the item's checkout page and **stops**: it navigates to
the product page, clicks "Beli Sekarang", waits for the checkout URL, and
returns with state `waiting_user` — the executor is freed and **you** click
"Buat Pesanan" in the browser window to place the order. The final click is
deliberately never automated.

- The order uses the account's **default address and payment method** — make
  sure ShopeePay balance (or COD) and the default address are set before
  triggering.
- Price safety: `trigger_checkout` refuses items above the monitor's
  `SHOPEE_MONITOR_MAX_PRICE`; the price comes from the monitor's seconds-fresh
  data, never parsed from the DOM.
- The Flutter Monitor card shows the checkout state (green `waiting_user` /
  red `failed`) and tapping a hot item triggers checkout.
- **ToS / ban risk**: bot-assisted purchasing violates Shopee's ToS and can
  get the account banned; checkout captcha/OTP may still require a human.
  Use at your own risk, on an account you can afford to lose.

### How auto-refresh works

```
request to /api/search or /api/flash_sale
        │
        ▼
 cache hit? ──yes──▶ return cached result (no Shopee traffic)
        │no
        ▼
 _ensure_fresh_cookies(): cache stale or SPC_CDS/SPC_EC missing?
        │yes
        ▼
 Playwright: inject cookies → shopee.co.id → /flash_sale → wait 8s
        │ tokens minted?        │ no, retried up to SHOPEE_REFRESH_ATTEMPTS
        ▼ yes                   ▼ still no
 save cookies + cache    keep previous cookies (persisted=False), log ❌
        │
        ▼
 curl_cffi API call ──90309999 or 429?──yes──▶ force refresh once
        │no                                      │ retry once after 2s
        ▼                                        ▼
 return result                          3 consecutive failures?
                                              │yes
                                              ▼
                                     auto-refresh disabled until restart ❌
```

1. Before every uncached API call, `shopee.py` checks the cookie cache
   (`backend/cookies_cache.json`, TTL configurable). Stale or missing
   SPC_CDS/SPC_EC tokens trigger a browser refresh first.
2. If Shopee still answers 90309999 or HTTP 429, the session is force-refreshed
   once (Chromium loads the page, the JS challenge mints new tokens) and the
   request retries a single time after a 2s settle.
3. Failures are counted: 3 consecutive refresh failures disable auto-refresh
   until the backend is restarted. Busy/races don't count. The previous
   cookies are always kept, so the bot keeps working on stale-but-manual
   sessions.

The module is NON-INTRUSIVE: importing `shopee_playwright` never imports
playwright (lazy), and any refresh failure just logs — the bot keeps working
with the last good cookies.

### Debugging the challenge

Headless runs usually mint the tokens, but some challenge variants need a
visible tab or manual CAPTCHA:

```bash
python -m backend.shopee_playwright --headed --force --wait 20   # watch the browser, force a run
python -m backend.shopee_playwright --force --show-cookies       # refresh + print cookie values
python -m backend.shopee_playwright --headed --wait 15 --show-cookies --json cookies_cache.json
```

Programmatic use:

```python
from shopee_playwright import refresh_if_needed, needs_refresh, load_cookies

result, did_refresh = refresh_if_needed()     # (summary_dict, bool)
print(result["has_spc_cds"], result["has_spc_ec"], len(result["cookies"]))
print(needs_refresh())                        # True when a refresh is due
print(load_cookies())                         # cached session or None
```

Check the result with `GET /api/health` — `cookie_status` should be `fresh`
and both token flags true.

---

## Flutter app

The Flutter UI on top of the backend. Standard starting points:

- [Learn Flutter](https://docs.flutter.dev/get-started/learn-flutter)
- [Write your first Flutter app](https://docs.flutter.dev/get-started/codelab)
- [Flutter learning resources](https://docs.flutter.dev/reference/learning-resources)

For help getting started with Flutter development, view the
[online documentation](https://docs.flutter.dev/), which offers tutorials,
samples, guidance on mobile development, and a full API reference.
