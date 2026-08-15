"""Shopee bot backend — Flask API.

The Flutter app is the UI; this server does the Shopee data work:
search, flash sale sessions/items, with caching so repeated calls are
instant and Shopee's rate limit is respected. Cookie-refresh logging from
shopee_playwright.py is visible when run directly (INFO level).

Endpoints:
    GET  /api/health            cookie/playwright status for the UI
    POST /api/refresh-cookies   manually trigger a cookie refresh
    POST /api/cookies           store a manually captured session
    POST /api/reset-profile     close browser + delete profile (clean slate)
    GET  /api/search            search items
    GET  /api/flash_sale        flash-sale sessions + items
    GET  /api/monitor           flash-sale monitor status + hot items
    POST /api/checkout          drive the browser to checkout (stops before
                                the final "Buat Pesanan" click — user clicks)
    GET  /api/checkout/status   auto-checkout state (idle/running/waiting_user/failed)

Run:  python app.py   (listens on 127.0.0.1:8000)
"""

import logging
import time
from datetime import datetime, timezone

from flask import Flask, jsonify, request
from flask_cors import CORS

import shopee

app = Flask(__name__)
CORS(app)


@app.get("/api/health")
def health():
    """Cookie + refresh infrastructure status, so the UI can show whether the
    session is healthy and whether auto-refresh can run."""
    try:
        import shopee_playwright as sp
    except ImportError:  # pragma: no cover
        sp = None

    cache = sp._load_cache(sp.DEFAULT_CACHE_PATH) if sp else None
    cookies = (cache or {}).get("cookies") or []
    saved_at = (cache or {}).get("saved_at")

    if sp is None:
        status = "unknown"
    elif cache is None:
        status = "missing"
    elif sp.needs_refresh():
        status = "stale"
    else:
        status = "fresh"

    return jsonify(
        {
            "ok": True,
            "has_cookies": bool(shopee._load_cookies()),
            "cookie_status": status,
            "playwright_available": bool(sp and sp.is_available()),
            "browser_available": bool(shopee._browser_mode_active()),
            "browser_mode": shopee.BROWSER_MODE,
            "auto_refresh_enabled": bool(
                shopee.AUTO_REFRESH_ON_BLOCK and not shopee._auto_refresh_disabled
            ),
            "refresh_failures": shopee._refresh_failures,
            "last_refresh_at": (
                datetime.fromtimestamp(saved_at, timezone.utc).isoformat()
                if saved_at
                else None
            ),
            "last_refresh_age_seconds": int(time.time() - saved_at) if saved_at else None,
            "has_spc_cds": any(
                c.get("name") == "SPC_CDS" and c.get("value") for c in cookies
            ),
            "has_spc_ec": any(
                c.get("name") == "SPC_EC" and c.get("value") for c in cookies
            ),
            "cookie_count": len(cookies),
        }
    )


@app.post("/api/refresh-cookies")
def refresh_cookies():
    """Manually trigger a cookie refresh (used by the Flutter UI). Blocks for
    the duration of the browser run (~10-30s). Optional JSON body:
    {"headless": false} to watch the challenge run."""
    try:
        import shopee_playwright
    except ImportError:
        return jsonify({"ok": False, "message": "playwright belum diinstall"}), 502

    body = request.get_json(silent=True) or {}
    try:
        result = shopee_playwright.refresh_shopee_cookies(
            force_refresh=True,
            headless=body.get("headless"),
        )
    except RuntimeError as e:
        return jsonify({"ok": False, "message": str(e)}), 502

    if result.get("busy"):
        return jsonify({"ok": False, "message": "refresh sudah berjalan"}), 409

    ok = bool(result.get("has_spc_cds") and result.get("has_spc_ec"))
    return jsonify(
        {
            "ok": ok,
            "message": (
                "Cookie berhasil di-refresh"
                if ok
                else "Refresh selesai tapi token challenge belum muncul"
            ),
            "cookie_count": len(result.get("cookies") or []),
            "has_spc_cds": result.get("has_spc_cds"),
            "has_spc_ec": result.get("has_spc_ec"),
            "persisted": result.get("persisted"),
        }
    )


@app.post("/api/cookies")
def set_cookies():
    data = request.get_json(silent=True) or {}
    cookie_str = (data.get("cookies") or "").strip()
    if not cookie_str:
        return jsonify({"error": "bad_request", "message": "cookies kosong"}), 400
    shopee.save_cookies(cookie_str)
    return jsonify({"ok": True})


@app.post("/api/reset-profile")
def reset_profile():
    """Close the browser and delete the profile so the next request starts
    fresh (re-seeds from cookies.txt). For the Flutter UI: explicit clean
    slate after a WAF flag, instead of deleting the profile manually."""
    try:
        import shopee_browser
    except ImportError:  # pragma: no cover - same module everywhere
        return jsonify({"ok": False, "message": "shopee_browser tidak tersedia"}), 500
    return jsonify(shopee_browser.reset_profile())


@app.get("/api/search")
def search():
    keyword = (request.args.get("q") or "").strip()
    if not keyword:
        return jsonify({"error": "bad_request", "message": "parameter q wajib"}), 400
    sort = request.args.get("sort", "price_asc")
    result = shopee.search(keyword, sort)
    if result.get("error") == "blocked":
        return jsonify(result), 429
    if result.get("error") == "network":
        return jsonify(result), 502
    return jsonify(result)


@app.get("/api/flash_sale")
def flash_sale():
    result = shopee.flash_sale()
    if result.get("error") == "blocked":
        return jsonify(result), 429
    if result.get("error") == "network":
        return jsonify(result), 502
    return jsonify(result)


@app.get("/api/monitor")
def monitor():
    """Flash-sale monitor status + hot items + auto-checkout state. When the
    monitor is disabled (SHOPEE_MONITOR_ENABLED != 1) or playwright is
    unavailable, enabled is False and hot_items is empty."""
    try:
        import shopee_monitor
    except ImportError:  # pragma: no cover - module ships with the backend
        return jsonify(
            {"ok": True, "enabled": False, "interval": None,
             "max_price": None, "hot_items": [],
             "checkout": _checkout_status_or_empty()}
        )
    mon = shopee_monitor.get_monitor()
    if mon is None:
        return jsonify(
            {"ok": True, "enabled": False, "interval": None,
             "max_price": None, "hot_items": [],
             "checkout": _checkout_status_or_empty()}
        )
    status = mon.status()
    return jsonify(
        {
            "ok": True,
            "enabled": status["enabled"],
            "interval": status["interval"],
            "max_price": status["max_price"],
            "hot_items": mon.hot_items(),
            "checkout": _checkout_status_or_empty(),
        }
    )


def _checkout_status_or_empty() -> dict:
    """Auto-checkout state for the monitor payload. Lazy import (the module
    imports shopee_browser); empty dict when unavailable."""
    try:
        import shopee_checkout
        return shopee_checkout.checkout_status()
    except ImportError:  # pragma: no cover - module ships with the backend
        return {}


@app.post("/api/checkout")
def checkout():
    """Manually trigger auto-checkout for a hot item. Body:
    {"itemid": int, "shopid": int}. The browser drives to the checkout page
    and STOPS — the user clicks "Buat Pesanan" in the window. Busy results
    are returned as 200 with ok:false (matching the app's error style)."""
    try:
        import shopee_checkout
        import shopee_monitor
    except ImportError:  # pragma: no cover - module ships with the backend
        return jsonify({"ok": False, "message": "checkout tidak tersedia"}), 500
    body = request.get_json(silent=True) or {}
    itemid = body.get("itemid")
    shopid = body.get("shopid")
    if not isinstance(itemid, int) or not isinstance(shopid, int):
        return jsonify(
            {"error": "bad_request", "message": "itemid dan shopid (int) wajib"}
        ), 400
    mon = shopee_monitor.get_monitor()
    max_price = shopee_monitor.MAX_PRICE
    item = None
    if mon is not None:
        max_price = mon.status()["max_price"]
        for hot in mon.hot_items():
            if hot.get("itemid") == itemid and hot.get("shopid") == shopid:
                item = hot
                break
    if item is None:
        return jsonify(
            {"ok": False, "message": "Item tidak ditemukan di daftar monitor"}
        )
    return jsonify(shopee_checkout.trigger_checkout(item, max_price))


@app.get("/api/checkout/status")
def checkout_status():
    """Auto-checkout state for the UI (idle/running/waiting_user/failed)."""
    try:
        import shopee_checkout
    except ImportError:  # pragma: no cover - module ships with the backend
        return jsonify({"ok": True, "state": "idle", "item": None,
                         "message": "", "last_at": None})
    return jsonify(shopee_checkout.checkout_status())


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    if shopee._browser_mode_active():
        logging.getLogger("shopee").info(
            "✅ browser-first routing active (SHOPEE_BROWSER_MODE=%s) — "
            "search/flash_sale go through the real browser", shopee.BROWSER_MODE)
    else:
        logging.getLogger("shopee").warning(
            "⚠️ browser-first routing unavailable (playwright missing or "
            "SHOPEE_BROWSER_MODE=curl) — using the curl_cffi path")
    # Flash-sale monitor: background thread polling the browser client
    # directly (bypasses the 300s cache). Never blocks startup.
    try:
        import shopee_monitor
        monitor = shopee_monitor.start_monitor()
        if monitor is not None:
            st = monitor.status()
            logging.getLogger("shopee").info(
                "✅ flash-sale monitor active (interval=%ds, max_price=Rp.%d)",
                int(st["interval"]), int(st["max_price"]),
            )
    except Exception:  # pragma: no cover - monitor must never block startup
        pass
    try:
        app.run(host="127.0.0.1", port=8000, debug=False)
    finally:
        # Stop the monitor before closing the browser it polls.
        try:
            import shopee_monitor
            shopee_monitor.stop_monitor()
        except Exception:  # pragma: no cover - nothing to stop
            pass
        # Close the persistent browser session on shutdown (Ctrl+C / exit).
        try:
            import shopee_browser
            shopee_browser.close_client()
        except Exception:  # pragma: no cover - nothing to close
            pass