"""Hermetic tests for the auto-checkout wrapper (shopee_checkout.py).

No real browser: the browser client is faked at the get_client() boundary.
The wrapper thread is real but its work is a no-op fake, so state updates
land within milliseconds.
"""

import threading
import time
from types import SimpleNamespace

import pytest

import shopee_browser
import shopee_checkout


@pytest.fixture(autouse=True)
def _reset_state():
    """Module-level checkout state and the runtime auto flag must never leak
    across tests."""
    with shopee_checkout._lock:
        shopee_checkout._state = "idle"
        shopee_checkout._item = None
        shopee_checkout._message = ""
        shopee_checkout._last_at = None
    with shopee_checkout._auto_enabled_lock:
        shopee_checkout._auto_enabled = shopee_checkout.ENABLED
    yield
    with shopee_checkout._lock:
        shopee_checkout._state = "idle"
        shopee_checkout._item = None
        shopee_checkout._message = ""
        shopee_checkout._last_at = None
    with shopee_checkout._auto_enabled_lock:
        shopee_checkout._auto_enabled = shopee_checkout.ENABLED


def _item(itemid=1, shopid=2, price=5000.0):
    return {"itemid": itemid, "shopid": shopid, "name": "Murah", "price": price}


def _wait_for_state(state: str, timeout: float = 2.0) -> dict:
    """Poll checkout_status() until the wrapper thread lands on `state`."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = shopee_checkout.checkout_status()
        if status["state"] == state:
            return status
        time.sleep(0.01)
    return shopee_checkout.checkout_status()


def test_trigger_checkout_runs_and_updates_state(monkeypatch):
    """A successful browser checkout -> state becomes waiting_user with the
    item snapshot and a message for the UI."""
    fake_client = SimpleNamespace(
        checkout=lambda itemid, shopid, max_price: {
            "ok": True,
            "state": "waiting_user",
            "message": "Checkout siap — klik 'Buat Pesanan' di jendela browser untuk menyelesaikan",
            "itemid": itemid,
            "shopid": shopid,
        }
    )
    monkeypatch.setattr(shopee_browser, "get_client", lambda: fake_client)

    result = shopee_checkout.trigger_checkout(_item(), max_price=10000.0)
    assert result["ok"] is True
    assert result["state"] == "running"

    status = _wait_for_state("waiting_user")
    assert status["state"] == "waiting_user"
    assert status["item"]["itemid"] == 1
    assert status["item"]["shopid"] == 2
    assert "Buat Pesanan" in status["message"]
    assert status["last_at"] is not None


def test_trigger_refuses_over_max_price(monkeypatch):
    """Price above max_price -> refused, state stays idle, no browser call."""
    calls = []
    fake_client = SimpleNamespace(
        checkout=lambda itemid, shopid, max_price: calls.append(itemid) or {}
    )
    monkeypatch.setattr(shopee_browser, "get_client", lambda: fake_client)

    result = shopee_checkout.trigger_checkout(_item(price=20000.0), max_price=10000.0)
    assert result["ok"] is False
    assert "batas" in result["message"]
    assert shopee_checkout.checkout_status()["state"] == "idle"
    assert calls == []


def test_trigger_refuses_when_running(monkeypatch):
    """A checkout already in flight -> second trigger refused with
    "sedang berjalan"."""
    release = threading.Event()

    def fake_checkout(itemid, shopid, max_price):
        release.wait(5)  # block until the test releases the first checkout
        return {"ok": True, "state": "waiting_user", "message": "ok"}

    fake_client = SimpleNamespace(checkout=fake_checkout)
    monkeypatch.setattr(shopee_browser, "get_client", lambda: fake_client)

    first = shopee_checkout.trigger_checkout(_item(), max_price=10000.0)
    assert first["ok"] is True
    assert shopee_checkout.checkout_status()["state"] == "running"

    second = shopee_checkout.trigger_checkout(_item(itemid=9), max_price=10000.0)
    assert second["ok"] is False
    assert "sedang berjalan" in second["message"]

    release.set()  # let the first checkout finish so the thread exits
    _wait_for_state("waiting_user")


def test_trigger_never_raises(monkeypatch):
    """A crashing browser checkout -> state=failed, trigger_checkout itself
    never raises."""
    def boom(*a, **k):
        raise RuntimeError("chromium crashed")

    monkeypatch.setattr(shopee_browser, "get_client", boom)
    result = shopee_checkout.trigger_checkout(_item(), max_price=10000.0)
    assert result["ok"] is True  # the trigger itself succeeded
    status = _wait_for_state("failed")
    assert status["state"] == "failed"
    assert "chromium crashed" in status["message"]


def test_auto_enabled_env(monkeypatch):
    """SHOPEE_AUTOCHECKOUT_ENABLED is only the INITIAL default: the env value
    at import time seeds the runtime flag. Verified with a fresh module load
    (the module is imported before this test runs)."""
    import importlib

    monkeypatch.setenv("SHOPEE_AUTOCHECKOUT_ENABLED", "1")
    importlib.reload(shopee_checkout)
    assert shopee_checkout.auto_enabled() is True

    monkeypatch.setenv("SHOPEE_AUTOCHECKOUT_ENABLED", "0")
    importlib.reload(shopee_checkout)
    assert shopee_checkout.auto_enabled() is False


def test_set_auto_checkout_runtime():
    """The runtime flag overrides the env default live: with the env off the
    default is False, and set_auto_checkout(True) flips auto_enabled() to
    True without a restart."""
    with shopee_checkout._auto_enabled_lock:
        shopee_checkout._auto_enabled = shopee_checkout.ENABLED
    assert shopee_checkout.auto_enabled() is False  # env default (off)

    shopee_checkout.set_auto_checkout(True)
    assert shopee_checkout.auto_enabled() is True

    shopee_checkout.set_auto_checkout(False)
    assert shopee_checkout.auto_enabled() is False