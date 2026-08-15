"""Flash-sale monitor: a background thread that watches the flash sale for
ultra-cheap items and surfaces them.

Why this exists
---------------
Flash-sale gimmick items (1-10 units) sell out in seconds. The regular
flash_sale() path caches for 300s, so by the time a cached result is served
the cheap items are gone. This monitor polls the browser client DIRECTLY
(bypassing shopee.py's cache) every SHOPEE_MONITOR_INTERVAL seconds, diffs
itemids against what it has already seen, and flags NEW items priced at or
below SHOPEE_MONITOR_MAX_PRICE as "hot".

This module is the SAFE half of the flash-sale feature: it only watches and
reports. It never buys anything — auto-buy is a separate, explicitly-approved
step.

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
    import shopee  # reuse _normalize_flash_items
    import shopee_browser  # reuse get_client()/is_available()
except ImportError:  # pragma: no cover - same bootstrap as shopee_browser
    sys.path.insert(0, str(BASE_DIR))
    import shopee
    import shopee_browser

logger = logging.getLogger("shopee.monitor")

# Env knobs, read at import (same style as shopee_browser.py).
ENABLED = os.environ.get("SHOPEE_MONITOR_ENABLED", "0") == "1"
INTERVAL = float(os.environ.get("SHOPEE_MONITOR_INTERVAL", "15"))
MAX_PRICE = float(os.environ.get("SHOPEE_MONITOR_MAX_PRICE", "10000"))

# The hot list never grows past this; the oldest entries are dropped.
MAX_HOT_ITEMS = 50

SHOPEE_BASE = "https://shopee.co.id"


def _default_poll_fn() -> list[dict] | None:
    """Poll the browser client directly — bypasses shopee.py's 300s cache
    (stale data is useless for winning flash-sale items).

    Returns the normalized flash-sale items (same shape as
    shopee._normalize_flash_items) or None when the poll was blocked/failed.
    An empty list is a legitimate result: no live flash-sale session."""
    result = shopee_browser.get_client().flash_sale()
    if not result.get("ok"):
        return None
    captured = result.get("captured") or {}
    sessions_body = captured.get("api/v4/flash_sale/get_all_sessions")
    if sessions_body is not None and sessions_body.get("error"):
        # WAF error bodies arrive wrapped in HTTP 200 — treat as blocked.
        return None
    items_body = captured.get("api/v4/flash_sale/flash_sale_batch_get_items")
    if items_body is None:
        return []  # no live session — the SPA never fired the items call
    if items_body.get("error"):
        return None
    raw_items = items_body.get("items") or items_body.get("data") or []
    return shopee._normalize_flash_items(raw_items)


class FlashSaleMonitor:
    """Daemon thread that polls the flash sale and collects hot items.

    Thread-safe: the hot list and seen-itemids are guarded by one lock, so
    Flask requests can read hot_items()/status() while the poll thread
    mutates them."""

    def __init__(self, interval: float, max_price: float, poll_fn=None):
        self._interval = float(interval)
        self._max_price = float(max_price)
        self._poll_fn = poll_fn if poll_fn is not None else _default_poll_fn
        self._hot: list[dict] = []
        self._seen_itemids: set[int] = set()
        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Start the daemon poll thread. The first poll runs immediately,
        then the loop sleeps `interval` seconds between polls."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_event.clear()
            self._thread = threading.Thread(
                target=self._run, daemon=True, name="flash-sale-monitor"
            )
            self._thread.start()

    def stop(self) -> None:
        """Signal the poll thread to stop and wait for it to exit. Safe to
        call when the monitor was never started."""
        self._stop_event.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=5.0)
            self._thread = None

    def _run(self) -> None:
        while not self._stop_event.is_set():
            self._poll_once()
            # Event.wait is an interruptible sleep: stop() wakes it instantly.
            self._stop_event.wait(self._interval)

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------

    def _poll_once(self) -> None:
        """One poll cycle: fetch items, diff itemids, flag new cheap items.

        Never raises: a failed/blocked poll logs a warning and leaves the
        hot list untouched — the thread must survive Shopee's WAF walls."""
        try:
            result = self._poll_fn()
        except Exception as e:
            logger.warning("⚠️ flash-sale monitor poll failed: %s", e)
            return
        if result is None:
            logger.warning(
                "⚠️ flash-sale monitor poll blocked/failed — keeping hot list"
            )
            return
        if isinstance(result, dict) and result.get("error"):
            logger.warning(
                "⚠️ flash-sale monitor poll blocked: %s",
                result.get("message") or result.get("error"),
            )
            return
        items = result if isinstance(result, list) else []
        now = datetime.now(timezone.utc).isoformat()
        new_hot: list[dict] = []
        with self._lock:
            for item in items:
                if not isinstance(item, dict):
                    continue
                itemid = item.get("itemid")
                if not isinstance(itemid, int):
                    continue
                if itemid in self._seen_itemids:
                    continue  # never re-flag an item
                self._seen_itemids.add(itemid)
                price = item.get("price")
                if not isinstance(price, (int, float)):
                    continue
                if price > self._max_price:
                    continue
                shopid = item.get("shopid")
                new_hot.append(
                    {
                        "itemid": itemid,
                        "shopid": shopid if isinstance(shopid, int) else 0,
                        "name": item.get("name") if isinstance(item.get("name"), str) else "",
                        "price": price,
                        "image": item.get("image_url") or item.get("image") or "",
                        "url": item.get("url")
                        or f"{SHOPEE_BASE}/product/{shopid}/{itemid}",
                        "seen_at": now,
                    }
                )
            if new_hot:
                self._hot.extend(new_hot)  # append; oldest at the front
                self._hot = self._hot[-MAX_HOT_ITEMS:]  # drop oldest
                logger.info(
                    "🔥 %d item murah baru terdeteksi (total %d)",
                    len(new_hot), len(self._hot),
                )
        # Auto-checkout runs AFTER the lock is released — the browser call
        # must never hold the monitor lock.
        for item in new_hot:
            self._maybe_auto_checkout(item)

    def _maybe_auto_checkout(self, item: dict) -> None:
        """Auto-trigger checkout for a hot item when enabled
        (SHOPEE_AUTOCHECKOUT_ENABLED=1) and the price is within the monitor's
        max price. Never raises — a checkout failure must not break the poll.

        shopee_checkout is imported lazily: it imports shopee_browser (as
        this module does), so a module-level import would be a cycle."""
        try:
            import shopee_checkout
        except ImportError:  # pragma: no cover - module ships with the backend
            return
        try:
            if not shopee_checkout.auto_enabled():
                return
            price = item.get("price")
            if not isinstance(price, (int, float)) or price > self._max_price:
                return
            result = shopee_checkout.trigger_checkout(item, self._max_price)
            if result.get("ok"):
                logger.info("🛒 auto-checkout dimulai untuk item %s", item.get("itemid"))
            else:
                logger.info(
                    "🛒 auto-checkout dilewati untuk item %s: %s",
                    item.get("itemid"), result.get("message"),
                )
        except Exception as e:
            logger.warning("⚠️ auto-checkout trigger gagal: %s", e)

    # ------------------------------------------------------------------
    # Read API
    # ------------------------------------------------------------------

    def hot_items(self) -> list[dict]:
        """Copy of the hot list, newest first."""
        with self._lock:
            return list(reversed(self._hot))

    def status(self) -> dict:
        """Monitor configuration + hot-list size."""
        with self._lock:
            return {
                "enabled": True,
                "interval": self._interval,
                "max_price": self._max_price,
                "hot_count": len(self._hot),
            }


# ---------------------------------------------------------------------------
# Module-level singleton helpers (mirror shopee_browser.py's style)
# ---------------------------------------------------------------------------

_monitor: FlashSaleMonitor | None = None
_monitor_lock = threading.Lock()


def get_monitor() -> FlashSaleMonitor | None:
    """Return the process-wide FlashSaleMonitor singleton, or None when the
    monitor is disabled (SHOPEE_MONITOR_ENABLED != "1") or playwright is
    unavailable (the browser client can't run)."""
    global _monitor
    with _monitor_lock:
        if _monitor is None:
            if not ENABLED:
                return None
            if not shopee_browser.is_available():
                logger.warning(
                    "⚠️ flash-sale monitor disabled — playwright not available"
                )
                return None
            _monitor = FlashSaleMonitor(interval=INTERVAL, max_price=MAX_PRICE)
        return _monitor


def start_monitor() -> FlashSaleMonitor | None:
    """Start the singleton monitor if enabled. Returns the monitor or None."""
    mon = get_monitor()
    if mon is not None:
        mon.start()
    return mon


def stop_monitor() -> None:
    """Stop the singleton monitor thread (safe when not running)."""
    global _monitor
    with _monitor_lock:
        if _monitor is not None:
            _monitor.stop()