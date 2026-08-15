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


@pytest.fixture(autouse=True)
def _reset_monitor_singleton():
    """The module-level _monitor singleton must never leak across tests."""
    if shopee_monitor._monitor is not None:
        shopee_monitor._monitor.stop()
    shopee_monitor._monitor = None
    yield
    if shopee_monitor._monitor is not None:
        shopee_monitor._monitor.stop()
    shopee_monitor._monitor = None


def test_collects_hot_items():
    """Only items priced at or below max_price are flagged, with the correct
    url/seen_at shape."""
    monitor = shopee_monitor.FlashSaleMonitor(
        interval=15.0,
        max_price=10000.0,
        poll_fn=lambda: [
            _item(1, 5000.0, shopid=2, name="Murah"),
            _item(2, 20000.0, shopid=3, name="Mahal"),
        ],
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
        poll_fn=lambda: [
            _item(1, 5000.0),
            _item(2, 20000.0),  # expensive: seen but never flagged
        ],
    )
    monitor._poll_once()
    assert len(monitor.hot_items()) == 1

    # Same itemids again -> nothing new.
    monitor._poll_once()
    assert len(monitor.hot_items()) == 1

    # A new cheap itemid -> flagged; the expensive one stays unflagged.
    monitor._poll_fn = lambda: [
        _item(1, 5000.0),
        _item(2, 20000.0),
        _item(3, 3000.0),
    ]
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
        poll_fn=lambda: [_item(1, 5000.0)],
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
        poll_fn=lambda: [_item(i, 1000.0) for i in range(1, 61)],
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
        interval=0.01, max_price=10000.0, poll_fn=lambda: []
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
        poll_fn=lambda: calls.append(1) or [],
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
        "max_price": 5000.0,
        "hot_count": 0,
    }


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
        poll_fn=lambda: [_item(1, 5000.0)],
    )
    monitor._poll_once()
    assert len(calls) == 1
    assert calls[0][0]["itemid"] == 1
    assert calls[0][0]["price"] == 5000.0
    assert calls[0][1] == 10000.0  # monitor's max price passed through

    # Disabled -> a new cheap item is flagged but never triggers checkout.
    calls.clear()
    monkeypatch.setattr(shopee_checkout, "auto_enabled", lambda: False)
    monitor._poll_fn = lambda: [_item(2, 3000.0)]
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
        poll_fn=lambda: [_item(1, 5000.0)],
    )
    monitor._poll_once()  # must not raise
    assert len(monitor.hot_items()) == 1