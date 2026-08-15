"""Browser-based Shopee API client using response interception.

Why this exists
---------------
Shopee's WAF (error 90309999, /verify/traffic/error?type=4) blocks every
non-browser client — curl_cffi included — because /api/v4/* calls require
signature headers (af-ac-enc-dat, x-sap-ri, x-sap-sec, ...) minted by
Shopee's obfuscated frontend SDK. Those signatures cannot be reproduced
offline, and even a hand-rolled fetch() from inside the page is rejected.

The only known-working pattern (confirmed by shopee-mcp, ScrapeBadger and
live tests on shopee.co.id): keep a real logged-in browser session, let the
site's own JavaScript make the API calls by navigating to real pages, and
intercept the responses via page.on("response"). The frontend SDK mints the
signatures automatically, so the requests are indistinguishable from a real
user's.

How to use
----------
The browser runs HEADED by default (Shopee detects headless Chromium; on a
server use `xvfb-run -a python backend/app.py`). The session lives in a
persistent profile directory (backend/.browser-profile/) — on the first run
the manual session from cookies.txt is seeded; if it has expired, log in
manually once in the browser window and the profile keeps the session.

Lazy import: importing this module never imports playwright.
"""

from __future__ import annotations

import logging
import os
import shutil
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import quote

BASE_DIR = Path(__file__).resolve().parent

try:
    import shopee  # reuse cookie storage, blocked-detection, normalization
except ImportError:  # pragma: no cover - same bootstrap as shopee_playwright
    sys.path.insert(0, str(BASE_DIR))
    import shopee

logger = logging.getLogger("shopee.browser")

DEFAULT_PROFILE_DIR = BASE_DIR / ".browser-profile"
# Marker file inside the profile dir: records the cookies.txt mtime at the
# last seed, so a newer cookies.txt (user inserted a new session via the app)
# triggers a re-seed instead of leaving a stale session in the browser.
SEED_MARKER = ".seeded_cookies_mtime"
# Headed by default: Shopee's WAF flags headless Chromium. Set SHOPEE_HEADLESS=1
# to test headless (results are less reliable).
HEADLESS = os.environ.get("SHOPEE_HEADLESS", "0") == "1"
# How long to wait for the SPA to fire the intercepted API responses.
# 60s default: the first search after a cold browser start can fire 90s+
# late (SPA warm-up), so 30s was too tight.
CAPTURE_TIMEOUT_SECONDS = float(os.environ.get("SHOPEE_BROWSER_TIMEOUT", "60"))

# How long to wait for the traffic-verification wall to pass (auto-pass or
# the user solving the captcha in the browser window).
WALL_WAIT_SECONDS = float(os.environ.get("SHOPEE_BROWSER_WALL_WAIT", "90"))

SHOPEE_BASE = "https://shopee.co.id"
SEARCH_PATTERN = "api/v4/search/search_items"
FLASH_SALE_PATTERNS = (
    "api/v4/flash_sale/get_all_sessions",
    "api/v4/flash_sale/get_all_itemids",
    "api/v4/flash_sale/flash_sale_batch_get_items",
)

# Same anti-automation flags as shopee_playwright.py — the browser must not
# look like a bot to the WAF or the SPA never runs properly.
CHROMIUM_LAUNCH_ARGS = ("--disable-blink-features=AutomationControlled",)
STEALTH_INIT_SCRIPT = (
    "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"
)
PLAYWRIGHT_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)

# Lazy playwright: imported once on first use, then cached.
_sync_playwright = None
_playwright_import_tried = False


def _get_sync_playwright():
    """Import playwright.sync_api once, lazily. Returns None when the package
    is not installed (the bot then keeps working via the curl_cffi path)."""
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
    """True when playwright is importable, i.e. the browser client can run.
    (The chromium binary may still be missing — that fails at launch time.)"""
    return _get_sync_playwright() is not None


class BrowserClient:
    """Persistent logged-in browser that fetches Shopee data the way the real
    frontend does: navigate to a real page and intercept the API responses.

    Thread-safe: all operations serialize on one lock, so concurrent Flask
    requests share a single browser and never launch two at once."""

    def __init__(
        self,
        profile_dir: str | Path | None = None,
        headless: bool | None = None,
        timeout: float | None = None,
    ):
        self._profile_dir = Path(profile_dir) if profile_dir else DEFAULT_PROFILE_DIR
        self._headless = HEADLESS if headless is None else headless
        self._timeout = CAPTURE_TIMEOUT_SECONDS if timeout is None else timeout
        self._lock = threading.RLock()
        self._playwright = None
        self._context = None
        self._page = None
        self._captured: dict[str, dict] = {}
        self._wall_detected = False
        # Playwright's sync API is thread-affine: every object must be used
        # from the thread that created it. Flask serves requests from many
        # threads, so ALL browser work runs on this single worker thread.
        self._executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="shopee-browser"
        )

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Launch the persistent browser session; seed cookies from
        cookies.txt on the first run and whenever cookies.txt is newer than
        the last seed (the user inserted a new session via the app). A
        manually re-logged-in profile is never clobbered by an older
        cookies.txt."""
        with self._lock:
            if self._context is not None:
                return
            sync_playwright = _get_sync_playwright()
            if sync_playwright is None:
                raise RuntimeError(
                    "playwright is not installed — run: "
                    "pip install playwright && python -m playwright install chromium"
                )
            first_run = not self._profile_dir.exists()
            # sync_playwright() returns a context manager; .start() yields the
            # long-lived Playwright object (which owns .chromium and .stop()).
            self._playwright = sync_playwright().start()
            try:
                self._context = self._playwright.chromium.launch_persistent_context(
                    str(self._profile_dir),
                    headless=self._headless,
                    locale="id-ID",
                    timezone_id="Asia/Jakarta",
                    viewport={"width": 1366, "height": 768},
                    user_agent=PLAYWRIGHT_UA,
                    args=list(CHROMIUM_LAUNCH_ARGS),
                )
            except Exception as e:
                try:
                    self._playwright.stop()
                except Exception:  # pragma: no cover - teardown noise
                    pass
                self._playwright = None
                raise RuntimeError(
                    "could not launch Chromium — run "
                    f"`python -m playwright install chromium` ({e})"
                ) from e
            self._context.add_init_script(STEALTH_INIT_SCRIPT)
            self._page = (
                self._context.pages[0]
                if self._context.pages
                else self._context.new_page()
            )
            # Context-level interception: fires for EVERY page in the browser
            # (restored session pages, popups, redirects) — a page-level
            # handler can silently miss events if the SPA runs in a page we
            # didn't attach to.
            self._context.on("response", self._on_response)
            if first_run or self._cookies_changed_since_seed():
                self._seed_cookies()
            logger.info(
                "✅ browser session started (profile=%s, headless=%s)",
                self._profile_dir, self._headless,
            )

    def _cookies_file_mtime(self) -> float | None:
        try:
            return os.path.getmtime(shopee.COOKIES_FILE)
        except OSError:
            return None

    def _cookies_changed_since_seed(self) -> bool:
        """True when cookies.txt was modified after the last seed — the user
        inserted a new session via the app, so the profile must re-seed."""
        marker = self._profile_dir / SEED_MARKER
        try:
            seeded_at = float(marker.read_text().strip())
        except (OSError, ValueError):
            return True  # never seeded (or marker corrupt) -> seed
        mtime = self._cookies_file_mtime()
        return mtime is not None and mtime > seeded_at

    def _seed_cookies(self) -> None:
        """Inject the manual session from cookies.txt into the profile, and
        remember what we seeded from so a newer cookies.txt re-seeds."""
        cookie_str = shopee._load_cookies()
        seeds = []
        for part in cookie_str.split(";"):
            if "=" not in part:
                continue
            name, value = part.split("=", 1)
            if name.strip():
                seeds.append(
                    {"name": name.strip(), "value": value.strip(),
                     "domain": ".shopee.co.id", "path": "/"}
                )
        if not seeds:
            return
        try:
            self._context.add_cookies(seeds)
            logger.info("✅ seeded %d cookies from cookies.txt", len(seeds))
        except Exception as e:  # pragma: no cover - browser-side failure
            logger.warning("⚠️ cookie seeding failed: %s", e)
            return
        mtime = self._cookies_file_mtime()
        if mtime is not None:
            try:
                (self._profile_dir / SEED_MARKER).write_text(str(mtime))
            except OSError:  # pragma: no cover - profile dir vanished
                pass

    def close(self) -> None:
        """Shut the browser down. Safe to call from any thread (the actual
        teardown runs on the browser worker thread)."""
        return self._executor.submit(self._close_sync).result()

    def _close_sync(self) -> None:
        """Teardown — must run on the browser worker thread."""
        with self._lock:
            if self._context is not None:
                try:
                    self._context.close()
                except Exception:  # pragma: no cover - already torn down
                    pass
                self._context = None
                self._page = None
            if self._playwright is not None:
                try:
                    self._playwright.stop()
                except Exception:  # pragma: no cover
                    pass
                self._playwright = None

    def restart(self) -> None:
        """Close and relaunch — used once after a browser crash. Runs on the
        browser worker thread (only called from inside browser operations)."""
        self._close_sync()
        self.start()

    # ------------------------------------------------------------------
    # Response interception
    # ------------------------------------------------------------------

    def _on_response(self, response) -> None:
        """Playwright response handler: store any body matching a known API
        pattern. Runs on the browser event thread; the dict is GIL-safe."""
        url = getattr(response, "url", "")
        status = getattr(response, "status", "?")
        # Every Shopee API response is logged — if the SPA's endpoints drift
        # from our patterns, the real URLs show up here.
        if "api/" in url:
            logger.info("📡 %s (HTTP %s)", url, status)
        for pattern in (SEARCH_PATTERN,) + FLASH_SALE_PATTERNS:
            if pattern in url:
                try:
                    body = response.json()
                except Exception as e:
                    logger.warning("⚠️ could not read JSON body from %s: %s", url, e)
                    return
                if isinstance(body, dict):
                    if body.get("error"):
                        # The WAF often answers error bodies with HTTP 200 —
                        # log loudly so a capture that normalizes to an empty
                        # result is never mistaken for a real empty page.
                        logger.warning(
                            "⚠️ captured API error %s from %s",
                            body.get("error"), url,
                        )
                    self._captured[pattern] = body
                return

    def _wait_for(self, patterns: tuple[str, ...], deadline: float) -> dict[str, dict] | None:
        """Poll until every pattern has been captured or the deadline passes.

        Uses page.wait_for_timeout() instead of time.sleep(): Playwright's
        sync API only dispatches page.on("response") callbacks while a
        Playwright API call is running — a plain sleep starves the event
        loop and the handler never fires."""
        while time.time() < deadline:
            if all(p in self._captured for p in patterns):
                return {p: self._captured[p] for p in patterns}
            self._page.wait_for_timeout(500)
        missing = [p for p in patterns if p not in self._captured]
        logger.warning("⚠️ timed out waiting for API responses: %s", missing)
        return None

    def _check_wall(self, deadline: float) -> float:
        """After navigation, detect the traffic-verification wall and extend
        the deadline so the user has time to solve a captcha in the window.
        The capture loop then auto-continues the moment the wall passes."""
        try:
            page_url = self._page.url
            logger.info("📍 page URL after navigation: %s", page_url)
            if "verify/traffic" in page_url or "captcha" in page_url.lower():
                self._wall_detected = True
                logger.warning(
                    "⚠️ traffic-verification wall detected — waiting up to %ss "
                    "(solve the captcha in the browser window if shown)",
                    WALL_WAIT_SECONDS,
                )
                return max(deadline, time.time() + WALL_WAIT_SECONDS)
        except Exception:  # pragma: no cover - page torn down mid-flight
            pass
        return deadline

    def _navigate_and_capture(
        self, url: str, patterns: tuple[str, ...], timeout: float | None = None
    ) -> dict[str, dict] | None:
        """Navigate to a real Shopee page and wait until every pattern in
        `patterns` has been captured. Returns {pattern: body} or None on
        timeout. Navigation errors are logged but do not abort the wait —
        the SPA may still fire the API calls."""
        deadline = time.time() + (timeout if timeout is not None else self._timeout)
        self._captured.clear()
        self._wall_detected = False
        try:
            self._page.goto(url, wait_until="commit", timeout=45000)
        except Exception as e:
            logger.warning("⚠️ navigation to %s failed: %s", url, e)
        deadline = self._check_wall(deadline)
        return self._wait_for(patterns, deadline)

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    def search(self, keyword: str, sort: str = "price_asc", limit: int = 30) -> dict:
        """Search via the real frontend. Runs on the browser worker thread.

        sort/limit are passed through the page URL — the SPA reads them and
        fires search_items with the same parameters.

        Returns {"ok": True, "body": <search_items json>} or
        {"ok": False, "error": "blocked", "message": ...}. The raw body is
        returned so shopee.py normalizes it exactly like the curl path."""
        return self._executor.submit(self._search_sync, keyword, sort, limit).result()

    def _search_sync(self, keyword: str, sort: str, limit: int) -> dict:
        by, order = shopee.SORT_PARAMS.get(sort, (None, None))
        sort_part = f"by={by}&order={order}&" if by else ""
        url = f"{SHOPEE_BASE}/search?{sort_part}keyword={quote(keyword)}&limit={limit}"
        with self._lock:
            try:
                self.start()
                captured = self._navigate_and_capture(url, (SEARCH_PATTERN,))
            except Exception as e:
                logger.warning("⚠️ browser error, relaunching once: %s", e)
                try:
                    self.restart()
                    captured = self._navigate_and_capture(url, (SEARCH_PATTERN,))
                except Exception as e2:
                    logger.error("❌ browser search failed after relaunch: %s", e2)
                    return self._blocked()
            if captured is None:
                return self._blocked()
            body = captured[SEARCH_PATTERN]
            if body.get("error"):
                # WAF error bodies arrive wrapped in HTTP 200 — surface the
                # actual code instead of normalizing into an empty result.
                return {
                    "ok": False,
                    "error": "blocked",
                    "message": f"Shopee memblokir sementara (error {body.get('error')}). "
                    "Tunggu beberapa saat lalu coba lagi.",
                }
            return {"ok": True, "body": body}

    def flash_sale(self) -> dict:
        """Flash-sale data via the real frontend: one navigation to
        /flash_sale captures sessions, item IDs and batched items. Runs on
        the browser worker thread.

        Returns {"ok": True, "captured": {pattern: body}} — the captured
        dict may legitimately lack itemids/items when no flash-sale session
        exists (the SPA only fires those calls when there is one) — or
        {"ok": False, "error": "blocked", ...} when the page never loaded."""
        return self._executor.submit(self._flash_sale_sync).result()

    def _flash_sale_sync(self) -> dict:
        with self._lock:
            try:
                self.start()
                captured = self._flash_sale_capture()
            except Exception as e:
                logger.warning("⚠️ browser error, relaunching once: %s", e)
                try:
                    self.restart()
                    captured = self._flash_sale_capture()
                except Exception as e2:
                    logger.error("❌ browser flash_sale failed after relaunch: %s", e2)
                    return self._blocked()
            if captured is None:
                return self._blocked()
            for pattern, body in captured.items():
                if shopee._is_blocked(body):
                    return self._blocked()
            return {"ok": True, "captured": captured}

    def _flash_sale_capture(self) -> dict[str, dict] | None:
        """Navigate to /flash_sale and capture the API responses. Two-phase:
        wait for the sessions call first (always fired when the page loads);
        if it arrives the SPA is alive, so give itemids/items a short extra
        window. Returns {pattern: body} with whatever arrived, or None when
        the page never loaded (WAF wall)."""
        url = f"{SHOPEE_BASE}/flash_sale"
        deadline = time.time() + self._timeout
        self._captured.clear()
        self._wall_detected = False
        try:
            self._page.goto(url, wait_until="commit", timeout=45000)
        except Exception as e:
            logger.warning("⚠️ navigation to %s failed: %s", url, e)
        deadline = self._check_wall(deadline)
        if self._wait_for((FLASH_SALE_PATTERNS[0],), deadline) is None:
            return None
        # SPA is alive — itemids/items follow within a few seconds when a
        # session exists; don't wait the full timeout for them.
        self._wait_for(FLASH_SALE_PATTERNS[1:], time.time() + min(10.0, self._timeout))
        return {p: self._captured[p] for p in FLASH_SALE_PATTERNS if p in self._captured}

    def checkout(self, itemid: int, shopid: int, max_price: float) -> dict:
        """Drive the browser to the checkout page for an item and STOP before
        the final "Buat Pesanan" click — the user clicks it in the window.

        Runs on the browser worker thread (like search/flash_sale). The
        method returns as soon as the checkout page is reached: the executor
        is freed and the user finishes the order manually.

        max_price is accepted for API symmetry but NOT re-checked here — the
        caller's data is seconds-fresh and the DOM price is not parsed.

        Returns {"ok": True, "state": "waiting_user", ...} when the checkout
        page is reached, or {"ok": False, "state": "failed", ...} when the
        product page never loaded, the "Beli Sekarang" button was not found,
        the click failed, or the checkout page never appeared."""
        return self._executor.submit(
            self._checkout_sync, itemid, shopid, max_price
        ).result()

    def _checkout_sync(self, itemid: int, shopid: int, max_price: float) -> dict:
        with self._lock:
            try:
                self.start()
                result = self._checkout_flow(itemid, shopid)
            except Exception as e:
                logger.warning("⚠️ browser error during checkout, relaunching once: %s", e)
                try:
                    self.restart()
                    result = self._checkout_flow(itemid, shopid)
                except Exception as e2:
                    logger.error("❌ browser checkout failed after relaunch: %s", e2)
                    return {
                        "ok": False,
                        "state": "failed",
                        "message": "Checkout gagal — browser error.",
                    }
            return result

    def _checkout_flow(self, itemid: int, shopid: int) -> dict:
        """Navigate to the product page, click "Beli Sekarang", and wait for
        the checkout page. Must run on the browser worker thread."""
        url = f"{SHOPEE_BASE}/product/{shopid}/{itemid}"
        deadline = time.time() + self._timeout
        self._captured.clear()
        self._wall_detected = False
        try:
            self._page.goto(url, wait_until="commit", timeout=45000)
        except Exception as e:
            logger.warning("⚠️ navigation to %s failed: %s", url, e)
        deadline = self._check_wall(deadline)

        # Wait for the "Beli Sekarang" button (same polling style as
        # _wait_for: page.wait_for_timeout keeps Playwright's event loop
        # dispatching while we poll).
        button = None
        while time.time() < deadline:
            try:
                locator = self._page.get_by_text("Beli Sekarang")
                if locator.is_visible():
                    button = locator
                    break
            except Exception:  # pragma: no cover - page torn down mid-poll
                pass
            self._page.wait_for_timeout(500)
        if button is None:
            logger.warning("⚠️ tombol Beli Sekarang tidak ditemukan di %s", url)
            return {
                "ok": False,
                "state": "failed",
                "message": "Tombol Beli Sekarang tidak ditemukan (halaman produk gagal dimuat)",
            }

        try:
            button.click()
        except Exception as e:
            logger.warning("⚠️ klik Beli Sekarang gagal: %s", e)
            return {
                "ok": False,
                "state": "failed",
                "message": "Gagal mengklik tombol Beli Sekarang",
            }

        # Wait for the checkout page. A fresh deadline: the click may have
        # taken a while, and the checkout page load can hit the wall too.
        deadline = time.time() + self._timeout
        deadline = self._check_wall(deadline)
        while time.time() < deadline:
            if "checkout" in self._page.url:
                logger.info("✅ halaman checkout tercapai untuk item %s", itemid)
                return {
                    "ok": True,
                    "state": "waiting_user",
                    "message": "Checkout siap — klik 'Buat Pesanan' di jendela browser untuk menyelesaikan",
                    "itemid": itemid,
                    "shopid": shopid,
                }
            self._page.wait_for_timeout(500)
        logger.warning("⚠️ halaman checkout tidak muncul untuk item %s", itemid)
        return {
            "ok": False,
            "state": "failed",
            "message": "Halaman checkout tidak muncul (timeout)",
        }

    def _blocked(self) -> dict:
        """The honest blocked result. When a traffic-verification wall was
        detected, tell the user what to do instead of a generic rate-limit
        message."""
        if self._wall_detected:
            return {
                "ok": False,
                "error": "blocked",
                "message": "Shopee menampilkan verifikasi (captcha). Selesaikan captcha di jendela browser, lalu coba lagi.",
            }
        return {
            "ok": False,
            "error": "blocked",
            "message": "Shopee memblokir sementara (rate-limit). Tunggu 5-10 menit lalu coba lagi.",
        }


# ---------------------------------------------------------------------------
# Module-level singleton for shopee.py's browser-first routing
# ---------------------------------------------------------------------------

_client: BrowserClient | None = None
_client_lock = threading.Lock()


def get_client() -> BrowserClient:
    """Return the process-wide BrowserClient singleton (lazily created)."""
    global _client
    with _client_lock:
        if _client is None:
            _client = BrowserClient()
        return _client


def close_client() -> None:
    """Shut the singleton down (used by app shutdown hooks)."""
    global _client
    with _client_lock:
        if _client is not None:
            _client.close()
            _client = None


def reset_profile() -> dict:
    """Close the browser, delete the profile directory, and reset the
    singleton so the next request starts completely fresh (re-seeds from
    cookies.txt on next launch). Returns a summary dict."""
    global _client
    with _client_lock:
        closed = False
        if _client is not None:
            _client.close()
            _client = None
            closed = True
        profile_dir = DEFAULT_PROFILE_DIR
        deleted = False
        if profile_dir.exists():
            shutil.rmtree(profile_dir, ignore_errors=True)
            deleted = not profile_dir.exists()
        return {
            "ok": True,
            "browser_closed": closed,
            "profile_deleted": deleted,
            "message": "Profil browser di-reset. Sesi berikutnya memulai profil baru.",
        }
