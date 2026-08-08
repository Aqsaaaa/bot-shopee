# shopee

Flutter UI + Python backend for Shopee flash-sale search and monitoring.

## Backend (`backend/`)

Flask API (port 8000) that talks to Shopee with a Chrome-impersonating TLS
stack (`curl_cffi`) and auto-refreshes the session when Shopee's JS challenge
blocks it.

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

Run tests (54 tests, hermetic — no real browser):

```bash
python -m pytest backend/ -q
```

The backend works without Playwright too — it just logs a warning and keeps
using the manually stored session (`backend/cookies.txt`). Auto-refresh is a
bonus, not a requirement. Manual session and challenge-token cache are git-ignored.

### Environment variables

| Variable                 | Default | Purpose                                                        |
|--------------------------|---------|----------------------------------------------------------------|
| `SHOPEE_AUTO_REFRESH`    | `1`     | Auto-refresh cookies (via Playwright) on 90309999/429 blocks. Set `0` to disable |
| `SHOPEE_HEADLESS`        | `1`     | Run the refresh browser headless. Set `0` to watch the challenge run |
| `SHOPEE_COOKIE_TTL`      | `300`   | Cookie-cache lifetime in seconds. Refreshes at most once per TTL |
| `SHOPEE_REFRESH_ATTEMPTS`| `3`     | Browser runs per refresh when the challenge tokens don't appear |

### API endpoints

| Method | Path                  | Purpose                                             |
|--------|-----------------------|-----------------------------------------------------|
| GET    | `/api/health`         | Cookie status (`fresh`/`stale`/`missing`/`unknown`), Playwright availability, `auto_refresh_enabled`, `refresh_failures`, ISO `last_refresh_at`, `last_refresh_age_seconds`, SPC_CDS/SPC_EC presence, cookie count |
| POST   | `/api/refresh-cookies`| Force a cookie refresh (`{"headless": false}` to watch). Blocks ~10-30s. 502 when playwright/chromium missing, 409 when a refresh is already running |
| POST   | `/api/cookies`        | Store a manually captured session (`{"cookies": "..."}`) |
| GET    | `/api/search?q=...`   | Search items (default sort: price ascending)        |
| GET    | `/api/flash_sale`     | Flash-sale sessions + items                         |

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
