"""Tests for the Shopee backend client — Shopee HTTP calls are mocked."""

import time

import shopee


def _fake_item(itemid=1, shopid=2, name="Test Item", price=150000000):
    return {
        "item_basic": {
            "itemid": itemid,
            "shopid": shopid,
            "name": name,
            "price": price,
            "image": "abc123",
            "historical_sold": 42,
            "shop_location": "Jakarta",
            "rating_star": 4.8,
        }
    }


def test_search_parses_items(monkeypatch):
    monkeypatch.setattr(
        shopee,
        "_get_json",
        lambda url, *a, **kw: {
            "total_count": 290,
            "items": [_fake_item()],
        },
    )
    result = shopee.search("iphone")
    assert "error" not in result
    assert result["total"] == 290
    items = result["items"]
    assert len(items) == 1
    it = items[0]
    assert it["name"] == "Test Item"
    assert it["price"] == 1500.0  # 150000000 / 100000
    assert it["url"] == "https://shopee.co.id/product/2/1"
    assert it["image_url"] == "https://down-id.img.susercontent.com/file/abc123"
    assert it["sold"] == 42
    assert it["location"] == "Jakarta"
    assert it["rating"] == 4.8


def test_search_blocked(monkeypatch):
    monkeypatch.setattr(
        shopee, "_get_json", lambda url, *a, **kw: {"error": 90309999, "tracking_id": "x"}
    )
    result = shopee.search("x")
    assert result["error"] == "blocked"
    assert "blokir" in result["message"]


def test_search_skips_malformed_items(monkeypatch):
    monkeypatch.setattr(
        shopee,
        "_get_json",
        lambda url, *a, **kw: {
            "items": [
                _fake_item(),
                {"item_basic": {"itemid": "not-int", "shopid": 2, "name": "x", "price": 1}},
                {"item_basic": {"itemid": 3, "shopid": 4, "name": "no price"}},
                "garbage",
            ]
        },
    )
    result = shopee.search("iphone")
    assert len(result["items"]) == 1


def test_search_caches(monkeypatch):
    calls = {"n": 0}

    def fake_get(url, *a, **kw):
        calls["n"] += 1
        return {"items": [_fake_item()]}

    monkeypatch.setattr(shopee, "_get_json", fake_get)
    shopee._cache.clear()
    shopee.search("cached-kw")
    shopee.search("cached-kw")
    assert calls["n"] == 1  # second call served from cache


def test_blocked_result_is_cached_shortly(monkeypatch):
    monkeypatch.setattr(
        shopee, "_get_json", lambda url, *a, **kw: {"error": 90309999}
    )
    shopee._cache.clear()
    r1 = shopee.search("blocked-kw")
    r2 = shopee.search("blocked-kw")
    assert r1["error"] == "blocked" and r2["error"] == "blocked"


def test_pick_session_prefers_current():
    now = time.time()
    sessions = [
        {"promotionid": 1, "start_time": now - 3600, "end_time": now - 1},  # past
        {"promotionid": 2, "start_time": now - 100, "end_time": now + 100},  # current
        {"promotionid": 3, "start_time": now + 3600, "end_time": now + 7200},  # upcoming
    ]
    assert shopee._pick_session(sessions)["promotionid"] == 2


def test_pick_session_falls_back_to_upcoming():
    now = time.time()
    sessions = [
        {"promotionid": 1, "start_time": now - 7200, "end_time": now - 3600},
        {"promotionid": 3, "start_time": now + 3600, "end_time": now + 7200},
    ]
    assert shopee._pick_session(sessions)["promotionid"] == 3


def test_flash_items_parses(monkeypatch):
    def fake_get(url, *a, **kw):
        if "get_all_itemids" in url:
            return {"itemids": [101, 102]}
        return {}

    def fake_post(url, payload, *a, **kw):
        assert payload["promotionid"] == 7
        assert payload["itemids"] == [101, 102]
        return {
            "items": [
                {
                    "itemid": 101,
                    "shopid": 9,
                    "name": "Flash Item",
                    "price": 500000,
                    "price_before_discount": 1000000,
                    "discount": 50,
                    "image": "img1",
                    "historical_sold": 10,
                    "stock": 5,
                    "shop_location": "Bandung",
                    "rating_star": 4.5,
                }
            ]
        }

    monkeypatch.setattr(shopee, "_get_json", fake_get)
    monkeypatch.setattr(shopee, "_post_json", fake_post)
    items = shopee._flash_items(7)
    assert len(items) == 1
    it = items[0]
    assert it["price"] == 5.0
    assert it["original_price"] == 10.0
    assert it["discount"] == 50
    assert it["url"] == "https://shopee.co.id/product/9/101"


def test_flash_items_returns_empty_on_block(monkeypatch):
    monkeypatch.setattr(
        shopee, "_get_json", lambda url, *a, **kw: {"error": 903921}
    )
    assert shopee._flash_items(7) == []


def test_flash_sale_flow(monkeypatch):
    now = time.time()

    def fake_get(url, *a, **kw):
        if "get_all_sessions" in url:
            return {
                "sessions": [
                    {"promotionid": 2, "start_time": now - 100, "end_time": now + 100},
                ]
            }
        if "get_all_itemids" in url:
            return {"itemids": [101, 102, 103]}
        return {}

    def fake_post(url, payload, *a, **kw):
        return {
            "items": [
                {
                    "itemid": 101,
                    "shopid": 9,
                    "name": "Flash Item",
                    "price": 500000,
                    "price_before_discount": 1000000,
                    "discount": 50,
                    "image": "img1",
                },
                {
                    "itemid": 102,
                    "shopid": 9,
                    "name": "Cheapest",
                    "price": 100000,
                    "price_before_discount": 200000,
                    "discount": 50,
                    "image": "img2",
                },
                {
                    "itemid": 103,
                    "shopid": 9,
                    "name": "Priciest",
                    "price": 900000,
                    "price_before_discount": 1800000,
                    "discount": 50,
                    "image": "img3",
                },
            ]
        }

    monkeypatch.setattr(shopee, "_get_json", fake_get)
    monkeypatch.setattr(shopee, "_post_json", fake_post)
    shopee._cache.clear()
    result = shopee.flash_sale()
    assert result["current"]["promotionid"] == 2
    assert len(result["items"]) == 3
    assert result["items"][0]["name"] == "Flash Item"
    # `cheapest` is the same normalized items, sorted by price ascending.
    assert [i["name"] for i in result["cheapest"]] == [
        "Cheapest", "Flash Item", "Priciest",
    ]
    assert [i["price"] for i in result["cheapest"]] == [1.0, 5.0, 9.0]


def test_flash_sale_cheapest_capped_at_20(monkeypatch):
    """`cheapest` never exceeds 20 items even when the session has more."""
    now = time.time()

    def fake_get(url, *a, **kw):
        if "get_all_sessions" in url:
            return {
                "sessions": [
                    {"promotionid": 2, "start_time": now - 100, "end_time": now + 100},
                ]
            }
        if "get_all_itemids" in url:
            return {"itemids": list(range(1, 26))}
        return {}

    def fake_post(url, payload, *a, **kw):
        return {
            "items": [
                {
                    "itemid": i,
                    "shopid": 9,
                    "name": f"Item {i}",
                    "price": (26 - i) * 100000,  # item 1 is the priciest
                    "price_before_discount": 2000000,
                    "discount": 50,
                    "image": f"img{i}",
                }
                for i in range(1, 26)
            ]
        }

    monkeypatch.setattr(shopee, "_get_json", fake_get)
    monkeypatch.setattr(shopee, "_post_json", fake_post)
    shopee._cache.clear()
    result = shopee.flash_sale()
    assert len(result["items"]) == 25
    assert len(result["cheapest"]) == 20
    # The 20 cheapest, ascending: item 25 (price 1.0) ... item 6 (price 20.0).
    assert result["cheapest"][0]["name"] == "Item 25"
    assert result["cheapest"][-1]["name"] == "Item 6"
    prices = [i["price"] for i in result["cheapest"]]
    assert prices == sorted(prices)


# ---------------------------------------------------------------------------
# Request layer: TLS impersonation, x-request-id, jitter, circuit breaker
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, status_code, payload=None):
        self.status_code = status_code
        self._payload = payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise shopee.ClientError(f"HTTP {self.status_code}")

    def json(self):
        return self._payload


class _FakeSession:
    def __init__(self):
        self.last_headers = None
        self.response = _FakeResponse(200, {"ok": True})
        self.cookies = type("Jar", (), {"clear": lambda self: None})()

    def request(self, method, url, headers=None, json=None, timeout=None):
        self.last_headers = headers or {}
        return self.response


def _disable_jitter(monkeypatch):
    monkeypatch.setattr(shopee, "JITTER_MIN", 0.0)
    monkeypatch.setattr(shopee, "JITTER_MAX", 0.0)


def test_headers_include_fresh_x_request_id(monkeypatch):
    _disable_jitter(monkeypatch)
    h1 = shopee._headers()
    h2 = shopee._headers()
    assert h1["x-request-id"]
    assert h1["x-request-id"] != h2["x-request-id"]  # fresh UUID per request
    assert h1["x-shopee-language"] == "id"
    assert h1["Accept"] == "application/json, text/plain, */*"


def test_request_uses_impersonated_session(monkeypatch):
    _disable_jitter(monkeypatch)
    fake = _FakeSession()
    monkeypatch.setattr(shopee, "_get_session", lambda: fake)
    body = shopee._get_json("https://shopee.co.id/api/v4/x", "https://shopee.co.id/")
    assert body == {"ok": True}
    assert fake.last_headers["x-request-id"]


def test_http_429_trips_breaker(monkeypatch):
    _disable_jitter(monkeypatch)
    fake = _FakeSession()
    fake.response = _FakeResponse(429, None)
    monkeypatch.setattr(shopee, "_get_session", lambda: fake)
    monkeypatch.setattr(shopee, "_breaker_open_until", 0.0)
    try:
        shopee._get_json("https://shopee.co.id/api/v4/x", "https://shopee.co.id/")
        raise AssertionError("expected ShopeeRateLimited")
    except shopee.ShopeeRateLimited:
        pass
    assert shopee._breaker_seconds_left() > 0  # circuit is open
    shopee._breaker_open_until = 0.0


def test_open_breaker_blocks_without_network(monkeypatch):
    _disable_jitter(monkeypatch)
    called = {"n": 0}

    def fake_session():
        called["n"] += 1
        raise AssertionError("must not hit the network while the breaker is open")

    monkeypatch.setattr(shopee, "_get_session", fake_session)
    monkeypatch.setattr(shopee, "_breaker_open_until", time.time() + 60)
    try:
        shopee._get_json("https://shopee.co.id/api/v4/x", "https://shopee.co.id/")
        raise AssertionError("expected ShopeeRateLimited")
    except shopee.ShopeeRateLimited:
        pass
    finally:
        shopee._breaker_open_until = 0.0
    assert called["n"] == 0


def test_search_maps_rate_limit_to_blocked(monkeypatch):
    def fake_get(url, *a, **kw):
        raise shopee.ShopeeRateLimited("HTTP 429")

    monkeypatch.setattr(shopee, "_get_json", fake_get)
    shopee._cache.clear()
    result = shopee.search("x")
    assert result["error"] == "blocked"
    assert "blokir" in result["message"]


def test_search_autoretry_on_block(monkeypatch):
    """A blocked response triggers one cookie refresh + one retry."""
    calls = {"n": 0}

    def fake_get(url, *a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"error": 90309999}
        return {"items": [_fake_item()]}

    monkeypatch.setattr(shopee, "_get_json", fake_get)
    monkeypatch.setattr(shopee, "_try_refresh", lambda: True)
    shopee._cache.clear()
    result = shopee.search("auto-retry")
    assert "error" not in result
    assert calls["n"] == 2  # blocked attempt + retried attempt


def test_search_no_retry_when_refresh_unavailable(monkeypatch):
    """Without a working refresher (fixture stubs _playwright_available ->
    False) a blocked response is returned as-is, exactly like before the
    feature."""
    monkeypatch.setattr(
        shopee, "_get_json", lambda url, *a, **kw: {"error": 90309999}
    )
    shopee._cache.clear()
    result = shopee.search("no-retry")
    assert result["error"] == "blocked"


# ---------------------------------------------------------------------------
# Auto-refresh: env switch, wiring, failure budget, concurrency
# ---------------------------------------------------------------------------

def _enable_refresher(monkeypatch):
    monkeypatch.setattr(shopee, "AUTO_REFRESH_ON_BLOCK", True)
    monkeypatch.setattr(shopee, "_playwright_available", lambda: True)
    monkeypatch.setattr(shopee, "_auto_refresh_disabled", False)
    monkeypatch.setattr(shopee, "_refresh_failures", 0)
    import shopee_playwright
    return shopee_playwright


def test_auto_refresh_off_via_env(monkeypatch):
    """SHOPEE_AUTO_REFRESH=0 must fully disable the feature, even when the
    refresher is available."""
    import shopee_playwright
    calls = {"n": 0}

    def spy(**kw):
        calls["n"] += 1

    monkeypatch.setattr(shopee, "AUTO_REFRESH_ON_BLOCK", False)
    monkeypatch.setattr(shopee, "_playwright_available", lambda: True)
    monkeypatch.setattr(shopee_playwright, "refresh_shopee_cookies", spy)
    monkeypatch.setattr(shopee_playwright, "refresh_if_needed", spy)
    monkeypatch.setattr(shopee, "_auto_refresh_disabled", False)
    monkeypatch.setattr(shopee, "_refresh_failures", 0)

    assert shopee._try_refresh() is False
    shopee._ensure_fresh_cookies()
    assert calls["n"] == 0  # neither path ever touched the refresher


def test_search_wired_through_real_refresh_flow(monkeypatch):
    """End-to-end: a 90309999 response goes through the REAL _try_refresh
    (lock, failure counters, breaker reset) with a stubbed browser, then the
    request retries once."""
    sp = _enable_refresher(monkeypatch)
    calls = {"n": 0}

    def fake_get(url, *a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"error": 90309999}
        return {"items": [_fake_item()]}

    monkeypatch.setattr(shopee, "_get_json", fake_get)
    monkeypatch.setattr(
        sp, "refresh_shopee_cookies",
        lambda **kw: {"has_spc_cds": True, "has_spc_ec": True, "cookies": []},
    )
    shopee._cache.clear()
    result = shopee.search("wired")
    assert "error" not in result
    assert calls["n"] == 2
    assert shopee._refresh_failures == 0  # success resets the budget
    assert shopee._auto_refresh_disabled is False


def test_refresh_failures_disable_autorefresh(monkeypatch):
    """Three consecutive refresh failures disable auto-refresh for the rest
    of the process; afterwards the refresher is never called again."""
    sp = _enable_refresher(monkeypatch)

    def boom(**kw):
        raise RuntimeError("could not launch Chromium — install it")

    monkeypatch.setattr(sp, "refresh_shopee_cookies", boom)
    assert shopee._try_refresh() is False
    assert shopee._try_refresh() is False
    assert shopee._refresh_failures == 2
    assert shopee._auto_refresh_disabled is False
    assert shopee._try_refresh() is False  # third failure trips the disable
    assert shopee._auto_refresh_disabled is True

    seen = {"n": 0}

    def spy(**kw):
        seen["n"] += 1
        return {"has_spc_cds": True, "has_spc_ec": True}

    monkeypatch.setattr(sp, "refresh_shopee_cookies", spy)
    assert shopee._try_refresh() is False  # disabled: refuses without calling
    assert seen["n"] == 0


def test_missing_tokens_count_as_failure(monkeypatch):
    sp = _enable_refresher(monkeypatch)
    monkeypatch.setattr(
        sp, "refresh_shopee_cookies",
        lambda **kw: {"has_spc_cds": False, "has_spc_ec": True, "cookies": []},
    )
    assert shopee._try_refresh() is False
    assert shopee._refresh_failures == 1  # counted, but breaker still open


def test_concurrent_refresh_runs_browser_once(monkeypatch):
    """Thread-safe: N simultaneous blocked requests must result in exactly
    one refresh call; the losers return False without touching the browser."""
    import threading
    import time

    sp = _enable_refresher(monkeypatch)
    calls = {"n": 0}

    def fake_refresh(**kw):
        calls["n"] += 1
        time.sleep(0.1)  # hold the lock long enough for the race
        return {"has_spc_cds": True, "has_spc_ec": True, "cookies": []}

    monkeypatch.setattr(sp, "refresh_shopee_cookies", fake_refresh)
    # The lock is shared with shopee_playwright; give the test a private one
    # so it never contends with other tests running in the same process.
    monkeypatch.setattr(sp, "_REFRESH_LOCK", threading.Lock())

    barrier = threading.Barrier(8)
    results = []

    def worker():
        barrier.wait()
        results.append(shopee._try_refresh())

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert calls["n"] == 1  # one browser launch, not eight
    assert sum(results) == 1  # exactly one caller got the go-ahead