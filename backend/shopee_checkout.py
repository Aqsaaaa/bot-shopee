"""Auto-checkout: drives the browser to the checkout page and STOPS before
the final "Buat Pesanan" click — the user clicks it in the browser window.

Why it stops before the final click
-----------------------------------
Placing the order is the irreversible step: it charges the account's payment
method and it is the one action that most clearly violates Shopee's ToS
(bot-purchasing), with real account-ban risk. This module deliberately hands
the last click to the human in the loop. The browser client navigates to the
product page, clicks "Beli Sekarang", and returns as soon as the checkout
page is reached (state=waiting_user) — it never waits for the user and never
blocks the browser executor.

Triggers
--------
- The flash-sale monitor auto-triggers when auto-checkout is enabled (the
  SHOPEE_AUTOCHECKOUT_ENABLED env var is only the initial default — it can be
  toggled live via set_auto_checkout() / POST /api/monitor/settings) for items
  priced at or below the monitor's max price.
- POST /api/checkout triggers manually at any time.

Price safety: trigger_checkout refuses items above max_price — the price
comes from the caller's (seconds-fresh) data, the DOM price is never parsed.

Thread-safety: module-level state is guarded by one lock. The browser call
runs on a daemon thread; it must NOT run on the browser executor directly
from this module — the client's own executor is inside the client.

Lazy import: importing this module never imports playwright (same invariant
as shopee_browser.py).
"""

from __future__ import annotations

import logging
import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent

try:
    import shopee_browser
except ImportError:  # pragma: no cover - same bootstrap as shopee_browser
    sys.path.insert(0, str(BASE_DIR))
    import shopee_browser

logger = logging.getLogger("shopee.checkout")

# Env knob, read at import — only the INITIAL default; the runtime value
# lives in `_auto_enabled` (settable live via set_auto_checkout()).
ENABLED = os.environ.get("SHOPEE_AUTOCHECKOUT_ENABLED", "0") == "1"

# Runtime auto-checkout flag, guarded by `_auto_enabled_lock`.
_auto_enabled = ENABLED
_auto_enabled_lock = threading.Lock()

# Module-level state, guarded by _lock:
#   _state   one of idle | running | waiting_user | failed
#   _item    the item being/having been checked out (dict or None)
#   _message human-readable detail for the UI
#   _last_at ISO timestamp of the last state change
_state = "idle"
_item: dict | None = None
_message = ""
_last_at: str | None = None
_lock = threading.Lock()


def auto_enabled() -> bool:
    """True when auto-checkout is enabled. Runtime value — the env var is
    only the initial default; set_auto_checkout() changes it live."""
    with _auto_enabled_lock:
        return _auto_enabled


def set_auto_checkout(enabled: bool) -> None:
    """Set the runtime auto-checkout flag. True makes the monitor auto-trigger
    checkout for new hot items (still stops before the final click)."""
    global _auto_enabled
    with _auto_enabled_lock:
        _auto_enabled = bool(enabled)


def trigger_checkout(item: dict, max_price: float) -> dict:
    """Start auto-checkout for `item` on a daemon thread. Never raises.

    Guards: refuses while another checkout is running, and refuses items
    priced above `max_price`. The daemon thread calls the browser client's
    checkout() (which itself runs on the browser executor and returns the
    moment the checkout page is reached) and updates the module state from
    the result: waiting_user on success, failed otherwise.

    Returns a dict the API layer can pass through as JSON."""
    global _state, _item, _message, _last_at
    with _lock:
        if _state == "running":
            return {"ok": False, "message": "Checkout sedang berjalan"}
        price = item.get("price")
        if not isinstance(price, (int, float)) or price > max_price:
            return {
                "ok": False,
                "message": f"Harga melebihi batas maksimum (Rp {max_price:,.0f})",
            }
        _state = "running"
        _item = dict(item)  # snapshot — the caller's dict may change
        _message = "Menuju halaman checkout..."
        _last_at = datetime.now(timezone.utc).isoformat()
    thread = threading.Thread(
        target=_run_checkout, args=(item, max_price), daemon=True,
        name="shopee-checkout",
    )
    thread.start()
    logger.info("🛒 auto-checkout dimulai untuk item %s", item.get("itemid"))
    return {"ok": True, "state": "running", "message": "Checkout dimulai"}


def _run_checkout(item: dict, max_price: float) -> None:
    """Run the browser checkout on the wrapper thread and update the module
    state from the result. Never raises — a failure becomes state=failed."""
    global _state, _message, _last_at
    try:
        result = shopee_browser.get_client().checkout(
            item.get("itemid"), item.get("shopid"), max_price
        )
    except Exception as e:
        logger.error("❌ checkout thread crashed: %s", e)
        result = {
            "ok": False,
            "state": "failed",
            "message": f"Checkout gagal: {e}",
        }
    with _lock:
        _state = result.get("state", "failed" if not result.get("ok") else "waiting_user")
        _message = result.get("message", "") if isinstance(result.get("message"), str) else ""
        _last_at = datetime.now(timezone.utc).isoformat()
    logger.info("✅ checkout selesai: state=%s", _state)


def checkout_status() -> dict:
    """Snapshot of the checkout state for the UI/API."""
    with _lock:
        return {
            "state": _state,
            "item": dict(_item) if _item is not None else None,
            "message": _message,
            "last_at": _last_at,
        }
