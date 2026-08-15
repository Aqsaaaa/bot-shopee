"""Shopee API client with caching, rate-limit handling, and TLS impersonation.

All Shopee calls go through this module. It:
- impersonates a real Chrome TLS stack via curl_cffi (falls back to requests)
- builds browser-like headers from the stored cookies, including a fresh
  x-request-id UUID per request
- detects Shopee's anti-bot block (error 90309999) and surfaces it clearly
- treats HTTP 429 as a circuit breaker: all traffic pauses for
  BREAKER_OPEN_SECONDS, then resumes naturally
- sleeps a random jittered delay before every raw HTTP call so bursts look
  human and don't trip Shopee's rate limiter
- when SHOPEE_AUTO_REFRESH=1 (default), pre-flights the Playwright cookie
  cache before API calls and, on a 90309999/429 block, refreshes the session
  once via shopee_playwright.py and retries a single time
- caches successful responses for a TTL so repeated UI calls are instant
- caches the "blocked" state briefly so the app doesn't hammer the API
"""

import logging
import os
import random
import threading
import time
import uuid
from urllib.parse import quote

logger = logging.getLogger("shopee")

try:
    from curl_cffi import requests  # Chrome TLS fingerprint
    IMPERSONATE = "chrome120"
except ImportError:  # pragma: no cover - fallback keeps the backend runnable
    import requests
    IMPERSONATE = None

# The active client's transport-error base class. curl_cffi raises
# RequestsError (ConnectionError/HTTPError are subclasses of it); the stdlib
# fallback raises requests.RequestException.
if IMPERSONATE:
    ClientError = requests.RequestsError
else:  # pragma: no cover
    ClientError = requests.RequestException

NETWORK_ERRORS = (ClientError,)

SHOPEE_BASE = "https://shopee.co.id"
UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
BLOCK_ERROR = 90309999

# After a 429, stop talking to Shopee entirely for this long.
BREAKER_OPEN_SECONDS = 60.0
# Random delay before every raw request, mimicking human hesitation.
JITTER_MIN, JITTER_MAX = 1.0, 2.5

# When a 90309999/429 block is detected, refresh the session once via
# Playwright (shopee_playwright.py) and retry. Set SHOPEE_AUTO_REFRESH=0 to
# disable (e.g. when playwright is not installed).
AUTO_REFRESH_ON_BLOCK = os.environ.get("SHOPEE_AUTO_REFRESH", "1") == "1"

# Browser-first routing: when playwright is installed, search/flash_sale go
# through a real logged-in browser that intercepts the frontend's own API
# responses — the only path that survives Shopee's WAF (curl_cffi is always
# blocked). Set SHOPEE_BROWSER_MODE=curl to force the curl_cffi path.
BROWSER_MODE = os.environ.get("SHOPEE_BROWSER_MODE", "auto").lower()

# After a successful cookie refresh, wait this long before the retry so the
# WAF registers the new session.
REFRESH_RETRY_SETTLE_SECONDS = 2.0

# Consecutive refresh failures before auto-refresh is disabled for the rest
# of the process (a restart is then required to try again).
_MAX_REFRESH_FAILURES = 3

COOKIES_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "cookies.txt")

_cache: dict[str, tuple[float, object]] = {}
_cache_lock = threading.Lock()


def _load_cookies() -> str:
    """Cookies come from the local file (set via POST /api/cookies)."""
    try:
        with open(COOKIES_FILE, encoding="utf-8") as f:
            return f.read().strip()
    except OSError:
        return ""


def save_cookies(cookie_str: str) -> None:
    with open(COOKIES_FILE, "w", encoding="utf-8") as f:
        f.write(cookie_str.strip())


def _csrf_token(cookies: str) -> str:
    for pair in cookies.split(";"):
        if "=" not in pair:
            continue
        name, value = pair.split("=", 1)
        if name.strip().lower() in ("csrftoken", "csrf_token"):
            return value.strip()
    return ""


def _headers(referer: str = "https://shopee.co.id/") -> dict[str, str]:
    cookies = _load_cookies()
    headers = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Accept-Language": "id-ID,id;q=0.9,en;q=0.8",
        "Referer": referer,
        "x-api-source": "pc",
        "af-ac-enc-dat": "null",
        "x-shopee-language": "id",
        # Fresh per request — Shopee's web client sends a new UUID every call.
        "x-request-id": uuid.uuid4().hex,
    }
    if cookies:
        headers["Cookie"] = cookies
        csrf = _csrf_token(cookies)
        if csrf:
            headers["X-CSRFToken"] = csrf
    return headers


class ShopeeRateLimited(ClientError):
    """Shopee answered 429 (or the circuit breaker is open)."""


_breaker_open_until = 0.0

_session = None
_session_lock = threading.Lock()


def _get_session():
    """Lazy session; impersonates Chrome's TLS stack when curl_cffi is used."""
    global _session
    if _session is None:
        with _session_lock:
            if _session is None:
                kwargs = {"impersonate": IMPERSONATE} if IMPERSONATE else {}
                _session = requests.Session(**kwargs)
    return _session


def _trip_breaker() -> None:
    global _breaker_open_until
    _breaker_open_until = time.time() + BREAKER_OPEN_SECONDS


def _breaker_seconds_left() -> float:
    return _breaker_open_until - time.time()


def _jitter_sleep() -> None:
    if JITTER_MAX > 0:
        time.sleep(random.uniform(JITTER_MIN, JITTER_MAX))


# ---------------------------------------------------------------------------
# Playwright cookie refresh integration (optional; graceful when absent)
# ---------------------------------------------------------------------------

_PLAYWRIGHT_READY: bool | None = None
# NOTE: there is intentionally NO lock defined here. The single, shared
# refresh lock lives in shopee_playwright.py as _REFRESH_LOCK (an RLock);
# _try_refresh() acquires the same instance so the auto path, the Flask
# endpoint and the CLI all serialize on one browser at a time.
_refresh_failures = 0
_auto_refresh_disabled = False


def _playwright_available() -> bool:
    """True when the Playwright refresher can actually run. Checked once,
    cached — installing playwright mid-process needs a restart."""
    global _PLAYWRIGHT_READY
    if _PLAYWRIGHT_READY is None:
        try:
            import shopee_playwright as _sp
            _PLAYWRIGHT_READY = _sp.is_available()
        except ImportError:
            _PLAYWRIGHT_READY = False
        if not _PLAYWRIGHT_READY and AUTO_REFRESH_ON_BLOCK:
            logger.warning(
                "⚠️ playwright not installed — auto cookie refresh disabled. "
                "Install with: pip install playwright && "
                "python -m playwright install chromium"
            )
    return _PLAYWRIGHT_READY


def _ensure_fresh_cookies() -> None:
    """Pre-flight before an API call: top up the session when the cached
    cookies are stale or lack the SPC_CDS/SPC_EC challenge tokens. Never
    raises — worst case the request proceeds with the current session."""
    if _auto_refresh_disabled or not AUTO_REFRESH_ON_BLOCK or not _playwright_available():
        return
    try:
        from shopee_playwright import refresh_if_needed
        refresh_if_needed()
    except Exception as e:
        logger.warning("⚠️ pre-request cookie refresh failed: %s", e)


def _check_refresh_failures() -> None:
    """Disable auto-refresh for the rest of the process once the failure
    budget is exhausted; a backend restart is required to retry."""
    global _auto_refresh_disabled
    if _refresh_failures >= _MAX_REFRESH_FAILURES:
        _auto_refresh_disabled = True
        logger.error(
            "❌ auto-refresh disabled after %d consecutive failures. "
            "Restart the backend to retry.",
            _MAX_REFRESH_FAILURES,
        )


def _try_refresh() -> bool:
    """Refresh the session once via Playwright, guarded so concurrent blocked
    requests don't all spawn browsers. Clears the circuit breaker on success
    so the retry can go out immediately. A refresh that is skipped because
    another one is in flight is NOT counted as a failure; exceptions and
    missing challenge tokens are, and three consecutive failures disable
    auto-refresh for the rest of the process."""
    global _breaker_open_until, _refresh_failures
    if _auto_refresh_disabled:
        logger.warning(
            "auto-refresh disabled after repeated failures — restart backend to retry"
        )
        return False
    if not AUTO_REFRESH_ON_BLOCK or not _playwright_available():
        return False
    from shopee_playwright import _REFRESH_LOCK, refresh_shopee_cookies
    if not _REFRESH_LOCK.acquire(blocking=False):
        return False  # another refresh is already running — not a failure
    try:
        result = refresh_shopee_cookies(force_refresh=True)
    except Exception as e:
        _refresh_failures += 1
        logger.error(
            "❌ cookie refresh failed (%d/%d): %s",
            _refresh_failures, _MAX_REFRESH_FAILURES, e,
        )
        _check_refresh_failures()
        return False
    finally:
        _REFRESH_LOCK.release()

    if result.get("busy"):
        return False  # someone else is refreshing right now — not a failure
    if not (result.get("has_spc_cds") and result.get("has_spc_ec")):
        _refresh_failures += 1
        logger.error(
            "❌ refresh did not mint challenge tokens (%d/%d) — keeping previous cookies",
            _refresh_failures, _MAX_REFRESH_FAILURES,
        )
        _check_refresh_failures()
        return False

    _refresh_failures = 0
    _breaker_open_until = 0.0
    logger.info("✅ cookie refresh succeeded — retrying request")
    return True


def _fetch_autoretry(fetch, *args) -> dict:
    """Fetch once; on a block (90309999) or 429, refresh the session once and
    retry a single time. If the refresh fails, the original failure re-raises
    (or the original blocked body is returned) so callers behave as before."""
    try:
        body = fetch(*args)
    except ShopeeRateLimited:
        if not _try_refresh():
            raise
        time.sleep(REFRESH_RETRY_SETTLE_SECONDS)
        return fetch(*args)
    if _is_blocked(body) and _try_refresh():
        time.sleep(REFRESH_RETRY_SETTLE_SECONDS)
        return fetch(*args)
    return body


def _request(method: str, url: str, referer: str, timeout: int, json_body=None) -> dict:
    if _breaker_seconds_left() > 0:
        raise ShopeeRateLimited("circuit breaker open")
    _jitter_sleep()

    headers = _headers(referer)
    if json_body is not None:
        headers["Content-Type"] = "application/json"

    session = _get_session()
    try:
        resp = session.request(method, url, headers=headers, json=json_body, timeout=timeout)
    except NETWORK_ERRORS:
        raise  # callers map this to a "network" error
    finally:
        # The cookie string from the user's browser is authoritative; never let
        # Set-Cookie responses accumulate in the session jar and leak in.
        session.cookies.clear()

    if resp.status_code == 429:
        _trip_breaker()
        raise ShopeeRateLimited(f"HTTP 429 from {url}")
    resp.raise_for_status()
    try:
        return resp.json()
    except ValueError as e:
        raise ClientError(
            f"Non-JSON response from Shopee (HTTP {resp.status_code}): {e}"
        ) from e


def _get_json(url: str, referer: str, timeout: int = 30) -> dict:
    return _request("GET", url, referer, timeout)


def _post_json(url: str, payload: dict, referer: str, timeout: int = 30) -> dict:
    return _request("POST", url, referer, timeout, json_body=payload)


def _cache_get(key: str) -> dict | None:
    with _cache_lock:
        entry = _cache.get(key)
        if entry is None:
            return None
        expires, value = entry
        if time.time() > expires:
            _cache.pop(key, None)
            return None
        return value


def _cache_set(key: str, value: dict, ttl: float) -> None:
    with _cache_lock:
        _cache[key] = (time.time() + ttl, value)


def _is_blocked(body: dict) -> bool:
    return body.get("error") == BLOCK_ERROR


def _normalize_search_items(body: dict) -> list[dict]:
    """Normalize a search_items response body into the API's item shape."""
    items = []
    for it in body.get("items") or []:
        ib = it.get("item_basic") or {}
        itemid, shopid = ib.get("itemid"), ib.get("shopid")
        name, price = ib.get("name"), ib.get("price")
        if not isinstance(itemid, int) or not isinstance(shopid, int):
            continue
        if not isinstance(name, str) or not isinstance(price, int):
            continue
        image = ib.get("image")
        items.append(
            {
                "name": name,
                "price": price / 100000,
                "image_url": f"https://down-id.img.susercontent.com/file/{image}"
                if isinstance(image, str) and image
                else "",
                "sold": ib.get("historical_sold") if isinstance(ib.get("historical_sold"), int) else 0,
                "location": ib.get("shop_location") if isinstance(ib.get("shop_location"), str) else "",
                "rating": float(ib.get("rating_star") or 0),
                "ctime": ib.get("ctime") if isinstance(ib.get("ctime"), int) else 0,
                "itemid": itemid,
                "shopid": shopid,
                "url": f"{SHOPEE_BASE}/product/{shopid}/{itemid}",
            }
        )
    return items


def _normalize_flash_items(raw_items: list) -> list[dict]:
    """Normalize a flash_sale_batch_get_items body into the API's item shape."""
    items = []
    for it in raw_items:
        if not isinstance(it, dict):
            continue
        itemid, shopid = it.get("itemid"), it.get("shopid")
        name = it.get("name")
        price = it.get("price")
        if not isinstance(itemid, int) or not isinstance(shopid, int):
            continue
        if not isinstance(name, str) or not isinstance(price, int):
            continue
        original = it.get("price_before_discount") or it.get("original_price") or price
        image = it.get("image")
        items.append(
            {
                "name": name,
                "price": price / 100000,
                "original_price": original / 100000 if isinstance(original, int) else price / 100000,
                "discount": it.get("discount") if isinstance(it.get("discount"), (int, float)) else 0,
                "image_url": f"https://down-id.img.susercontent.com/file/{image}"
                if isinstance(image, str) and image
                else "",
                "sold": it.get("historical_sold") if isinstance(it.get("historical_sold"), int) else 0,
                "stock": it.get("stock") if isinstance(it.get("stock"), int) else 0,
                "location": it.get("shop_location") if isinstance(it.get("shop_location"), str) else "",
                "rating": float(it.get("rating_star") or 0),
                "itemid": itemid,
                "shopid": shopid,
                "url": f"{SHOPEE_BASE}/product/{shopid}/{itemid}",
            }
        )
    return items


# ---------------------------------------------------------------------------
# Browser-first routing (shopee_browser.py)
# ---------------------------------------------------------------------------

def _browser_module():
    """Lazily import the browser client module (it never imports playwright
    itself). Returns None when the module is unavailable."""
    try:
        import shopee_browser
        return shopee_browser
    except ImportError:  # pragma: no cover - module ships with the backend
        return None


def _browser_mode_active() -> bool:
    """True when search/flash_sale should go through the browser client:
    SHOPEE_BROWSER_MODE != "curl" and playwright is installed."""
    if BROWSER_MODE == "curl":
        return False
    sb = _browser_module()
    return sb is not None and sb.is_available()


def _browser_search(keyword: str, sort: str, limit: int) -> dict | None:
    """Search through the browser client. Returns a normalized result dict
    (ok or blocked) or None when the browser path failed and the curl path
    should be tried instead."""
    sb = _browser_module()
    if sb is None:  # pragma: no cover - guarded by _browser_mode_active
        return None
    try:
        result = sb.get_client().search(keyword, sort=sort, limit=limit)
    except Exception as e:
        logger.warning("⚠️ browser search failed (%s) — falling back to curl", e)
        return None
    if not result.get("ok"):
        return {
            "error": "blocked",
            "message": result.get(
                "message",
                "Shopee memblokir sementara (rate-limit). Tunggu 5-10 menit lalu coba lagi.",
            ),
        }
    body = result["body"]
    if body.get("error"):
        # The WAF serves error bodies (90309999) wrapped in HTTP 200 — an
        # honest blocked result beats normalizing into an empty item list.
        return {
            "error": "blocked",
            "message": f"Shopee memblokir sementara (error {body.get('error')}). "
            "Tunggu beberapa saat lalu coba lagi.",
        }
    items = _normalize_search_items(body)[:limit]
    # The SPA ignores URL sort params (always fires by=relevancy), so apply
    # the requested sort client-side to keep the API contract intact.
    by, order = SORT_PARAMS.get(sort, (None, None))
    if by == "price":
        items.sort(key=lambda i: i["price"], reverse=(order == "desc"))
    elif by == "sales":
        items.sort(key=lambda i: i["sold"], reverse=(order == "desc"))
    elif by == "ctime":
        items.sort(key=lambda i: i.get("ctime", 0), reverse=(order == "desc"))
    return {"items": items, "total": body.get("total_count")}


def _browser_flash_sale() -> dict | None:
    """Flash-sale data through the browser client. Returns a result dict
    (ok or blocked) or None when the browser path failed (curl fallback)."""
    sb = _browser_module()
    if sb is None:  # pragma: no cover - guarded by _browser_mode_active
        return None
    try:
        result = sb.get_client().flash_sale()
    except Exception as e:
        logger.warning("⚠️ browser flash_sale failed (%s) — falling back to curl", e)
        return None
    if not result.get("ok"):
        return {
            "error": "blocked",
            "message": result.get(
                "message",
                "Shopee memblokir sementara (rate-limit). Tunggu 5-10 menit lalu coba lagi.",
            ),
        }
    captured = result["captured"]
    sessions_body = captured.get("api/v4/flash_sale/get_all_sessions")
    if not sessions_body:
        return {
            "error": "blocked",
            "message": result.get(
                "message",
                "Shopee memblokir sementara (rate-limit). Tunggu 5-10 menit lalu coba lagi.",
            ),
        }
    if sessions_body.get("error"):
        # First captured endpoint gates the flow: a WAF error body here
        # (HTTP 200 + error code) means the whole capture is a block.
        return {
            "error": "blocked",
            "message": f"Shopee memblokir sementara (error {sessions_body.get('error')}). "
            "Tunggu beberapa saat lalu coba lagi.",
        }
    itemids_body = captured.get("api/v4/flash_sale/get_all_itemids")
    items_body = captured.get("api/v4/flash_sale/flash_sale_batch_get_items")

    raw_sessions = sessions_body.get("sessions") or sessions_body.get("data") or []
    sessions = [_normalize_session(s) for s in raw_sessions if isinstance(s, dict)]
    current = _pick_session(sessions)
    items = []
    # itemids/items may legitimately be absent: the SPA only fires those
    # calls when a flash-sale session exists.
    if (
        current
        and current.get("promotionid")
        and itemids_body is not None
        and items_body is not None
    ):
        raw_ids = (
            itemids_body.get("itemids")
            or itemids_body.get("item_ids")
            or itemids_body.get("items")
            or []
        )
        itemids = [i for i in raw_ids if isinstance(i, int)][:20]
        if itemids:
            # Guard: the SPA fetched item IDs for the session it displayed;
            # if that differs from the session we picked, don't mix them.
            ids_promo = itemids_body.get("promotionid") or itemids_body.get("promotion_id")
            if ids_promo is not None and ids_promo != current["promotionid"]:
                logger.warning(
                    "⚠️ SPA itemids are for a different session (%s != %s) — skipping items",
                    ids_promo, current["promotionid"],
                )
            else:
                raw_items = items_body.get("items") or items_body.get("data") or []
                items = _normalize_flash_items(raw_items)
    return {
        "sessions": sessions,
        "current": current,
        "items": items,
        "cheapest": sorted(items, key=lambda i: i["price"])[:20],
    }


# ---------------------------------------------------------------------------
# Search
# ---------------------------------------------------------------------------

SORT_PARAMS = {
    "price_asc": ("price", "asc"),
    "price_desc": ("price", "desc"),
    "sales": ("sales", "desc"),
    "ctime": ("ctime", "desc"),
    "relevancy": (None, None),
}


def search(keyword: str, sort: str = "price_asc", limit: int = 30) -> dict:
    """Search items, cheapest-first by default. Returns normalized items."""
    cache_key = f"search:{keyword}:{sort}:{limit}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    if _browser_mode_active():
        result = _browser_search(keyword, sort, limit)
        if result is not None:
            _cache_set(cache_key, result, 240)
            return result
    _ensure_fresh_cookies()

    by, order = SORT_PARAMS.get(sort, (None, None))
    sort_part = f"by={by}&order={order}&" if by else ""
    url = (
        f"{SHOPEE_BASE}/api/v4/search/search_items"
        f"?{sort_part}keyword={quote(keyword)}"
        f"&limit={limit}&new_shop=0&page=0&page_type=search"
    )
    referer = f"{SHOPEE_BASE}/search?keyword={quote(keyword)}"

    try:
        body = _fetch_autoretry(_get_json, url, referer)
    except ShopeeRateLimited:
        result = {
            "error": "blocked",
            "message": "Shopee memblokir sementara (rate-limit). Tunggu 5-10 menit lalu coba lagi.",
        }
        _cache_set(cache_key, result, 120)
        return result
    except NETWORK_ERRORS as e:
        result = {"error": "network", "message": f"Gagal koneksi ke Shopee: {e}"}
        _cache_set(cache_key, result, 30)
        return result

    if _is_blocked(body):
        result = {
            "error": "blocked",
            "message": "Shopee memblokir sementara (rate-limit). Tunggu 5-10 menit lalu coba lagi.",
        }
        _cache_set(cache_key, result, 120)
        return result

    items = _normalize_search_items(body)

    result = {"items": items, "total": body.get("total_count")}
    _cache_set(cache_key, result, 240)
    return result


# ---------------------------------------------------------------------------
# Flash sale
# ---------------------------------------------------------------------------

def _pick_session(sessions: list[dict]) -> dict | None:
    """Prefer the current session, else the next upcoming one."""
    now = time.time()
    current = [s for s in sessions if s.get("start_time", 0) <= now < s.get("end_time", 0)]
    if current:
        return current[0]
    upcoming = [s for s in sessions if s.get("start_time", 0) > now]
    if upcoming:
        return min(upcoming, key=lambda s: s["start_time"])
    return sessions[0] if sessions else None


def _normalize_session(s: dict) -> dict:
    """Defensive: accept several possible key names Shopee may use."""
    promo = s.get("promotionid") or s.get("promotion_id") or s.get("promotionId")
    return {
        "promotionid": promo,
        "start_time": s.get("start_time") or s.get("startTime") or 0,
        "end_time": s.get("end_time") or s.get("endTime") or 0,
        "status": s.get("status") or s.get("state") or "",
    }


def flash_sale() -> dict:
    """Sessions + items for the current/upcoming flash sale session."""
    cache_key = "flash_sale"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached

    if _browser_mode_active():
        result = _browser_flash_sale()
        if result is not None:
            _cache_set(cache_key, result, 240)
            return result
    _ensure_fresh_cookies()

    try:
        body = _fetch_autoretry(
            _get_json,
            f"{SHOPEE_BASE}/api/v4/flash_sale/get_all_sessions",
            f"{SHOPEE_BASE}/flash_sale",
        )
    except ShopeeRateLimited:
        result = {
            "error": "blocked",
            "message": "Shopee memblokir sementara (rate-limit). Tunggu 5-10 menit lalu coba lagi.",
        }
        _cache_set(cache_key, result, 120)
        return result
    except NETWORK_ERRORS as e:
        result = {"error": "network", "message": f"Gagal koneksi ke Shopee: {e}"}
        _cache_set(cache_key, result, 30)
        return result

    if _is_blocked(body):
        result = {
            "error": "blocked",
            "message": "Shopee memblokir sementara (rate-limit). Tunggu 5-10 menit lalu coba lagi.",
        }
        _cache_set(cache_key, result, 120)
        return result

    raw_sessions = body.get("sessions") or body.get("data") or []
    sessions = [_normalize_session(s) for s in raw_sessions if isinstance(s, dict)]
    current = _pick_session(sessions)
    items = []
    if current and current.get("promotionid"):
        items = _flash_items(current["promotionid"])

    result = {
        "sessions": sessions,
        "current": current,
        "items": items,
        "cheapest": sorted(items, key=lambda i: i["price"])[:20],
    }
    _cache_set(cache_key, result, 240)
    return result


def _flash_items(promotionid) -> list[dict]:
    """Item IDs for a session, then batch-detail them."""
    try:
        ids_body = _get_json(
            f"{SHOPEE_BASE}/api/v4/flash_sale/get_all_itemids?promotionid={promotionid}",
            f"{SHOPEE_BASE}/flash_sale",
        )
    except ShopeeRateLimited:
        return []
    except NETWORK_ERRORS:
        return []
    if _is_blocked(ids_body):
        return []

    raw_ids = ids_body.get("itemids") or ids_body.get("item_ids") or ids_body.get("items") or []
    itemids = [i for i in raw_ids if isinstance(i, int)][:20]
    if not itemids:
        return []

    try:
        detail = _post_json(
            f"{SHOPEE_BASE}/api/v4/flash_sale/flash_sale_batch_get_items",
            {"promotionid": promotionid, "itemids": itemids},
            f"{SHOPEE_BASE}/flash_sale",
        )
    except ShopeeRateLimited:
        return []
    except NETWORK_ERRORS:
        return []
    if _is_blocked(detail):
        return []

    raw_items = detail.get("items") or detail.get("data") or []
    return _normalize_flash_items(raw_items)