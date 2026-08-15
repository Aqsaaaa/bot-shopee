"""Tests for the Flask API (app.py) — endpoints, no browser."""

import json
import time
from types import SimpleNamespace

import pytest

import app as appmod
import shopee
import shopee_playwright as sw


@pytest.fixture()
def client():
    appmod.app.config["TESTING"] = True
    return appmod.app.test_client()


@pytest.fixture(autouse=True)
def _reset_runtime_settings():
    """Runtime monitor/checkout settings (POST /api/monitor/settings mutates
    module state) must never leak across tests."""
    import shopee_monitor
    import shopee_checkout

    def restore():
        shopee_monitor._settings["enabled"] = shopee_monitor.ENABLED
        shopee_monitor._settings["interval"] = shopee_monitor.INTERVAL
        shopee_monitor._settings["fast_interval"] = shopee_monitor.FAST_INTERVAL
        shopee_monitor._settings["max_price"] = shopee_monitor.MAX_PRICE
        with shopee_checkout._auto_enabled_lock:
            shopee_checkout._auto_enabled = shopee_checkout.ENABLED

    restore()
    yield
    restore()


def _fresh_cache_payload():
    return {
        "saved_at": time.time(),
        "cookies": [
            {"name": "SPC_CDS", "value": "x", "domain": ".shopee.co.id", "path": "/"},
            {"name": "SPC_EC", "value": "y", "domain": ".shopee.co.id", "path": "/"},
        ],
        "cookie_string": "SPC_CDS=x; SPC_EC=y",
    }


def test_health_reports_status(client, monkeypatch, tmp_path):
    cache = tmp_path / "c.json"
    cache.write_text(json.dumps(_fresh_cache_payload()))
    monkeypatch.setattr(sw, "DEFAULT_CACHE_PATH", cache)
    monkeypatch.setattr(shopee, "_load_cookies", lambda: "a=1")

    r = client.get("/api/health")
    assert r.status_code == 200
    body = r.get_json()
    assert body["has_cookies"] is True
    assert body["cookie_status"] == "fresh"
    assert body["has_spc_cds"] is True
    assert body["has_spc_ec"] is True
    assert isinstance(body["last_refresh_at"], str)  # ISO timestamp
    assert body["last_refresh_at"].endswith("+00:00")
    assert body["last_refresh_age_seconds"] >= 0
    assert body["cookie_count"] == 2
    assert isinstance(body["playwright_available"], bool)
    assert isinstance(body["auto_refresh_enabled"], bool)
    assert isinstance(body["refresh_failures"], int)
    assert body["refresh_failures"] >= 0


def test_health_reflects_auto_refresh_settings(client, monkeypatch, tmp_path):
    cache = tmp_path / "c.json"
    cache.write_text(json.dumps(_fresh_cache_payload()))
    monkeypatch.setattr(sw, "DEFAULT_CACHE_PATH", cache)
    monkeypatch.setattr(shopee, "AUTO_REFRESH_ON_BLOCK", False)
    body = client.get("/api/health").get_json()
    assert body["auto_refresh_enabled"] is False


def test_health_reports_stale_when_cache_old(client, monkeypatch, tmp_path):
    payload = _fresh_cache_payload()
    payload["saved_at"] = time.time() - sw.CACHE_TTL_SECONDS - 10
    cache = tmp_path / "c.json"
    cache.write_text(json.dumps(payload))
    monkeypatch.setattr(sw, "DEFAULT_CACHE_PATH", cache)
    monkeypatch.setattr(shopee, "_load_cookies", lambda: "")

    body = client.get("/api/health").get_json()
    assert body["cookie_status"] == "stale"


def test_health_reports_missing_when_no_cache(client, monkeypatch, tmp_path):
    monkeypatch.setattr(sw, "DEFAULT_CACHE_PATH", tmp_path / "absent.json")
    monkeypatch.setattr(shopee, "_load_cookies", lambda: "")
    body = client.get("/api/health").get_json()
    assert body["cookie_status"] == "missing"
    assert body["has_spc_cds"] is False


def test_refresh_cookies_endpoint_success(client, monkeypatch):
    def fake_refresh(**kw):
        assert kw.get("force_refresh") is True
        return {
            "has_spc_cds": True,
            "has_spc_ec": True,
            "cookies": [{"name": "SPC_CDS", "value": "x"}],
            "persisted": True,
        }

    monkeypatch.setattr(sw, "refresh_shopee_cookies", fake_refresh)
    r = client.post("/api/refresh-cookies", json={})
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert body["cookie_count"] == 1
    assert body["has_spc_cds"] is True


def test_refresh_cookies_endpoint_reports_missing_tokens(client, monkeypatch):
    monkeypatch.setattr(
        sw,
        "refresh_shopee_cookies",
        lambda **kw: {
            "has_spc_cds": False,
            "has_spc_ec": False,
            "cookies": [],
            "persisted": False,
        },
    )
    r = client.post("/api/refresh-cookies", json={})
    assert r.status_code == 200
    assert r.get_json()["ok"] is False


def test_refresh_cookies_endpoint_runtime_error(client, monkeypatch):
    def boom(**kw):
        raise RuntimeError("playwright is not installed")

    monkeypatch.setattr(sw, "refresh_shopee_cookies", boom)
    r = client.post("/api/refresh-cookies", json={})
    assert r.status_code == 502
    assert r.get_json()["ok"] is False


def test_refresh_cookies_endpoint_busy(client, monkeypatch):
    monkeypatch.setattr(
        sw,
        "refresh_shopee_cookies",
        lambda **kw: {
            "busy": True,
            "has_spc_cds": False,
            "has_spc_ec": False,
            "cookies": [],
            "persisted": False,
        },
    )
    r = client.post("/api/refresh-cookies", json={})
    assert r.status_code == 409
    assert r.get_json()["ok"] is False


def test_reset_profile_endpoint(client, monkeypatch):
    import shopee_browser

    monkeypatch.setattr(
        shopee_browser,
        "reset_profile",
        lambda: {
            "ok": True,
            "browser_closed": False,
            "profile_deleted": True,
            "message": "Profil browser di-reset.",
        },
    )
    r = client.post("/api/reset-profile")
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True


def test_monitor_endpoint(client, monkeypatch):
    """GET /api/monitor returns the monitor status + hot items."""
    import shopee_monitor

    fake = SimpleNamespace(
        status=lambda: {
            "enabled": True,
            "interval": 15.0,
            "fast_interval": 3.0,
            "max_price": 10000.0,
            "hot_count": 1,
        },
        hot_items=lambda: [
            {
                "itemid": 1,
                "shopid": 2,
                "name": "Murah",
                "price": 5000.0,
                "image": "img1",
                "url": "https://shopee.co.id/product/2/1",
                "seen_at": "2026-08-13T00:00:00+00:00",
            }
        ],
    )
    monkeypatch.setattr(shopee_monitor, "get_monitor", lambda: fake)
    r = client.get("/api/monitor")
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert body["enabled"] is True
    assert body["interval"] == 15.0
    assert body["fast_interval"] == 3.0
    assert body["max_price"] == 10000.0
    assert len(body["hot_items"]) == 1
    assert body["hot_items"][0]["itemid"] == 1
    assert body["hot_items"][0]["url"] == "https://shopee.co.id/product/2/1"


def test_monitor_endpoint_disabled(client, monkeypatch):
    """Monitor disabled -> enabled False and hot_items empty; the current
    settings (not None) are still reported so the UI can render the toggles."""
    import shopee_monitor

    monkeypatch.setattr(shopee_monitor, "get_monitor", lambda: None)
    r = client.get("/api/monitor")
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert body["enabled"] is False
    assert body["hot_items"] == []
    assert body["interval"] == shopee_monitor.INTERVAL
    assert body["fast_interval"] == shopee_monitor.FAST_INTERVAL
    assert body["max_price"] == shopee_monitor.MAX_PRICE


def test_monitor_endpoint_reports_auto_checkout(client, monkeypatch):
    """GET /api/monitor includes the auto_checkout flag in both the running
    and disabled response shapes."""
    import shopee_monitor
    from types import SimpleNamespace

    fake = SimpleNamespace(
        status=lambda: {
            "enabled": True,
            "interval": 15.0,
            "fast_interval": 3.0,
            "max_price": 10000.0,
            "hot_count": 0,
        },
        hot_items=lambda: [],
    )
    monkeypatch.setattr(shopee_monitor, "get_monitor", lambda: fake)
    monkeypatch.setattr(appmod, "_auto_checkout_enabled", lambda: True)
    body = client.get("/api/monitor").get_json()
    assert body["auto_checkout"] is True

    monkeypatch.setattr(shopee_monitor, "get_monitor", lambda: None)
    monkeypatch.setattr(appmod, "_auto_checkout_enabled", lambda: False)
    body = client.get("/api/monitor").get_json()
    assert body["enabled"] is False
    assert body["auto_checkout"] is False


def test_monitor_settings_endpoint_valid(client, monkeypatch):
    """POST /api/monitor/settings with a full body applies the settings,
    starts the monitor on enable / stops it on disable, and returns the
    applied state. The monitor lifecycle helpers are stubbed so no real
    browser thread starts."""
    import shopee_monitor
    import shopee_checkout

    lifecycle = []
    monkeypatch.setattr(
        shopee_monitor, "start_monitor",
        lambda: lifecycle.append("start") or None,
    )
    monkeypatch.setattr(
        shopee_monitor, "stop_monitor",
        lambda: lifecycle.append("stop") or None,
    )

    r = client.post(
        "/api/monitor/settings",
        json={
            "enabled": True,
            "interval": 10,
            "fast_interval": 5,
            "max_price": 5000,
            "auto_checkout": True,
        },
    )
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert body["settings"]["enabled"] is True
    assert body["settings"]["interval"] == 10.0
    assert body["settings"]["fast_interval"] == 5.0
    assert body["settings"]["max_price"] == 5000.0
    assert body["auto_checkout"] is True
    assert lifecycle == ["start"]
    # Runtime state really changed behind the response.
    assert shopee_monitor.settings()["interval"] == 10.0
    assert shopee_monitor.settings()["fast_interval"] == 5.0
    assert shopee_checkout.auto_enabled() is True

    # Partial body: disabling stops the monitor and leaves other fields.
    r = client.post("/api/monitor/settings", json={"enabled": False})
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert body["settings"]["enabled"] is False
    assert body["settings"]["interval"] == 10.0  # untouched
    assert body["settings"]["fast_interval"] == 5.0  # untouched
    assert body["auto_checkout"] is True  # untouched
    assert lifecycle == ["start", "stop"]


def test_monitor_settings_endpoint_invalid(client, monkeypatch):
    """Out-of-range or wrong-typed values -> 400 with an Indonesian message,
    and nothing is applied."""
    import shopee_monitor

    monkeypatch.setattr(shopee_monitor, "start_monitor", lambda: None)
    monkeypatch.setattr(shopee_monitor, "stop_monitor", lambda: None)

    r = client.post("/api/monitor/settings", json={"interval": 1})
    assert r.status_code == 400
    body = r.get_json()
    assert body["ok"] is False
    assert "interval" in body["message"]

    for bad in (
        {"interval": 3601},
        {"interval": "10"},
        {"fast_interval": 1},
        {"fast_interval": 31},
        {"fast_interval": "3"},
        {"max_price": 0},
        {"max_price": 100_000_001},
        {"max_price": "5000"},
        {"enabled": "ya"},
        {"auto_checkout": 1},
    ):
        r = client.post("/api/monitor/settings", json=bad)
        assert r.status_code == 400, f"expected 400 for {bad}"
        assert r.get_json()["ok"] is False

    # Nothing was applied by the rejected calls.
    s = shopee_monitor.settings()
    assert s["enabled"] == shopee_monitor.ENABLED
    assert s["interval"] == shopee_monitor.INTERVAL
    assert s["fast_interval"] == shopee_monitor.FAST_INTERVAL
    assert s["max_price"] == shopee_monitor.MAX_PRICE


def test_checkout_endpoint(client, monkeypatch):
    """POST /api/checkout looks the item up in the monitor's hot list and
    passes it (with the monitor's max price) to trigger_checkout."""
    import shopee_checkout
    import shopee_monitor

    hot_item = {
        "itemid": 1,
        "shopid": 2,
        "name": "Murah",
        "price": 5000.0,
        "url": "https://shopee.co.id/product/2/1",
    }
    fake_mon = SimpleNamespace(
        status=lambda: {"max_price": 10000.0},
        hot_items=lambda: [hot_item],
    )
    monkeypatch.setattr(shopee_monitor, "get_monitor", lambda: fake_mon)
    calls = []
    monkeypatch.setattr(
        shopee_checkout,
        "trigger_checkout",
        lambda item, max_price: calls.append((item, max_price))
        or {"ok": True, "state": "running", "message": "Checkout dimulai"},
    )

    r = client.post("/api/checkout", json={"itemid": 1, "shopid": 2})
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is True
    assert body["state"] == "running"
    assert len(calls) == 1
    assert calls[0][0]["itemid"] == 1
    assert calls[0][1] == 10000.0  # monitor's max price, not the module default


def test_checkout_endpoint_missing_ids_400(client, monkeypatch):
    """Missing/non-int itemid or shopid -> 400 bad_request."""
    r = client.post("/api/checkout", json={})
    assert r.status_code == 400
    assert r.get_json()["error"] == "bad_request"

    r = client.post("/api/checkout", json={"itemid": "1", "shopid": 2})
    assert r.status_code == 400

    r = client.post("/api/checkout", json={"itemid": 1})
    assert r.status_code == 400


def test_checkout_endpoint_unknown_item(client, monkeypatch):
    """Item not in the hot list -> 200 with ok:false (app error style)."""
    import shopee_checkout
    import shopee_monitor

    fake_mon = SimpleNamespace(
        status=lambda: {"max_price": 10000.0},
        hot_items=lambda: [],
    )
    monkeypatch.setattr(shopee_monitor, "get_monitor", lambda: fake_mon)
    monkeypatch.setattr(shopee_checkout, "trigger_checkout", lambda *a, **k: {})

    r = client.post("/api/checkout", json={"itemid": 99, "shopid": 2})
    assert r.status_code == 200
    body = r.get_json()
    assert body["ok"] is False
    assert "tidak ditemukan" in body["message"]


def test_checkout_status_endpoint(client, monkeypatch):
    """GET /api/checkout/status returns the wrapper's state snapshot."""
    import shopee_checkout

    monkeypatch.setattr(
        shopee_checkout,
        "checkout_status",
        lambda: {
            "state": "waiting_user",
            "item": {"itemid": 1, "shopid": 2},
            "message": "Checkout siap — klik 'Buat Pesanan' di jendela browser untuk menyelesaikan",
            "last_at": "2026-08-15T00:00:00+00:00",
        },
    )
    r = client.get("/api/checkout/status")
    assert r.status_code == 200
    body = r.get_json()
    assert body["state"] == "waiting_user"
    assert body["item"]["itemid"] == 1
    assert "Buat Pesanan" in body["message"]
    assert body["last_at"] is not None
