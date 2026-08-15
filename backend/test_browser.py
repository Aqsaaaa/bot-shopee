"""Hermetic tests for the browser-interception client (shopee_browser.py)
and the browser-first routing in shopee.py.

No real browser is ever launched: playwright is faked at the
sync_playwright boundary, and the routing tests stub the client module.
"""

import os
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

import pytest

import shopee
import shopee_browser

# conftest's autouse fixture stubs shopee._browser_mode_active -> False for
# every test; capture the real function at import time for the routing tests
# that need to exercise it.
_REAL_BROWSER_MODE_ACTIVE = shopee._browser_mode_active

SEARCH_URL = "https://shopee.co.id/api/v4/search/search_items?keyword=x"
SESSIONS_URL = "https://shopee.co.id/api/v4/flash_sale/get_all_sessions"
ITEMIDS_URL = "https://shopee.co.id/api/v4/flash_sale/get_all_itemids?promotionid=1"
ITEMS_URL = "https://shopee.co.id/api/v4/flash_sale/flash_sale_batch_get_items"


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, url, body):
        self.url = url
        self._body = body

    def json(self):
        return self._body


class FailingJsonResponse(FakeResponse):
    """A response whose body can't be read (consumed/redirect) — the handler
    must not crash and must not store anything."""

    def json(self):
        raise ValueError("body already consumed")


class FakeLocator:
    """A fake Playwright locator for get_by_text(): visible when the text is
    in the page's buttons list; click() records the click and (for "Beli
    Sekarang") lands on the checkout page."""

    def __init__(self, page, text):
        self._page = page
        self._text = text

    def is_visible(self):
        return self._text in self._page.buttons

    def click(self):
        if self._page.click_error is not None:
            raise self._page.click_error
        self._page.clicked.append(self._text)
        if self._text == "Beli Sekarang":
            self._page.url = "https://shopee.co.id/checkout"


class FakePage:
    def __init__(self, context):
        self.context = context
        self.handlers = {}
        self.goto_calls = []
        self.responses = []  # fired synchronously during goto
        self.late_responses = []  # (delay_seconds, response) fired async
        self.url = ""  # set by goto; tests may pre-set a wall URL
        self.buttons = []  # texts that get_by_text(...).is_visible() matches
        self.clicked = []  # texts clicked via get_by_text(...).click()
        self.click_error = None  # when set, click() raises it

    def on(self, event, handler):
        self.handlers[event] = handler

    def get_by_text(self, text):
        return FakeLocator(self, text)

    def goto(self, url, **kwargs):
        self.goto_calls.append(url)
        if not self.url:
            self.url = url
        for resp in self.responses:
            self.context.handlers["response"](resp)
        for delay, resp in self.late_responses:
            threading.Timer(delay, lambda r=resp: self.context.handlers["response"](r)).start()

    def wait_for_timeout(self, ms):
        time.sleep(ms / 1000)


class FakeContext:
    def __init__(self):
        self.pages = []
        self.cookies_added = []
        self.init_scripts = []
        self.closed = False
        self.handlers = {}

    def new_page(self):
        page = FakePage(self)
        self.pages.append(page)
        return page

    def on(self, event, handler):
        self.handlers[event] = handler

    def add_init_script(self, script):
        self.init_scripts.append(script)

    def add_cookies(self, cookies):
        self.cookies_added.extend(cookies)

    def close(self):
        self.closed = True


class FakeChromium:
    def __init__(self, context):
        self._context = context

    def launch_persistent_context(self, *args, **kwargs):
        return self._context


class FakePlaywright:
    def __init__(self, context):
        self.chromium = FakeChromium(context)
        self.stopped = False

    def start(self):
        return self

    def stop(self):
        self.stopped = True


class FlakyChromium:
    """Fails the first launch, succeeds afterwards (crash-recovery test)."""

    def __init__(self, context, factory):
        self._context = context
        self._factory = factory

    def launch_persistent_context(self, *args, **kwargs):
        self._factory.launches += 1
        if self._factory.launches == 1:
            raise RuntimeError("browser crashed")
        return self._context


class FlakyFactory:
    def __init__(self, context):
        self._context = context
        self.launches = 0

    def __call__(self):
        pw = SimpleNamespace(chromium=FlakyChromium(self._context, self))
        pw.start = lambda: pw
        return pw


@pytest.fixture(autouse=True)
def _clear_cache():
    """shopee._cache is module-global — never let one test's cached result
    leak into the next."""
    shopee._cache.clear()
    yield
    shopee._cache.clear()


@pytest.fixture(autouse=True)
def _no_client_leak():
    """The module-level _client singleton must never leak across tests:
    close and drop whatever a test left behind (reset tests, get_client)."""
    yield
    shopee_browser.close_client()


@pytest.fixture
def fake_env(monkeypatch, tmp_path):
    """A ready-to-use fake browser environment: existing profile dir that was
    seeded in the past (marker present, cookies.txt older than the marker —
    so no re-seed), a page wired to the response handler, and no cookies."""
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / shopee_browser.SEED_MARKER).write_text(str(time.time()))
    context = FakeContext()
    page = context.new_page()
    monkeypatch.setattr(shopee, "_load_cookies", lambda: "")
    monkeypatch.setattr(
        shopee_browser.BrowserClient, "_cookies_file_mtime",
        lambda self: time.time() - 1000,  # cookies.txt older than the marker
    )
    return SimpleNamespace(profile=profile, context=context, page=page)


def make_client(fake_env, monkeypatch, timeout=5.0, playwright=None):
    """Monkeypatch _get_sync_playwright to return a callable that yields the
    fake playwright (the real sync_playwright is a function, not an
    instance)."""
    factory = playwright or (lambda: FakePlaywright(fake_env.context))
    monkeypatch.setattr(shopee_browser, "_get_sync_playwright", lambda: factory)
    return shopee_browser.BrowserClient(profile_dir=fake_env.profile, timeout=timeout)


# ---------------------------------------------------------------------------
# BrowserClient: search
# ---------------------------------------------------------------------------

def test_search_captures_and_returns_raw_body(fake_env, monkeypatch):
    body = {"items": [], "total_count": 0}
    fake_env.page.responses = [FakeResponse(SEARCH_URL, body)]
    client = make_client(fake_env, monkeypatch)
    result = client.search("iphone")
    assert result == {"ok": True, "body": body}
    # SPA URL carries keyword + default sort params
    assert "keyword=iphone" in fake_env.page.goto_calls[0]
    assert "by=price&order=asc" in fake_env.page.goto_calls[0]
    client.close()


def test_search_passes_sort_and_limit_through_url(fake_env, monkeypatch):
    fake_env.page.responses = [FakeResponse(SEARCH_URL, {"items": []})]
    client = make_client(fake_env, monkeypatch)
    client.search("laptop", sort="sales", limit=10)
    assert "by=sales&order=desc" in fake_env.page.goto_calls[0]
    assert "limit=10" in fake_env.page.goto_calls[0]
    client.close()


def test_search_timeout_returns_blocked(fake_env, monkeypatch):
    client = make_client(fake_env, monkeypatch, timeout=0.1)
    result = client.search("iphone")
    assert result["ok"] is False
    assert result["error"] == "blocked"
    assert "rate-limit" in result["message"]
    client.close()


def test_wall_detected_gives_captcha_message(fake_env, monkeypatch):
    """Landing on the traffic-verification wall must extend the wait (giving
    the user time to solve the captcha in the window) and surface a
    captcha-specific message instead of a generic rate-limit one."""
    fake_env.page.url = "https://shopee.co.id/verify/traffic/error?type=4"
    monkeypatch.setattr(shopee_browser, "WALL_WAIT_SECONDS", 0.2)
    client = make_client(fake_env, monkeypatch, timeout=0.1)
    result = client.search("iphone")
    assert result["ok"] is False
    assert "captcha" in result["message"]
    client.close()


def test_search_blocked_body_returns_blocked(fake_env, monkeypatch):
    fake_env.page.responses = [FakeResponse(SEARCH_URL, {"error": 90309999})]
    client = make_client(fake_env, monkeypatch)
    result = client.search("iphone")
    assert result["ok"] is False and result["error"] == "blocked"
    client.close()


def test_search_error_body_returns_blocked(fake_env, monkeypatch):
    """The WAF serves error bodies wrapped in HTTP 200 — a captured body with
    a truthy `error` must surface as an honest blocked result carrying the
    actual error code, not an empty 200."""
    fake_env.page.responses = [
        FakeResponse(SEARCH_URL, {"error": 90309999, "message": "..."})]
    client = make_client(fake_env, monkeypatch)
    result = client.search("iphone")
    assert result["ok"] is False
    assert result["error"] == "blocked"
    assert "90309999" in result["message"]
    client.close()


def test_search_unreadable_body_times_out(fake_env, monkeypatch):
    """A matching response whose JSON can't be read must not crash the
    handler and must not be stored (-> timeout -> blocked)."""
    fake_env.page.responses = [FailingJsonResponse(SEARCH_URL, None)]
    client = make_client(fake_env, monkeypatch, timeout=0.1)
    result = client.search("iphone")
    assert result["ok"] is False and result["error"] == "blocked"
    client.close()


def test_search_crash_relaunches_once(fake_env, monkeypatch):
    factory = FlakyFactory(fake_env.context)
    fake_env.page.responses = [FakeResponse(SEARCH_URL, {"items": []})]
    client = make_client(fake_env, monkeypatch, playwright=factory)
    result = client.search("iphone")
    assert result["ok"] is True
    assert factory.launches == 2  # crashed once, relaunched once
    client.close()


# ---------------------------------------------------------------------------
# BrowserClient: flash sale
# ---------------------------------------------------------------------------

def test_flash_sale_captures_all_three(fake_env, monkeypatch):
    sessions, itemids, items = {"sessions": []}, {"itemids": []}, {"items": []}
    fake_env.page.responses = [
        FakeResponse(SESSIONS_URL, sessions),
        FakeResponse(ITEMIDS_URL, itemids),
        FakeResponse(ITEMS_URL, items),
    ]
    client = make_client(fake_env, monkeypatch)
    result = client.flash_sale()
    assert result["ok"] is True
    assert result["captured"]["api/v4/flash_sale/get_all_sessions"] is sessions
    assert result["captured"]["api/v4/flash_sale/get_all_itemids"] is itemids
    assert result["captured"]["api/v4/flash_sale/flash_sale_batch_get_items"] is items
    assert fake_env.page.goto_calls[0].endswith("/flash_sale")
    client.close()


def test_flash_sale_timeout_returns_blocked(fake_env, monkeypatch):
    client = make_client(fake_env, monkeypatch, timeout=0.1)
    result = client.flash_sale()
    assert result["ok"] is False and result["error"] == "blocked"
    client.close()


def test_flash_sale_sessions_only_returns_partial(fake_env, monkeypatch):
    """No flash-sale session exists -> the SPA fires only get_all_sessions;
    that is a success, not a block."""
    fake_env.page.responses = [FakeResponse(SESSIONS_URL, {"sessions": []})]
    client = make_client(fake_env, monkeypatch, timeout=0.5)
    result = client.flash_sale()
    assert result["ok"] is True
    assert set(result["captured"]) == {"api/v4/flash_sale/get_all_sessions"}
    client.close()


def test_flash_sale_two_phase_capture(fake_env, monkeypatch):
    """Sessions arrive during navigation; itemids/items arrive a moment
    later (SPA behavior) — the short second window must catch them."""
    sessions, itemids, items = {"sessions": []}, {"itemids": []}, {"items": []}
    fake_env.page.responses = [FakeResponse(SESSIONS_URL, sessions)]
    fake_env.page.late_responses = [
        (0.3, FakeResponse(ITEMIDS_URL, itemids)),
        (0.3, FakeResponse(ITEMS_URL, items)),
    ]
    client = make_client(fake_env, monkeypatch, timeout=5)
    result = client.flash_sale()
    assert result["ok"] is True
    assert set(result["captured"]) == {
        "api/v4/flash_sale/get_all_sessions",
        "api/v4/flash_sale/get_all_itemids",
        "api/v4/flash_sale/flash_sale_batch_get_items",
    }
    client.close()


def test_flash_sale_blocked_body_returns_blocked(fake_env, monkeypatch):
    fake_env.page.responses = [FakeResponse(SESSIONS_URL, {"error": 90309999})]
    client = make_client(fake_env, monkeypatch)
    result = client.flash_sale()
    assert result["ok"] is False and result["error"] == "blocked"
    client.close()


def test_flash_sale_error_body_returns_blocked(fake_env, monkeypatch):
    """Sessions endpoint answering an error body (WAF 90309999-in-200) must
    surface as blocked — the sessions call gates the whole flash-sale flow."""
    fake_env.page.responses = [FakeResponse(SESSIONS_URL, {"error": 90309999})]
    client = make_client(fake_env, monkeypatch)
    result = client.flash_sale()
    assert result["ok"] is False
    assert result["error"] == "blocked"
    client.close()


# ---------------------------------------------------------------------------
# BrowserClient: checkout (stops before the final "Buat Pesanan" click)
# ---------------------------------------------------------------------------

def test_checkout_reaches_checkout_page(fake_env, monkeypatch):
    """Beli Sekarang visible -> click it -> the checkout page is reached and
    the method returns waiting_user (the user finishes the order)."""
    fake_env.page.buttons = ["Beli Sekarang"]
    client = make_client(fake_env, monkeypatch)
    result = client.checkout(itemid=123, shopid=456, max_price=10000.0)
    assert result["ok"] is True
    assert result["state"] == "waiting_user"
    assert result["itemid"] == 123
    assert result["shopid"] == 456
    assert "Buat Pesanan" in result["message"]
    assert fake_env.page.clicked == ["Beli Sekarang"]
    assert "checkout" in fake_env.page.url
    # navigated to the product page first
    assert fake_env.page.goto_calls[0] == "https://shopee.co.id/product/456/123"
    client.close()


def test_checkout_missing_button_fails(fake_env, monkeypatch):
    """Product page never renders the buy button -> honest failed result."""
    fake_env.page.buttons = []
    client = make_client(fake_env, monkeypatch, timeout=0.1)
    result = client.checkout(itemid=123, shopid=456, max_price=10000.0)
    assert result["ok"] is False
    assert result["state"] == "failed"
    assert "Beli Sekarang" in result["message"]
    assert fake_env.page.clicked == []
    client.close()


def test_checkout_click_failure_fails(fake_env, monkeypatch):
    """The button is visible but the click raises -> failed, no checkout."""
    fake_env.page.buttons = ["Beli Sekarang"]
    fake_env.page.click_error = RuntimeError("element detached")
    client = make_client(fake_env, monkeypatch)
    result = client.checkout(itemid=123, shopid=456, max_price=10000.0)
    assert result["ok"] is False
    assert result["state"] == "failed"
    assert "Beli Sekarang" in result["message"]
    assert "checkout" not in fake_env.page.url
    client.close()


# ---------------------------------------------------------------------------
# BrowserClient: lifecycle
# ---------------------------------------------------------------------------

def test_first_run_seeds_cookies_from_cookies_txt(monkeypatch, tmp_path):
    profile = tmp_path / "fresh"  # does not exist -> first run
    context = FakeContext()
    context.new_page()
    monkeypatch.setattr(shopee, "_load_cookies", lambda: "SPC_F=abc; csrftoken=xyz")
    monkeypatch.setattr(shopee_browser, "_get_sync_playwright",
                        lambda: (lambda: FakePlaywright(context)))
    client = shopee_browser.BrowserClient(profile_dir=profile, timeout=5)
    client.start()
    names = {c["name"] for c in context.cookies_added}
    assert names == {"SPC_F", "csrftoken"}
    assert all(c["domain"] == ".shopee.co.id" for c in context.cookies_added)
    client.close()


def test_existing_profile_is_not_reseeded(fake_env, monkeypatch):
    monkeypatch.setattr(shopee, "_load_cookies", lambda: "SPC_F=abc")
    client = make_client(fake_env, monkeypatch)
    client.start()
    assert fake_env.context.cookies_added == []  # cookies.txt older than marker
    client.close()


def test_reseeds_when_cookies_txt_newer_than_marker(fake_env, monkeypatch):
    """User inserted a new session via the app -> cookies.txt is newer than
    the last seed -> the profile must pick up the new cookies."""
    monkeypatch.setattr(shopee, "_load_cookies", lambda: "SPC_F=newvalue")
    monkeypatch.setattr(
        shopee_browser.BrowserClient, "_cookies_file_mtime",
        lambda self: time.time(),  # newer than the marker in fake_env
    )
    client = make_client(fake_env, monkeypatch)
    client.start()
    names = {c["name"] for c in fake_env.context.cookies_added}
    assert names == {"SPC_F"}
    assert fake_env.context.cookies_added[0]["value"] == "newvalue"
    client.close()


def test_reseeds_when_marker_missing(fake_env, monkeypatch):
    """A profile created before the marker feature (or with a corrupt marker)
    must re-seed rather than silently keep a possibly-stale session."""
    (fake_env.profile / shopee_browser.SEED_MARKER).unlink()
    monkeypatch.setattr(shopee, "_load_cookies", lambda: "SPC_F=abc")
    client = make_client(fake_env, monkeypatch)
    client.start()
    assert {c["name"] for c in fake_env.context.cookies_added} == {"SPC_F"}
    client.close()


def test_start_raises_clear_error_without_playwright(monkeypatch, tmp_path):
    monkeypatch.setattr(shopee_browser, "_get_sync_playwright", lambda: None)
    client = shopee_browser.BrowserClient(profile_dir=tmp_path / "p", timeout=5)
    with pytest.raises(RuntimeError, match="playwright is not installed"):
        client.start()


def test_is_available_false_without_playwright(monkeypatch):
    monkeypatch.setattr(shopee_browser, "_get_sync_playwright", lambda: None)
    assert shopee_browser.is_available() is False


def test_importing_browser_module_does_not_import_playwright():
    """Importing shopee_browser must not pull playwright into the process —
    the curl-only path (SHOPEE_BROWSER_MODE=curl) stays playwright-free."""
    out = subprocess.run(
        [sys.executable, "-c",
         "import sys; import shopee_browser; print('playwright' in sys.modules)"],
        capture_output=True, text=True,
        cwd=os.path.dirname(os.path.abspath(__file__)),
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "False"


# ---------------------------------------------------------------------------
# reset_profile
# ---------------------------------------------------------------------------

def test_reset_profile_deletes_profile_dir(monkeypatch, tmp_path):
    profile = tmp_path / "profile"
    profile.mkdir()
    (profile / "marker.txt").write_text("x")
    monkeypatch.setattr(shopee_browser, "DEFAULT_PROFILE_DIR", profile)
    result = shopee_browser.reset_profile()
    assert not profile.exists()
    assert shopee_browser._client is None
    assert result["ok"] is True
    assert result["browser_closed"] is False
    assert result["profile_deleted"] is True


def test_reset_profile_closes_running_client(monkeypatch, tmp_path):
    profile = tmp_path / "profile"
    profile.mkdir()
    fake = SimpleNamespace(close_calls=0)
    fake.close = lambda: setattr(fake, "close_calls", fake.close_calls + 1)
    monkeypatch.setattr(shopee_browser, "_client", fake)
    monkeypatch.setattr(shopee_browser, "DEFAULT_PROFILE_DIR", profile)
    result = shopee_browser.reset_profile()
    assert fake.close_calls == 1
    assert shopee_browser._client is None
    assert result["ok"] is True
    assert result["browser_closed"] is True
    assert result["profile_deleted"] is True


def test_reset_profile_no_profile_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(shopee_browser, "DEFAULT_PROFILE_DIR", tmp_path / "absent")
    result = shopee_browser.reset_profile()
    assert result["ok"] is True
    assert result["profile_deleted"] is False


def test_get_client_after_reset_fresh(monkeypatch, tmp_path):
    """After a reset the singleton is gone — the next get_client() builds a
    brand-new BrowserClient (which re-seeds on start)."""
    profile = tmp_path / "profile"
    profile.mkdir()
    monkeypatch.setattr(shopee_browser, "DEFAULT_PROFILE_DIR", profile)
    shopee_browser.reset_profile()
    client = shopee_browser.get_client()
    assert shopee_browser._client is not None
    assert isinstance(client, shopee_browser.BrowserClient)
    shopee_browser.close_client()  # don't leak the singleton/executor


# ---------------------------------------------------------------------------
# shopee.py routing
# ---------------------------------------------------------------------------

def test_browser_mode_curl_disables_browser(monkeypatch):
    monkeypatch.setattr(shopee, "BROWSER_MODE", "curl")
    assert shopee._browser_mode_active() is False


def test_browser_mode_auto_active_when_playwright_available(monkeypatch):
    monkeypatch.setattr(shopee, "BROWSER_MODE", "auto")
    monkeypatch.setattr(shopee, "_browser_mode_active", _REAL_BROWSER_MODE_ACTIVE)
    monkeypatch.setattr(shopee_browser, "_get_sync_playwright", lambda: object)
    assert shopee._browser_mode_active() is True


def test_search_uses_browser_when_active(monkeypatch):
    monkeypatch.setattr(shopee, "_browser_mode_active", lambda: True)
    result = {"items": [{"name": "A", "price": 1.0, "itemid": 1, "shopid": 2}],
              "total": 1}
    monkeypatch.setattr(shopee, "_browser_search", lambda k, s, l: result)

    def boom():
        raise AssertionError("curl path must not run in browser mode")
    monkeypatch.setattr(shopee, "_ensure_fresh_cookies", boom)

    assert shopee.search("iphone") == result
    assert shopee._cache_get("search:iphone:price_asc:30") == result


def test_search_browser_blocked_does_not_fall_back(monkeypatch):
    monkeypatch.setattr(shopee, "_browser_mode_active", lambda: True)
    blocked = {"error": "blocked",
               "message": "Shopee memblokir sementara (rate-limit). Tunggu 5-10 menit lalu coba lagi."}
    monkeypatch.setattr(shopee, "_browser_search", lambda k, s, l: blocked)

    def boom():
        raise AssertionError("curl path must not run when browser is blocked")
    monkeypatch.setattr(shopee, "_fetch_autoretry", boom)

    assert shopee.search("iphone") == blocked


def test_search_browser_failure_falls_back_to_curl(monkeypatch):
    monkeypatch.setattr(shopee, "_browser_mode_active", lambda: True)
    monkeypatch.setattr(shopee, "_browser_search", lambda k, s, l: None)
    body = {"items": [{"item_basic": {"itemid": 1, "shopid": 2,
                                       "name": "A", "price": 100000}}],
            "total_count": 1}
    monkeypatch.setattr(shopee, "_fetch_autoretry", lambda *a, **k: body)
    out = shopee.search("iphone")
    assert out["total"] == 1
    assert out["items"][0]["name"] == "A"


def test_flash_sale_uses_browser_when_active(monkeypatch):
    monkeypatch.setattr(shopee, "_browser_mode_active", lambda: True)
    result = {"sessions": [], "current": None, "items": []}
    monkeypatch.setattr(shopee, "_browser_flash_sale", lambda: result)
    assert shopee.flash_sale() == result


def test_browser_search_blocked_result(monkeypatch):
    fake_client = SimpleNamespace(
        search=lambda k, sort="price_asc", limit=30:
            {"ok": False, "error": "blocked", "message": "x"})
    monkeypatch.setattr(shopee, "_browser_module",
                        lambda: SimpleNamespace(get_client=lambda: fake_client))
    out = shopee._browser_search("iphone", "price_asc", 30)
    assert out["error"] == "blocked"


def test_browser_search_error_body_blocked_result(monkeypatch):
    """A captured error body (WAF 90309999-in-200) must map to an honest
    blocked result carrying the error code — not an empty item list."""
    fake_client = SimpleNamespace(
        search=lambda k, sort="price_asc", limit=30:
            {"ok": True, "body": {"error": 90309999, "message": "..."}})
    monkeypatch.setattr(shopee, "_browser_module",
                        lambda: SimpleNamespace(get_client=lambda: fake_client))
    out = shopee._browser_search("iphone", "price_asc", 30)
    assert out["error"] == "blocked"
    assert "90309999" in out["message"]


def test_browser_search_exception_falls_back(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("chromium missing")
    monkeypatch.setattr(shopee, "_browser_module",
                        lambda: SimpleNamespace(get_client=boom))
    assert shopee._browser_search("iphone", "price_asc", 30) is None


def test_browser_search_sorts_client_side(monkeypatch):
    """The SPA ignores URL sort params (always relevancy) — the requested
    sort is applied client-side so the API contract holds."""
    body = {"items": [
        {"item_basic": {"itemid": 2, "shopid": 1, "name": "B",
                        "price": 200000, "historical_sold": 1}},
        {"item_basic": {"itemid": 1, "shopid": 1, "name": "A",
                        "price": 100000, "historical_sold": 99}},
    ], "total_count": 2}
    fake_client = SimpleNamespace(
        search=lambda k, sort="price_asc", limit=30: {"ok": True, "body": body})
    monkeypatch.setattr(shopee, "_browser_module",
                        lambda: SimpleNamespace(get_client=lambda: fake_client))
    out = shopee._browser_search("iphone", "price_asc", 30)
    assert [i["name"] for i in out["items"]] == ["A", "B"]  # cheapest first
    out = shopee._browser_search("iphone", "sales", 30)
    assert [i["name"] for i in out["items"]] == ["A", "B"]  # most sold first
    out = shopee._browser_search("iphone", "price_desc", 30)
    assert [i["name"] for i in out["items"]] == ["B", "A"]


def test_browser_flash_sale_orchestrates(monkeypatch):
    now = time.time()
    sessions_body = {"sessions": [
        {"promotionid": 111, "start_time": now - 100, "end_time": now + 100,
         "status": 1}]}
    itemids_body = {"promotionid": 111, "itemids": [1, 2, 3]}
    items_body = {"items": [
        {"itemid": 1, "shopid": 2, "name": "A", "price": 100000,
         "image": "img1", "historical_sold": 5, "stock": 10,
         "shop_location": "Jakarta", "rating_star": 4.5,
         "price_before_discount": 200000, "discount": 50},
        {"itemid": 2, "shopid": 2, "name": "Cheapest", "price": 50000,
         "image": "img2", "historical_sold": 1, "stock": 3,
         "shop_location": "Jakarta", "rating_star": 4.0,
         "price_before_discount": 100000, "discount": 50},
        {"itemid": 3, "shopid": 2, "name": "Priciest", "price": 300000,
         "image": "img3", "historical_sold": 9, "stock": 20,
         "shop_location": "Jakarta", "rating_star": 4.9,
         "price_before_discount": 600000, "discount": 50}]}
    captured = {
        "api/v4/flash_sale/get_all_sessions": sessions_body,
        "api/v4/flash_sale/get_all_itemids": itemids_body,
        "api/v4/flash_sale/flash_sale_batch_get_items": items_body,
    }
    fake_client = SimpleNamespace(flash_sale=lambda: {"ok": True,
                                                      "captured": captured})
    monkeypatch.setattr(shopee, "_browser_module",
                        lambda: SimpleNamespace(get_client=lambda: fake_client))
    out = shopee._browser_flash_sale()
    assert out["current"]["promotionid"] == 111
    assert len(out["items"]) == 3
    assert out["items"][0]["price"] == 1.0
    assert out["items"][0]["original_price"] == 2.0
    assert out["items"][0]["url"] == "https://shopee.co.id/product/2/1"
    # `cheapest` is the same normalized items, sorted by price ascending.
    assert [i["name"] for i in out["cheapest"]] == ["Cheapest", "A", "Priciest"]
    assert [i["price"] for i in out["cheapest"]] == [0.5, 1.0, 3.0]


def test_browser_flash_sale_skips_mismatched_session_items(monkeypatch):
    now = time.time()
    sessions_body = {"sessions": [
        {"promotionid": 111, "start_time": now - 100, "end_time": now + 100}]}
    itemids_body = {"promotionid": 999, "itemids": [1]}  # SPA showed another
    items_body = {"items": [{"itemid": 1, "shopid": 2, "name": "A",
                             "price": 100000}]}
    captured = {
        "api/v4/flash_sale/get_all_sessions": sessions_body,
        "api/v4/flash_sale/get_all_itemids": itemids_body,
        "api/v4/flash_sale/flash_sale_batch_get_items": items_body,
    }
    fake_client = SimpleNamespace(flash_sale=lambda: {"ok": True,
                                                      "captured": captured})
    monkeypatch.setattr(shopee, "_browser_module",
                        lambda: SimpleNamespace(get_client=lambda: fake_client))
    out = shopee._browser_flash_sale()
    assert out["current"]["promotionid"] == 111
    assert out["items"] == []  # never mix sessions


def test_browser_flash_sale_blocked_result(monkeypatch):
    fake_client = SimpleNamespace(
        flash_sale=lambda: {"ok": False, "error": "blocked", "message": "x"})
    monkeypatch.setattr(shopee, "_browser_module",
                        lambda: SimpleNamespace(get_client=lambda: fake_client))
    out = shopee._browser_flash_sale()
    assert out["error"] == "blocked"


def test_browser_flash_sale_sessions_only_returns_empty_items(monkeypatch):
    """No itemids/items captured (no live session) -> sessions + empty items,
    not a block."""
    now = time.time()
    sessions_body = {"sessions": [
        {"promotionid": 111, "start_time": now - 100, "end_time": now + 100}]}
    captured = {"api/v4/flash_sale/get_all_sessions": sessions_body}
    fake_client = SimpleNamespace(flash_sale=lambda: {"ok": True,
                                                      "captured": captured})
    monkeypatch.setattr(shopee, "_browser_module",
                        lambda: SimpleNamespace(get_client=lambda: fake_client))
    out = shopee._browser_flash_sale()
    assert out["current"]["promotionid"] == 111
    assert out["items"] == []