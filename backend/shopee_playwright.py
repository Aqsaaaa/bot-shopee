"""Playwright-based cookie refresher for Shopee's JS challenge.

Shopee's WAF (error 90309999) only accepts sessions that carry the challenge
tokens minted by its JavaScript (SPC_CDS / SPC_EC). A plain HTTP client can
never produce those — a real browser must execute the challenge first. This
module launches Chromium, replays your existing session, lets the challenge
run, and saves every cookie from the browser context back into the cookie
file that shopee.py reads on every request.

Key functions
-------------
- refresh_shopee_cookies()   launch Chromium, run the challenge, save cookies
- refresh_if_needed()        refresh only when needed -> (result, did_refresh)
- needs_refresh()            True when the cached cookies need refreshing
- load_cookies()             load the cached session (or None)
- is_available()             True when playwright is importable

Integration with shopee.py is automatic when SHOPEE_AUTO_REFRESH=1 (default):
search()/flash_sale() pre-flight the cache before every API call and, if a
90309999/429 block is still detected, refresh once and retry a single time.
The refresh is NON-INTRUSIVE: if playwright or chromium is missing, or the
challenge cannot be solved, the bot keeps working with the previous cookies
and just logs the problem.

Lazy import
-----------
Importing this module never imports playwright. The playwright package is
pulled in only on the first actual refresh (or is_available() call) and the
result is cached for the process lifetime.

Installation
------------
    pip install playwright>=1.40.0
    python -m playwright install --with-deps chromium

CLI
---
    python backend/shopee_playwright.py [--headed] [--force] [--show-cookies] [--wait 8] [--json FILE]
    python -m backend.shopee_playwright --headed --force --wait 15 --show-cookies

Environment knobs
-----------------
    SHOPEE_HEADLESS=0           show the browser window (default: headless)
    SHOPEE_COOKIE_TTL=300       cache lifetime in seconds (default: 300)
    SHOPEE_REFRESH_ATTEMPTS=3   browser runs per refresh when tokens missing
"""

from __future__ import annotations

import json
import logging
import os
import sys
import threading
import time
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

try:
    import shopee  # reuse the existing cookie storage so nothing else changes
except ImportError:  # support `python -m backend.shopee_playwright` from repo root
    sys.path.insert(0, str(BASE_DIR))
    import shopee

logger = logging.getLogger("shopee.cookies")

DEFAULT_CACHE_PATH = BASE_DIR / "cookies_cache.json"
CACHE_TTL_SECONDS = int(os.environ.get("SHOPEE_COOKIE_TTL", "300"))

SHOPEE_DOMAIN = ".shopee.co.id"
SHOPEE_HOME = "https://shopee.co.id/"
SHOPEE_FLASH_SALE = "https://shopee.co.id/flash_sale"
CHALLENGE_TOKENS = ("SPC_CDS", "SPC_EC")

# Headless Chromium's default UA advertises "HeadlessChrome" — an instant WAF
# tell. Use a clean, current Chrome UA for the browsing context.
PLAYWRIGHT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# Strip the "automation" tell-tales: the blink feature flag and the
# navigator.webdriver property, which the JS challenge can fingerprint.
CHROMIUM_LAUNCH_ARGS = ("--disable-blink-features=AutomationControlled",)
STEALTH_INIT_SCRIPT = (
    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
)

# THE single refresh lock, shared across modules. shopee.py's _try_refresh()
# acquires the SAME instance before calling refresh_shopee_cookies(), so the
# auto path, the manual endpoint and the CLI all serialize on one lock. It is
# an RLock because _try_refresh holds it across the call to
# refresh_shopee_cookies(), which acquires it again for the busy check.
_REFRESH_LOCK = threading.RLock()

# Lazy playwright: imported once on first use, then cached.
_sync_playwright = None
_playwright_import_tried = False


def _get_sync_playwright():
    """Import playwright.sync_api once, lazily. Returns None when the package
    is not installed (the bot then keeps working without auto-refresh)."""
    global _sync_playwright, _playwright_import_tried
    if not _playwright_import_tried:
        _playwright_import_tried = True
        try:
            from playwright.sync_api import sync_playwright
            _sync_playwright = sync_playwright
        except ImportError:
            _sync_playwright = None
    return _sync_playwright


def is_available() -> bool:
    """True when playwright is importable, i.e. a refresh can actually run.
    (The chromium binary may still be missing — that fails at launch time.)"""
    return _get_sync_playwright() is not None


# ---------------------------------------------------------------------------
# Cookie shape conversion
# ---------------------------------------------------------------------------

def normalize_cookies(source) -> list[dict]:
    """Accept the session in any shape we use and return browser-format
    cookie dicts (name/value/domain/path) ready for context.add_cookies().

    - str   -> Cookie-header string ("a=1; b=2"), the format cookies.txt holds
    - dict  -> {cookie_name: value} map
    - list  -> browser-format dicts, missing domain/path defaulted
    """
    if isinstance(source, str):
        out = []
        for part in source.split(";"):
            if "=" not in part:
                continue
            name, value = part.split("=", 1)
            if not name.strip():
                continue
            out.append(
                {"name": name.strip(), "value": value.strip(),
                 "domain": SHOPEE_DOMAIN, "path": "/"}
            )
        return out
    if isinstance(source, dict):
        return [
            {"name": name, "value": value, "domain": SHOPEE_DOMAIN, "path": "/"}
            for name, value in source.items()
            if isinstance(value, str) and value
        ]
    if isinstance(source, list):
        out = []
        for c in source:
            if not isinstance(c, dict) or not c.get("name"):
                continue
            out.append(
                {
                    "name": c["name"],
                    "value": c.get("value", ""),
                    "domain": c.get("domain") or SHOPEE_DOMAIN,
                    "path": c.get("path") or "/",
                }
            )
        return out
    raise TypeError(f"unsupported cookie source: {type(source).__name__}")


def _cookies_to_string(cookies: list[dict]) -> str:
    """Browser cookie list -> Cookie-header string for shopee.py's _headers()."""
    return "; ".join(
        f"{c['name']}={c['value']}" for c in cookies if c.get("value")
    )


def _has_tokens(cookies: list[dict]) -> bool:
    """True when both challenge tokens are present with non-empty values."""
    return all(
        any(c.get("name") == token and c.get("value") for c in cookies)
        for token in CHALLENGE_TOKENS
    )


def _seed_cookies(cookie_source) -> list[dict]:
    """Cookies to inject: the caller's source, else the current cookies.txt."""
    if cookie_source is None:
        cookie_source = shopee._load_cookies()
    return normalize_cookies(cookie_source)


# ---------------------------------------------------------------------------
# Cache (JSON, atomic writes, TTL + challenge-token checks)
# ---------------------------------------------------------------------------

def _load_cache(path: Path) -> dict | None:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except json.JSONDecodeError:
        logger.warning("⚠️ cache file %s is corrupt — will refresh fresh", path)
        return None
    except OSError:
        return None
    return data if isinstance(data, dict) else None


def load_cookies(cache_path: str | Path | None = None) -> dict | None:
    """Load the cached session from disk: {"saved_at", "cookies",
    "cookie_string"}, or None when the cache is missing or corrupt."""
    path = Path(cache_path) if cache_path else DEFAULT_CACHE_PATH
    return _load_cache(path)


def _write_cache(path: Path, cookies: list[dict], cookie_string: str) -> float:
    """Persist the cache atomically; returns the saved_at timestamp."""
    saved_at = time.time()
    payload = {
        "saved_at": saved_at,
        "cookies": cookies,
        "cookie_string": cookie_string,
    }
    tmp = path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f)
    os.replace(tmp, path)  # atomic: a crash mid-write can't corrupt the cache
    return saved_at


def needs_refresh(cache_path: str | Path | None = None) -> bool:
    """True when the cached cookies are missing, stale, or lack the
    SPC_CDS/SPC_EC challenge tokens (by name AND non-empty value).

    O(1)-ish: reads one small JSON file (a few KB) and compares the saved
    timestamp — no network, no browser."""
    path = Path(cache_path) if cache_path else DEFAULT_CACHE_PATH
    data = _load_cache(path)
    if data is None:
        return True
    if time.time() - float(data.get("saved_at", 0)) > CACHE_TTL_SECONDS:
        return True
    cookies = data.get("cookies") or []
    return not _has_tokens(cookies)


# ---------------------------------------------------------------------------
# The refresh itself
# ---------------------------------------------------------------------------

def _headless_default() -> bool:
    return os.environ.get("SHOPEE_HEADLESS", "1") != "0"


def _attempts_default() -> int:
    return int(os.environ.get("SHOPEE_REFRESH_ATTEMPTS", "3"))


def _build_summary(
    cookies: list[dict],
    saved_at: float | None,
    persisted: bool,
    from_cache: bool = False,
    busy: bool = False,
) -> dict:
    """Uniform result shape consumed by shopee.py, app.py and the CLI.
    `status` is a short human/machine string derived from the flags:
    "refreshed", "cached", "busy" or "failed"."""
    cookie_string = _cookies_to_string(cookies)
    if busy:
        status = "busy"
    elif from_cache:
        status = "cached"
    elif persisted:
        status = "refreshed"
    else:
        status = "failed"
    return {
        "saved_at": saved_at,
        "cookies": cookies,
        "cookie_dict": {c.get("name"): c.get("value") for c in cookies if c.get("value")},
        "cookie_string": cookie_string,
        "has_spc_cds": any(c.get("name") == "SPC_CDS" and c.get("value") for c in cookies),
        "has_spc_ec": any(c.get("name") == "SPC_EC" and c.get("value") for c in cookies),
        "persisted": persisted,
        "from_cache": from_cache,
        "busy": busy,
        "status": status,
    }


def _run_challenge(
    headless: bool, wait_seconds: int, page_timeout_ms: int, seeds: list[dict]
) -> list[dict]:
    """One browser run: inject the session, load the pages, let the JS
    challenge run, and return every cookie from the context. If the
    flash-sale page fails to load, fall back to the homepage — the challenge
    script runs there too."""
    sync_playwright = _get_sync_playwright()
    with sync_playwright() as p:
        try:
            browser = p.chromium.launch(
                headless=headless, args=list(CHROMIUM_LAUNCH_ARGS)
            )
        except Exception as e:
            raise RuntimeError(
                "could not launch Chromium — run "
                f"`python -m playwright install --with-deps chromium` ({e})"
            ) from e
        try:
            context = browser.new_context(
                locale="id-ID",
                timezone_id="Asia/Jakarta",
                viewport={"width": 1366, "height": 768},
                user_agent=PLAYWRIGHT_UA,
            )
            context.add_init_script(STEALTH_INIT_SCRIPT)
            if seeds:
                context.add_cookies(seeds)
            page = context.new_page()
            # The challenge script usually boots on the root document; landing
            # there first, then on the flash-sale page, is more reliable than
            # a direct deep link.
            flash_sale_ok = True
            for label, url, settle in (
                ("home", SHOPEE_HOME, 2.0),
                ("flash sale", SHOPEE_FLASH_SALE, float(wait_seconds)),
            ):
                try:
                    logger.info("navigating to %s (%s)", label, url)
                    # wait_until="commit": the WAF challenge page never fires
                    # domcontentloaded, which made goto hang forever. "commit"
                    # resolves as soon as the server responds; the challenge
                    # JS runs during the settle window below.
                    page.goto(url, wait_until="commit", timeout=page_timeout_ms)
                except Exception as e:
                    logger.warning("⚠️ navigation to %s failed (%s)", url, e)
                    if label == "flash sale":
                        flash_sale_ok = False
                logger.info("settling %ss to let the JS challenge mint tokens…", settle)
                time.sleep(settle)
            if not flash_sale_ok:
                # Fallback: the challenge also runs on the homepage.
                logger.info("↩️ flash-sale page failed — waiting on the homepage instead")
                try:
                    page.goto(SHOPEE_HOME, wait_until="commit", timeout=page_timeout_ms)
                except Exception as e:
                    logger.warning("⚠️ homepage fallback failed (%s) — continuing", e)
                time.sleep(float(wait_seconds))
            return context.cookies()
        finally:
            browser.close()


def refresh_shopee_cookies(
    cookie_source=None,
    headless: bool | None = None,
    wait_seconds: int = 8,
    force_refresh: bool = False,
    max_attempts: int | None = None,
    page_timeout_ms: int = 45000,
    cache_path: str | Path | None = None,
    attempt_gap_s: float = 2.0,
) -> dict:
    """Refresh the Shopee session through a real browser.

    - Skips the browser entirely (returns the cached cookies) unless
      force_refresh=True or the cache is stale/missing challenge tokens.
    - Runs the browser up to max_attempts times (SHOPEE_REFRESH_ATTEMPTS by
      default, 3) until SPC_CDS/SPC_EC are minted. If they never appear, the
      previous cookies are kept untouched (persisted=False) and an error is
      logged — the bot stays functional.
    - Refuses to run two browsers at once (busy=True if one is in flight).

    Returns a _build_summary() dict with cookies, token flags and status.
    """
    if max_attempts is None:
        max_attempts = _attempts_default()

    path = Path(cache_path) if cache_path else DEFAULT_CACHE_PATH

    if not force_refresh and not needs_refresh(path):
        cached = _load_cache(path) or {}
        cached_cookies = cached.get("cookies") or []
        logger.info(
            "✅ cookie cache is fresh (TTL %ss) — skipping browser refresh",
            CACHE_TTL_SECONDS,
        )
        return _build_summary(
            cached_cookies, cached.get("saved_at"), persisted=False, from_cache=True
        )

    if _get_sync_playwright() is None:
        raise RuntimeError(
            "playwright is not installed — run: pip install playwright "
            "&& python -m playwright install chromium"
        )

    if not _REFRESH_LOCK.acquire(blocking=False):
        logger.warning("⚠️ another cookie refresh is already in progress")
        return _build_summary([], None, persisted=False, busy=True)

    seeds = _seed_cookies(cookie_source)
    headless = _headless_default() if headless is None else bool(headless)
    cookies: list[dict] = []
    try:
        for attempt in range(1, max_attempts + 1):
            logger.info(
                "🔄 launching Chromium (headless=%s) — attempt %d/%d",
                headless, attempt, max_attempts,
            )
            cookies = _run_challenge(headless, wait_seconds, page_timeout_ms, seeds)
            if _has_tokens(cookies):
                break
            logger.warning(
                "⚠️ attempt %d/%d did not mint challenge tokens", attempt, max_attempts
            )
            if attempt < max_attempts:
                time.sleep(attempt_gap_s)
    finally:
        _REFRESH_LOCK.release()

    if not _has_tokens(cookies):
        logger.error(
            "❌ no %s/%s after %d attempts — keeping the previous cookies",
            *CHALLENGE_TOKENS, max_attempts,
        )
        return _build_summary(cookies, None, persisted=False)

    cookie_string = _cookies_to_string(cookies)
    saved_at = _write_cache(path, cookies, cookie_string)
    shopee.save_cookies(cookie_string)  # shopee.py reads this on every request
    logger.info("✅ refreshed %d cookies (SPC_CDS=yes, SPC_EC=yes) -> %s", len(cookies), path)
    return _build_summary(cookies, saved_at, persisted=True)


def refresh_if_needed(
    cookie_source=None,
    cache_path: str | Path | None = None,
    force_refresh: bool = False,
    **refresh_kwargs,
) -> tuple[dict, bool]:
    """Refresh only when needed (stale/missing/token-less cache), unless
    force_refresh=True bypasses the check.

    Returns (result, did_refresh): result is the _build_summary() dict
    (cookies, cookie_dict, cookie_string, token flags, status); did_refresh is
    True when a browser refresh was actually attempted (not when the result
    was served from a fresh cache)."""
    path = Path(cache_path) if cache_path else DEFAULT_CACHE_PATH
    if not force_refresh and not needs_refresh(path):
        cached = _load_cache(path) or {}
        logger.info(
            "✅ cookie cache is fresh (TTL %ss) — skipping refresh", CACHE_TTL_SECONDS
        )
        return (
            _build_summary(
                cached.get("cookies") or [],
                cached.get("saved_at"),
                persisted=False,
                from_cache=True,
            ),
            False,
        )
    result = refresh_shopee_cookies(
        cookie_source=cookie_source,
        cache_path=path,
        force_refresh=force_refresh,
        **refresh_kwargs,
    )
    return result, True


# ---------------------------------------------------------------------------
# Standalone CLI
#   python backend/shopee_playwright.py [--headed] [--force] [--show-cookies]
# ---------------------------------------------------------------------------

def main() -> None:
    import argparse

    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    parser = argparse.ArgumentParser(
        description="Refresh Shopee session cookies via Chromium"
    )
    parser.add_argument("--headed", action="store_true", help="show the browser window")
    parser.add_argument(
        "--force",
        action="store_true",
        help="bypass the cache and always run the browser, even when it is fresh",
    )
    parser.add_argument(
        "--show-cookies",
        action="store_true",
        help="print the extracted cookies as name=value lines (includes values)",
    )
    parser.add_argument(
        "--wait", type=int, default=8, help="seconds per attempt for the JS challenge"
    )
    parser.add_argument("--json", default=str(DEFAULT_CACHE_PATH), help="cache file path")
    args = parser.parse_args()

    try:
        result = refresh_shopee_cookies(
            headless=not args.headed,
            wait_seconds=args.wait,
            cache_path=args.json,
            force_refresh=args.force,
        )
    except KeyboardInterrupt:
        logger.warning("⚠️ interrupted — previous cookies were kept untouched")
        sys.exit(130)
    except RuntimeError as e:
        logger.error("❌ %s", e)
        sys.exit(1)

    print(
        json.dumps(
            {
                "count": len(result["cookies"]),
                "status": result["status"],
                "has_spc_cds": result["has_spc_cds"],
                "has_spc_ec": result["has_spc_ec"],
                "persisted": result["persisted"],
                "from_cache": result["from_cache"],
                "busy": result["busy"],
            },
            indent=2,
        )
    )
    if args.show_cookies and result.get("cookies"):
        print("cookies:")
        for c in result["cookies"]:
            print(f"  {c['name']}={c['value']}")


if __name__ == "__main__":
    main()
