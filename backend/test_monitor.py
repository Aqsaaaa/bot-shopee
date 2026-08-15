"""Hermetic tests for the flash-sale monitor (shopee_monitor.py).

No real browser, no real thread timing: polls are injected via poll_fn and
exercised by calling _poll_once() directly; the only thread test uses a tiny
interval and a no-op poll_fn.
"""

import time

import pytest

import shopee_monitor


def _item(itemid, price, shopid=2, name="Item", image_url="img1"):
    """A normalized flash-sale item in the shape shopee._normalize_flash_items
    produces."""
    return {
        "itemid": itemid,
        "shopid": shopid,
        "name": name,
        "price": price,
        "image_url": image_url,
        "url": f"https://shopee.co.id/product/{shopid}/{itemid}",
    }


def _restore_default_settings() -> None:
    """Put the runtime settings back to the env defaults (test isolation)."""
    shopee_monitor._settings["enabled"] = shopee_monitor.ENABLED
    shopee_monitor._settings["interval"] = shopee_monitor.INTERVAL
    shopee_monitor._settings["fast_interval"] = shopee_monitor.FAST_INTERVAL
    shopee_monitor._settings["max_price"] = shopee_monitor.MAX_PRICE


@pytest.fixture(autouse=True)
def _reset_monitor_singleton():
    """The module-level _monitor singleton and the runtime _settings dict
    must never leak across tests."""
    if shopee_monitor._monitor is not None:
        shopee_monitor._monitor.stop()
    shopee_monitor._monitor = None
    _restore_default_settings()
    yield
    if shopee_monitor._monitor is not None:
        shopee_monitor._monitor.stop()
    shopee_monitor._monitor = None
    _restore_default_settings()


def test_collects_hot_items():
    """Only items priced at or below max_price are flagged, with the correct
    url/seen_at shape."""
    monitor = shopee_monitor.FlashSaleMonitor(
        interval=15.0,
        max_price=10000.0,
        poll_fn=lambda: ([
            _item(1, 5000.0, shopid=2, name="Murah"),
            _item(2, 20000.0, shopid=3, name="Mahal"),
        ], []),
    )
    monitor._poll_once()
    hot = monitor.hot_items()
    assert len(hot) == 1
    item = hot[0]
    assert item["itemid"] == 1
    assert item["shopid"] == 2
    assert item["name"] == "Murah"
    assert item["price"] == 5000.0
    assert item["image"] == "img1"
    assert item["url"] == "https://shopee.co.id/product/2/1"
    assert isinstance(item["seen_at"], str)
    assert "T" in item["seen_at"]  # ISO timestamp


def test_diffs_itemids():
    """Same itemids on the next poll -> no new flags; a new cheap itemid ->
    flagged. Items are never re-flagged."""
    monitor = shopee_monitor.FlashSaleMonitor(
        interval=15.0,
        max_price=10000.0,
        poll_fn=lambda: ([
            _item(1, 5000.0),
            _item(2, 20000.0),  # expensive: seen but never flagged
        ], []),
    )
    monitor._poll_once()
    assert len(monitor.hot_items()) == 1

    # Same itemids again -> nothing new.
    monitor._poll_once()
    assert len(monitor.hot_items()) == 1

    # A new cheap itemid -> flagged; the expensive one stays unflagged.
    monitor._poll_fn = lambda: ([
        _item(1, 5000.0),
        _item(2, 20000.0),
        _item(3, 3000.0),
    ], [])
    monitor._poll_once()
    hot = monitor.hot_items()
    assert len(hot) == 2
    assert hot[0]["itemid"] == 3  # newest first
    assert {i["itemid"] for i in hot} == {1, 3}


def test_survives_blocked_poll():
    """A blocked/error poll result must not crash the monitor and must leave
    the hot list untouched."""
    monitor = shopee_monitor.FlashSaleMonitor(
        interval=15.0,
        max_price=10000.0,
        poll_fn=lambda: ([_item(1, 5000.0)], []),
    )
    monitor._poll_once()
    assert len(monitor.hot_items()) == 1

    monitor._poll_fn = lambda: {"error": "blocked", "message": "Shopee memblokir"}
    monitor._poll_once()  # must not raise
    assert len(monitor.hot_items()) == 1

    # A poll_fn that raises must also be survived.
    def boom():
        raise RuntimeError("browser crashed")

    monitor._poll_fn = boom
    monitor._poll_once()  # must not raise
    assert len(monitor.hot_items()) == 1


def test_disabled_env(monkeypatch):
    """SHOPEE_MONITOR_ENABLED != 1 -> get_monitor() returns None."""
    monkeypatch.setenv("SHOPEE_MONITOR_ENABLED", "0")
    monkeypatch.setattr(shopee_monitor, "ENABLED", False)
    shopee_monitor._monitor = None
    assert shopee_monitor.get_monitor() is None


def test_hot_list_capped():
    """More than 50 cheap items in one poll -> the list is capped at 50,
    dropping the oldest."""
    monitor = shopee_monitor.FlashSaleMonitor(
        interval=15.0,
        max_price=10000.0,
        poll_fn=lambda: ([_item(i, 1000.0) for i in range(1, 61)], []),
    )
    monitor._poll_once()
    hot = monitor.hot_items()
    assert len(hot) == 50
    assert hot[0]["itemid"] == 60  # newest kept
    assert hot[-1]["itemid"] == 11  # oldest kept
    assert monitor.status()["hot_count"] == 50


def test_stop_stops_thread():
    """start() with a tiny interval, then stop() -> the thread is gone."""
    monitor = shopee_monitor.FlashSaleMonitor(
        interval=0.01, max_price=10000.0, poll_fn=lambda: ([], [])
    )
    monitor.start()
    thread = monitor._thread
    assert thread is not None and thread.is_alive()
    monitor.stop()
    assert not thread.is_alive()
    assert monitor._thread is None


def test_first_poll_runs_immediately():
    """The first poll happens on start(), not after the first interval."""
    calls = []
    monitor = shopee_monitor.FlashSaleMonitor(
        interval=60.0,  # long: only the immediate first poll can fire
        max_price=10000.0,
        poll_fn=lambda: calls.append(1) or ([], []),
    )
    monitor.start()
    time.sleep(0.2)
    monitor.stop()
    assert len(calls) == 1


def test_status_shape():
    monitor = shopee_monitor.FlashSaleMonitor(interval=7.5, max_price=5000.0)
    status = monitor.status()
    assert status == {
        "enabled": True,
        "interval": 7.5,
        "fast_interval": shopee_monitor.FAST_INTERVAL,
        "max_price": 5000.0,
        "hot_count": 0,
    }


def test_settings_shape():
    """settings() returns a copy of the runtime settings dict with the four
    documented keys."""
    s = shopee_monitor.settings()
    assert set(s) == {"enabled", "interval", "fast_interval", "max_price"}
    assert isinstance(s["enabled"], bool)
    assert isinstance(s["interval"], float)
    assert isinstance(s["fast_interval"], float)
    assert isinstance(s["max_price"], float)


def test_set_settings_updates_state(monkeypatch):
    """The setters change settings() live; enabling starts the monitor and
    disabling stops it (lifecycle tracked through the module helpers, which
    are stubbed so no real browser thread starts)."""
    lifecycle = []
    monkeypatch.setattr(
        shopee_monitor, "start_monitor",
        lambda: lifecycle.append("start") or None,
    )
    monkeypatch.setattr(
        shopee_monitor, "stop_monitor",
        lambda: lifecycle.append("stop") or None,
    )

    shopee_monitor.set_interval(20.0)
    assert shopee_monitor.settings()["interval"] == 20.0
    shopee_monitor.set_max_price(25000.0)
    assert shopee_monitor.settings()["max_price"] == 25000.0

    shopee_monitor.set_enabled(True)
    assert shopee_monitor.settings()["enabled"] is True
    assert lifecycle == ["start"]

    shopee_monitor.set_enabled(False)
    assert shopee_monitor.settings()["enabled"] is False
    assert lifecycle == ["start", "stop"]


def test_apply_settings_validates():
    """apply_settings rejects out-of-range / wrong-typed values before
    mutating anything, and applies valid partial updates."""
    with pytest.raises(ValueError):
        shopee_monitor.apply_settings({"interval": 1})
    with pytest.raises(ValueError):
        shopee_monitor.apply_settings({"interval": 3601})
    with pytest.raises(ValueError):
        shopee_monitor.apply_settings({"interval": True})  # bool is not a number
    with pytest.raises(ValueError):
        shopee_monitor.apply_settings({"max_price": 0})
    with pytest.raises(ValueError):
        shopee_monitor.apply_settings({"max_price": 100_000_001})
    with pytest.raises(ValueError):
        shopee_monitor.apply_settings({"enabled": "yes"})
    with pytest.raises(ValueError):
        shopee_monitor.apply_settings("interval")  # not a dict

    # Rejected calls leave the settings untouched.
    s = shopee_monitor.settings()
    assert s["interval"] == shopee_monitor.INTERVAL
    assert s["fast_interval"] == shopee_monitor.FAST_INTERVAL
    assert s["max_price"] == shopee_monitor.MAX_PRICE

    # A valid partial update is applied.
    s = shopee_monitor.apply_settings({"interval": 10})
    assert s["interval"] == 10.0
    assert s["max_price"] == shopee_monitor.MAX_PRICE  # untouched field


def test_apply_settings_validates_fast_interval():
    """fast_interval must be a number between 2 and 30 seconds; valid values
    are applied, invalid ones rejected before anything is mutated."""
    with pytest.raises(ValueError):
        shopee_monitor.apply_settings({"fast_interval": 1})
    with pytest.raises(ValueError):
        shopee_monitor.apply_settings({"fast_interval": 31})
    with pytest.raises(ValueError):
        shopee_monitor.apply_settings({"fast_interval": True})  # bool is not a number
    with pytest.raises(ValueError):
        shopee_monitor.apply_settings({"fast_interval": "3"})

    # Rejected calls leave the settings untouched.
    assert shopee_monitor.settings()["fast_interval"] == shopee_monitor.FAST_INTERVAL

    # A valid value is applied.
    s = shopee_monitor.apply_settings({"fast_interval": 5})
    assert s["fast_interval"] == 5.0
    assert s["interval"] == shopee_monitor.INTERVAL  # untouched field


def test_apply_settings_enable_starts_monitor(monkeypatch):
    """apply_settings({enabled: True}) starts the monitor; {enabled: False}
    stops it — even when the env default was off at startup (the singleton is
    created on demand by start_monitor)."""
    lifecycle = []
    monkeypatch.setattr(
        shopee_monitor, "start_monitor",
        lambda: lifecycle.append("start") or None,
    )
    monkeypatch.setattr(
        shopee_monitor, "stop_monitor",
        lambda: lifecycle.append("stop") or None,
    )

    result = shopee_monitor.apply_settings({"enabled": True})
    assert lifecycle == ["start"]
    assert result["enabled"] is True

    lifecycle.clear()
    result = shopee_monitor.apply_settings({"enabled": False})
    assert lifecycle == ["stop"]
    assert result["enabled"] is False


def test_apply_settings_enable_creates_singleton_on_demand(monkeypatch):
    """The env default off -> get_monitor() is None; after apply_settings
    enables the monitor, get_monitor() creates the singleton (with the
    current runtime interval/max_price)."""
    monkeypatch.setattr(shopee_monitor.shopee_browser, "is_available",
                        lambda: True)
    # Fresh start: disabled by default (env unset) -> None.
    assert shopee_monitor.get_monitor() is None

    lifecycle = []

    def fake_start_monitor():
        lifecycle.append("start")
        return shopee_monitor.get_monitor()  # real creation path

    monkeypatch.setattr(shopee_monitor, "start_monitor", fake_start_monitor)

    shopee_monitor.apply_settings({"enabled": True, "interval": 30})
    assert lifecycle == ["start"]
    mon = shopee_monitor.get_monitor()
    assert mon is not None
    assert mon._interval == 30.0
    assert mon._max_price == shopee_monitor.MAX_PRICE


def test_poll_triggers_checkout_when_auto_enabled(monkeypatch):
    """A new hot item triggers auto-checkout when SHOPEE_AUTOCHECKOUT_ENABLED
    is on; nothing is triggered when it is off. The trigger runs after the
    lock is released and never breaks the poll."""
    import shopee_checkout

    calls = []
    monkeypatch.setattr(shopee_checkout, "auto_enabled", lambda: True)
    monkeypatch.setattr(
        shopee_checkout,
        "trigger_checkout",
        lambda item, max_price: calls.append((item, max_price)) or {"ok": True},
    )
    monitor = shopee_monitor.FlashSaleMonitor(
        interval=15.0,
        max_price=10000.0,
        poll_fn=lambda: ([_item(1, 5000.0)], []),
    )
    monitor._poll_once()
    assert len(calls) == 1
    assert calls[0][0]["itemid"] == 1
    assert calls[0][0]["price"] == 5000.0
    assert calls[0][1] == 10000.0  # monitor's max price passed through

    # Disabled -> a new cheap item is flagged but never triggers checkout.
    calls.clear()
    monkeypatch.setattr(shopee_checkout, "auto_enabled", lambda: False)
    monitor._poll_fn = lambda: ([_item(2, 3000.0)], [])
    monitor._poll_once()
    assert calls == []
    assert {i["itemid"] for i in monitor.hot_items()} == {1, 2}


def test_poll_checkout_trigger_failure_survived(monkeypatch):
    """A raising trigger_checkout must not break the poll — the hot item is
    still flagged and the monitor keeps running."""
    import shopee_checkout

    monkeypatch.setattr(shopee_checkout, "auto_enabled", lambda: True)

    def boom(item, max_price):
        raise RuntimeError("checkout wrapper crashed")

    monkeypatch.setattr(shopee_checkout, "trigger_checkout", boom)
    monitor = shopee_monitor.FlashSaleMonitor(
        interval=15.0,
        max_price=10000.0,
        poll_fn=lambda: ([_item(1, 5000.0)], []),
    )
    monitor._poll_once()  # must not raise
    assert len(monitor.hot_items()) == 1


# ---------------------------------------------------------------------------
# Session-boundary fast polling
# ---------------------------------------------------------------------------

def test_next_interval_no_sessions_uses_normal():
    """No known session starts -> the normal interval."""
    assert shopee_monitor._next_interval([], 1000.0, 15.0, 3.0) == 15.0


def test_next_interval_fast_before_start():
    """Session starts in 10s -> fast interval."""
    assert shopee_monitor._next_interval([1010.0], 1000.0, 15.0, 3.0) == 3.0


def test_next_interval_fast_after_start():
    """Session started 30s ago (within FAST_AFTER=60) -> fast interval."""
    assert shopee_monitor._next_interval([970.0], 1000.0, 15.0, 3.0) == 3.0


def test_next_interval_normal_outside_window():
    """Session started 3 minutes ago, or starts in 2 minutes -> normal."""
    assert shopee_monitor._next_interval([820.0], 1000.0, 15.0, 3.0) == 15.0
    assert shopee_monitor._next_interval([1120.0], 1000.0, 15.0, 3.0) == 15.0


def test_next_interval_boundaries_inclusive():
    """Exactly FAST_BEFORE before a start and exactly FAST_AFTER after a
    start are still fast; just outside the window is normal."""
    fb = shopee_monitor.FAST_BEFORE
    fa = shopee_monitor.FAST_AFTER
    assert shopee_monitor._next_interval([1000.0 + fb], 1000.0, 15.0, 3.0) == 3.0
    assert shopee_monitor._next_interval([1000.0 - fa], 1000.0, 15.0, 3.0) == 3.0
    assert shopee_monitor._next_interval(
        [1000.0 + fb + 0.1], 1000.0, 15.0, 3.0) == 15.0
    assert shopee_monitor._next_interval(
        [1000.0 - fa - 0.1], 1000.0, 15.0, 3.0) == 15.0


def test_poll_fn_contract_stores_session_starts():
    """A poll_fn returning (items, starts) -> the monitor stores the starts
    for the next sleep decision and still processes the items normally."""
    monitor = shopee_monitor.FlashSaleMonitor(
        interval=15.0,
        max_price=10000.0,
        poll_fn=lambda: ([_item(1, 5000.0)], [1234567890.0, 1234567990.0]),
    )
    monitor._poll_once()
    assert monitor._session_starts == [1234567890.0, 1234567990.0]
    assert len(monitor.hot_items()) == 1


def test_poll_loop_uses_next_interval(monkeypatch):
    """The poll loop picks its sleep via _next_interval with the last known
    session starts and the runtime normal/fast intervals."""
    calls = []
    monkeypatch.setattr(
        shopee_monitor, "_next_interval",
        lambda starts, now, normal, fast: calls.append((starts, normal, fast))
        or 0.01,
    )
    monitor = shopee_monitor.FlashSaleMonitor(
        interval=15.0,
        max_price=10000.0,
        poll_fn=lambda: ([_item(1, 5000.0)], [1111111111.0]),
    )
    monitor.start()
    time.sleep(0.2)
    monitor.stop()
    assert calls, "poll loop never called _next_interval"
    starts, normal, fast = calls[0]
    assert starts == [1111111111.0]  # last known session starts passed through
    assert normal == shopee_monitor.INTERVAL
    assert fast == shopee_monitor.FAST_INTERVAL