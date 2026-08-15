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

Runtime settings: the env knobs (SHOPEE_MONITOR_*) are only the INITIAL
defaults read at import. The actual runtime values live in the module-level
`_settings` dict and can be changed live via set_enabled()/set_interval()/
set_fast_interval()/set_max_price() or apply_settings() (exposed as POST
/api/monitor/settings). Enabling at runtime starts the monitor thread on
demand; disabling stops it.

Session-boundary fast polling: the poll fn returns the flash-sale session
start times (epoch seconds) extracted from the captured get_all_sessions
body. When any session is about to start (within FAST_BEFORE seconds) or has
just started (within FAST_AFTER seconds), the poll loop sleeps the
fast_interval (default 3s) instead of the normal interval — gimmick items
(1-10 units) sell out in seconds right at session start, so a 15s cadence is
too slow there.

Lazy import: importing this module never imports playwright (same invariant
as shopee_browser.py).
"""

from __future__ import annotations

import logging
import os
import sys
import threading
import time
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

# Env knobs, read at import (same style as shopee_browser.py). These are only
# the INITIAL defaults — the runtime values live in `_settings` below and can
# be changed live via the set_* functions / apply_settings().
ENABLED = os.environ.get("SHOPEE_MONITOR_ENABLED", "0") == "1"
INTERVAL = float(os.environ.get("SHOPEE_MONITOR_INTERVAL", "15"))
FAST_INTERVAL = float(os.environ.get("SHOPEE_MONITOR_FAST_INTERVAL", "3"))
MAX_PRICE = float(os.environ.get("SHOPEE_MONITOR_MAX_PRICE", "10000"))

# Session-boundary fast-polling window: when a session start is within
# FAST_BEFORE seconds before or FAST_AFTER seconds after `now`, the poll loop
# uses the fast_interval instead of the normal interval.
FAST_BEFORE = 30.0
FAST_AFTER = 60.0

# Runtime settings, guarded by `_settings_lock`. Mutated only through the
# set_* functions and apply_settings(); read through settings(). The poll
# loop reads `_settings["interval"]`/`_settings["fast_interval"]` on every
# sleep, so a runtime change takes effect without a restart.
_settings_lock = threading.Lock()
_settings = {
    "enabled": ENABLED,
    "interval": INTERVAL,
    "fast_interval": FAST_INTERVAL,
    "max_price": MAX_PRICE,
}

# The hot list never grows past this; the oldest entries are dropped.
MAX_HOT_ITEMS = 50

SHOPEE_BASE = "https://shopee.co.id"


def _session_starts(sessions_body: dict | None) -> list[float]:
    """Epoch start times (seconds) of every flash-sale session in the
    captured get_all_sessions body.

    Defensive about key names, same as shopee._normalize_session. Sessions
    without a usable start time are skipped — a 0/absent start is useless for
    boundary detection."""
    if not sessions_body:
        return []
    raw_sessions = sessions_body.get("sessions") or sessions_body.get("data") or []
    starts = []
    for s in raw_sessions:
        if not isinstance(s, dict):
            continue
        start = shopee._normalize_session(s).get("start_time") or 0
        if isinstance(start, (int, float)) and start > 0:
            starts.append(float(start))
    return starts


def _next_interval(session_starts: list[float], now: float, normal: float,
                   fast: float) -> float:
    """Pick the poll interval for this moment: `fast` when any session start
    is within FAST_BEFORE seconds before or FAST_AFTER seconds after `now`
    (gimmick items sell out in seconds right at session start), else
    `normal`. Boundaries are inclusive."""
    for start in session_starts:
        if start - FAST_BEFORE <= now <= start + FAST_AFTER:
            return fast
    return normal


def _default_poll_fn() -> tuple[list[dict], list[float]] | None:
    """Poll the browser client directly — bypasses shopee.py's 300s cache
    (stale data is useless for winning flash-sale items).

    Returns (items, session_starts): the normalized flash-sale items (same
    shape as shopee._normalize_flash_items) plus the epoch start times of
    every session in the captured get_all_sessions body (used for
    session-boundary fast polling). Returns None when the poll was
    blocked/failed. An empty items list is a legitimate result: no live
    flash-sale session (the session starts are still reported)."""
    result = shopee_browser.get_client().flash_sale()
    if not result.get("ok"):
        return None
    captured = result.get("captured") or {}
    sessions_body = captured.get("api/v4/flash_sale/get_all_sessions")
    if sessions_body is not None and sessions_body.get("error"):
        # WAF error bodies arrive wrapped in HTTP 200 — treat as blocked.
        return None
    starts = _session_starts(sessions_body)
    items_body = captured.get("api/v4/flash_sale/flash_sale_batch_get_items")
    if items_body is None:
        return [], starts  # no live session — the SPA never fired the items call
    if items_body.get("error"):
        return None
    raw_items = items_body.get("items") or items_body.get("data") or []
    return shopee._normalize_flash_items(raw_items), starts


class FlashSaleMonitor:
    """Daemon thread that polls the flash sale and collects hot items.

    Thread-safe: the hot list and seen-itemids are guarded by one lock, so
    Flask requests can read hot_items()/status() while the poll thread
    mutates them."""

    def __init__(self, interval: float, max_price: float, poll_fn=None,
                 enabled: bool = True, fast_interval: float | None = None):
        self._enabled = bool(enabled)
        self._interval = float(interval)
        self._fast_interval = (
            float(fast_interval) if fast_interval is not None else FAST_INTERVAL
        )
        self._max_price = float(max_price)
        self._poll_fn = poll_fn if poll_fn is not None else _default_poll_fn
        self._hot: list[dict] = []
        self._seen_itemids: set[int] = set()
        # Last known session start times (epoch seconds) from the poll fn;
        # used by _run to pick the fast/normal sleep. Written and read only
        # on the poll thread, so no lock is needed.
        self._session_starts: list[float] = []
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
            if self._enabled:
                self._poll_once()
            # Event.wait is an interruptible sleep: stop() wakes it instantly.
            # The interval is read from the runtime settings on every sleep,
            # so set_interval()/set_fast_interval() take effect without a
            # restart. Around a session start (last known session_starts) the
            # fast_interval is used so gimmick items are caught in seconds.
            normal = _settings["interval"]
            fast = _settings["fast_interval"]
            sleep = _next_interval(self._session_starts, time.time(), normal, fast)
            self._stop_event.wait(sleep)

    # ------------------------------------------------------------------
    # Polling
    # ------------------------------------------------------------------

    def _poll_once(self) -> None:
        """One poll cycle: fetch items, diff itemids, flag new cheap items.

        Never raises: a failed/blocked poll logs a warning and leaves the
        hot list untouched — the thread must survive Shopee's WAF walls."""
        try:
            result = self._poll_fn()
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
            items, starts = result
        except Exception as e:
            logger.warning("⚠️ flash-sale monitor poll failed: %s", e)
            return
        # Remember the session start times for the next sleep decision.
        self._session_starts = [
            float(s) for s in starts if isinstance(s, (int, float))
        ]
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
                "enabled": self._enabled,
                "interval": self._interval,
                "fast_interval": self._fast_interval,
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
    monitor is disabled (runtime settings) or playwright is unavailable (the
    browser client can't run).

    The singleton can be created ON DEMAND: if the env default was off at
    startup, get_monitor() returns None — but the moment `enabled` is flipped
    at runtime, the next call creates it (when playwright is available)."""
    global _monitor
    with _monitor_lock:
        if not _settings["enabled"]:
            return None
        if _monitor is None:
            if not shopee_browser.is_available():
                logger.warning(
                    "⚠️ flash-sale monitor disabled — playwright not available"
                )
                return None
            _monitor = FlashSaleMonitor(
                interval=_settings["interval"],
                fast_interval=_settings["fast_interval"],
                max_price=_settings["max_price"],
            )
        return _monitor


def start_monitor() -> FlashSaleMonitor | None:
    """Start the singleton monitor if enabled. Returns the monitor or None."""
    mon = get_monitor()
    if mon is not None:
        mon.start()
    return mon


def stop_monitor() -> None:
    """Stop the singleton monitor thread (safe when not running). The
    singleton itself is kept so the hot list survives a disable/enable
    cycle; get_monitor() only returns it again once enabled."""
    global _monitor
    with _monitor_lock:
        if _monitor is not None:
            _monitor.stop()


# ---------------------------------------------------------------------------
# Runtime settings (POST /api/monitor/settings)
# ---------------------------------------------------------------------------

def settings() -> dict:
    """Copy of the current runtime settings
    (enabled/interval/fast_interval/max_price)."""
    with _settings_lock:
        return dict(_settings)


def set_enabled(enabled: bool) -> None:
    """Set the runtime enabled flag and keep the singleton thread in sync:
    True starts the monitor (creating the singleton on demand — even when the
    env default was off at startup), False stops it."""
    with _settings_lock:
        _settings["enabled"] = bool(enabled)
    if enabled:
        start_monitor()
    else:
        stop_monitor()


def set_interval(interval: float) -> None:
    """Set the runtime poll interval in seconds. Takes effect on the next
    sleep of the poll loop — no restart needed."""
    with _settings_lock:
        _settings["interval"] = float(interval)
    _sync_singleton()


def set_fast_interval(fast_interval: float) -> None:
    """Set the runtime fast poll interval in seconds (used around session
    start times). Takes effect on the next sleep of the poll loop."""
    with _settings_lock:
        _settings["fast_interval"] = float(fast_interval)
    _sync_singleton()


def set_max_price(max_price: float) -> None:
    """Set the runtime hot-item price threshold in Rupiah."""
    with _settings_lock:
        _settings["max_price"] = float(max_price)
    _sync_singleton()


def apply_settings(data: dict) -> dict:
    """Apply a partial settings dict and return settings().

    Accepts any subset of {"enabled", "interval", "fast_interval",
    "max_price"}. Every present field is validated BEFORE anything is mutated
    (no partial application): interval must be between 5 and 3600 seconds,
    fast_interval between 2 and 30 seconds, max_price between >0 and
    100_000_000, enabled must be a bool. Raises ValueError on invalid values.
    Enabling starts the monitor singleton thread (on demand); disabling stops
    it."""
    if not isinstance(data, dict):
        raise ValueError("data harus berupa objek")
    interval = data.get("interval")
    if interval is not None:
        if isinstance(interval, bool) or not isinstance(interval, (int, float)):
            raise ValueError("interval harus berupa angka (detik)")
        interval = float(interval)
        if not 5 <= interval <= 3600:
            raise ValueError("interval harus antara 5 dan 3600 detik")
    fast_interval = data.get("fast_interval")
    if fast_interval is not None:
        if isinstance(fast_interval, bool) or not isinstance(fast_interval, (int, float)):
            raise ValueError("fast_interval harus berupa angka (detik)")
        fast_interval = float(fast_interval)
        if not 2 <= fast_interval <= 30:
            raise ValueError("fast_interval harus antara 2 dan 30 detik")
    max_price = data.get("max_price")
    if max_price is not None:
        if isinstance(max_price, bool) or not isinstance(max_price, (int, float)):
            raise ValueError("max_price harus berupa angka (Rupiah)")
        max_price = float(max_price)
        if not 0 < max_price <= 100_000_000:
            raise ValueError("max_price harus lebih dari 0 dan maksimal 100.000.000")
    enabled = data.get("enabled")
    if enabled is not None and not isinstance(enabled, bool):
        raise ValueError("enabled harus berupa boolean")

    if enabled is not None:
        set_enabled(enabled)
    if interval is not None:
        set_interval(interval)
    if fast_interval is not None:
        set_fast_interval(fast_interval)
    if max_price is not None:
        set_max_price(max_price)
    return settings()


def _sync_singleton() -> None:
    """Push the current runtime interval/fast_interval/max_price into the
    live singleton (if any) so status() and the auto-checkout price gate
    reflect the latest values."""
    with _settings_lock:
        interval = _settings["interval"]
        fast_interval = _settings["fast_interval"]
        max_price = _settings["max_price"]
    with _monitor_lock:
        mon = _monitor
    if mon is None:
        return
    with mon._lock:
        mon._interval = interval
        mon._fast_interval = fast_interval
        mon._max_price = max_price