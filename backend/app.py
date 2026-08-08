"""Shopee bot backend — Flask API.

The Flutter app is the UI; this server does the Shopee data work:
search, flash sale sessions/items, with caching so repeated calls are
instant and Shopee's rate limit is respected. Cookie-refresh logging from
shopee_playwright.py is visible when run directly (INFO level).

Endpoints:
    GET  /api/health            cookie/playwright status for the UI
    POST /api/refresh-cookies   manually trigger a cookie refresh
    POST /api/cookies           store a manually captured session
    GET  /api/search            search items
    GET  /api/flash_sale        flash-sale sessions + items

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


if __name__ == "__main__":
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    app.run(host="127.0.0.1", port=8000, debug=False)