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
lazily for auto-refresh; if it runs under a different Python, `playwright_available`
stays `false` and auto-refresh silently disables.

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

Expect (after a successful mint):

```json
{
  "cookie_status": "fresh",
  "has_spc_cds": true,
  "has_spc_ec": true,
  "playwright_available": true,
  "auto_refresh_enabled": true,
  "refresh_failures": 0
}
```

Before the first mint you'll see `cookie_status: "missing"` — that is fine.
`has_cookies` refers to the manual `cookies.txt` session; `cookie_status` and
the token flags refer to the refresh cache.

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
| GET | `/api/search?q=...` | Search items |
| GET | `/api/flash_sale` | Flash-sale sessions + items |

## 6. Environment variables

| Variable | Default | Purpose |
|---|---|---|
| `SHOPEE_AUTO_REFRESH` | `1` | Auto-refresh on block. `0` disables |
| `SHOPEE_HEADLESS` | `1` | `0` shows the browser during refreshes |
| `SHOPEE_COOKIE_TTL` | `300` | Cache lifetime in seconds |
| `SHOPEE_REFRESH_ATTEMPTS` | `3` | Browser runs per refresh until tokens appear |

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

## 8. Security

`backend/cookies.txt` and `backend/cookies_cache.json` contain live session
credentials and are git-ignored. They are never committed; re-capture them on
any new machine.
