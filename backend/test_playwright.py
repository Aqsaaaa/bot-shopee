"""Tests for the Playwright cookie refresher — pure helpers only, no browser.

The module imports cleanly without playwright installed (guarded import), so
these tests run anywhere; refresh_shopee_cookies itself is only exercised for
its graceful failure path.
"""

import json
import threading
import time

import pytest

import shopee_playwright as sw


def _browser_cookie(name, value="v1"):
    return {"name": name, "value": value, "domain": ".shopee.co.id", "path": "/"}


# ---------------------------------------------------------------------------
# Cookie shape conversion
# ---------------------------------------------------------------------------

def test_normalize_from_string():
    out = sw.normalize_cookies("a=1; b=2; empty; =garbage")
    assert {c["name"]: c["value"] for c in out} == {"a": "1", "b": "2"}
    assert out[0]["domain"] == ".shopee.co.id"
    assert out[0]["path"] == "/"


def test_normalize_from_dict():
    out = sw.normalize_cookies({"csrftoken": "xyz", "SPC_U": "u", "SPC_CDS": ""})
    assert {c["name"]: c["value"] for c in out} == {"csrftoken": "xyz", "SPC_U": "u"}


def test_normalize_list_defaults_domain_and_path():
    out = sw.normalize_cookies([{"name": "n", "value": "v"}, {"name": "o", "value": "w", "domain": "shopee.co.id"}])
    assert out[0]["domain"] == ".shopee.co.id"
    assert out[0]["path"] == "/"
    assert out[1]["domain"] == "shopee.co.id"  # preserved when present


def test_normalize_rejects_unknown_type():
    with pytest.raises(TypeError):
        sw.normalize_cookies(42)


def test_cookies_to_string_skips_empty_values():
    out = sw._cookies_to_string(
        [{"name": "a", "value": "1"}, {"name": "b", "value": ""}]
    )
    assert out == "a=1"


# ---------------------------------------------------------------------------
# Cache freshness (TTL + challenge-token checks)
# ---------------------------------------------------------------------------

def test_needs_refresh_when_no_cache(tmp_path):
    assert sw.needs_refresh(tmp_path / "missing.json") is True


def test_needs_refresh_false_when_fresh_with_tokens(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(
        json.dumps(
            {
                "saved_at": time.time(),
                "cookies": [_browser_cookie("SPC_CDS"), _browser_cookie("SPC_EC")],
            }
        )
    )
    assert sw.needs_refresh(p) is False


def test_needs_refresh_when_stale(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(
        json.dumps(
            {
                "saved_at": time.time() - sw.CACHE_TTL_SECONDS - 1,
                "cookies": [_browser_cookie("SPC_CDS"), _browser_cookie("SPC_EC")],
            }
        )
    )
    assert sw.needs_refresh(p) is True


def test_needs_refresh_when_tokens_missing(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(
        json.dumps(
            {
                "saved_at": time.time(),
                "cookies": [_browser_cookie("SPC_U"), _browser_cookie("SPC_EC")],
            }
        )
    )
    assert sw.needs_refresh(p) is True


def test_needs_refresh_when_token_value_empty(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(
        json.dumps(
            {
                "saved_at": time.time(),
                "cookies": [_browser_cookie("SPC_CDS", ""), _browser_cookie("SPC_EC")],
            }
        )
    )
    assert sw.needs_refresh(p) is True


# ---------------------------------------------------------------------------
# refresh_shopee_cookies failure modes (no browser in CI)
# ---------------------------------------------------------------------------

@pytest.mark.skipif(sw.is_available(), reason="playwright installed")
def test_refresh_raises_clear_error_without_playwright(tmp_path):
    # Deterministic: a cache path that cannot exist -> skip path can't trigger
    with pytest.raises(RuntimeError, match="playwright is not installed"):
        sw.refresh_shopee_cookies(cache_path=tmp_path / "missing.json")


def test_refresh_if_needed_skips_fresh_cache(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(
        json.dumps(
            {
                "saved_at": time.time(),
                "cookies": [_browser_cookie("SPC_CDS"), _browser_cookie("SPC_EC")],
                "cookie_string": "SPC_CDS=x; SPC_EC=y",
            }
        )
    )
    result, did_refresh = sw.refresh_if_needed(cache_path=p)
    assert did_refresh is False
    assert result["from_cache"] is True
    assert result["status"] == "cached"


def test_refresh_returns_cache_without_browser_when_fresh(tmp_path):
    """Without force_refresh, a fresh cache short-circuits before any browser
    logic (works even though playwright is not installed in this env)."""
    p = tmp_path / "c.json"
    p.write_text(
        json.dumps(
            {
                "saved_at": time.time(),
                "cookies": [_browser_cookie("SPC_CDS"), _browser_cookie("SPC_EC")],
                "cookie_string": "SPC_CDS=x; SPC_EC=y",
            }
        )
    )
    result = sw.refresh_shopee_cookies(cache_path=p)
    assert result["from_cache"] is True
    assert result["persisted"] is False
    assert result["status"] == "cached"
    assert result["has_spc_cds"] and result["has_spc_ec"]
    assert len(result["cookies"]) == 2


def test_refresh_if_needed_force_bypasses_fresh_cache(tmp_path, monkeypatch):
    p = tmp_path / "c.json"
    p.write_text(
        json.dumps(
            {
                "saved_at": time.time(),
                "cookies": [_browser_cookie("SPC_CDS"), _browser_cookie("SPC_EC")],
                "cookie_string": "SPC_CDS=x; SPC_EC=y",
            }
        )
    )
    calls = {"n": 0}

    def fake_refresh(**kw):
        calls["n"] += 1
        assert kw.get("force_refresh") is True
        return {"has_spc_cds": True, "has_spc_ec": True, "cookies": []}

    monkeypatch.setattr(sw, "refresh_shopee_cookies", fake_refresh)
    _, did = sw.refresh_if_needed(cache_path=p, force_refresh=True)
    assert did is True
    _, did = sw.refresh_if_needed(cache_path=p)
    assert did is False
    assert calls["n"] == 1  # only the forced call reached the refresher


def test_refresh_retries_until_tokens_minted(monkeypatch, tmp_path):
    """The browser loop retries up to max_attempts until both challenge
    tokens appear, then persists."""
    monkeypatch.setattr(sw, "_get_sync_playwright", lambda: type("Fake", (), {})())
    monkeypatch.setattr(sw, "_seed_cookies", lambda source: [])
    monkeypatch.setattr(sw.shopee, "save_cookies", lambda s: None)  # don't touch real cookies.txt
    attempts = {"n": 0}

    def fake_challenge(*a, **kw):
        attempts["n"] += 1
        if attempts["n"] == 1:
            return [_browser_cookie("SPC_U")]  # no challenge tokens yet
        return [_browser_cookie("SPC_CDS"), _browser_cookie("SPC_EC")]

    monkeypatch.setattr(sw, "_run_challenge", fake_challenge)
    p = tmp_path / "c.json"
    result = sw.refresh_shopee_cookies(
        cache_path=p, force_refresh=True, wait_seconds=0, attempt_gap_s=0
    )
    assert attempts["n"] == 2
    assert result["persisted"] is True
    assert result["status"] == "refreshed"
    assert result["has_spc_cds"] and result["has_spc_ec"]
    assert sw.needs_refresh(p) is False  # cache was written


def test_refresh_keeps_previous_cookies_when_no_tokens(monkeypatch, tmp_path):
    """3 attempts without tokens -> NOT persisted; the previous cache file
    stays untouched (fallback to the old session)."""
    monkeypatch.setattr(sw, "_get_sync_playwright", lambda: type("Fake", (), {})())
    monkeypatch.setattr(sw, "_seed_cookies", lambda source: [])
    monkeypatch.setattr(
        sw, "_run_challenge", lambda *a, **kw: [_browser_cookie("SPC_U")]
    )
    p = tmp_path / "c.json"
    p.write_text(
        json.dumps(
            {
                "saved_at": time.time(),
                "cookies": [_browser_cookie("SPC_CDS"), _browser_cookie("SPC_EC")],
                "cookie_string": "old-session",
            }
        )
    )
    result = sw.refresh_shopee_cookies(
        cache_path=p, force_refresh=True, wait_seconds=0, attempt_gap_s=0
    )
    assert result["persisted"] is False
    assert result["status"] == "failed"
    assert result["has_spc_cds"] is False
    assert json.loads(p.read_text())["cookie_string"] == "old-session"


def test_refresh_busy_when_another_refresh_in_flight(monkeypatch):
    """A second refresh while one is running returns busy without launching.
    _REFRESH_LOCK is an RLock, so the lock must be held from a DIFFERENT
    thread — same-thread acquisition is reentrant by design (that is what
    lets shopee.py's _try_refresh hold it across refresh_shopee_cookies())."""
    monkeypatch.setattr(sw, "_get_sync_playwright", lambda: type("Fake", (), {})())
    held = threading.Event()
    release = threading.Event()

    def holder():
        sw._REFRESH_LOCK.acquire(blocking=False)
        held.set()
        release.wait(5)
        sw._REFRESH_LOCK.release()

    t = threading.Thread(target=holder)
    t.start()
    assert held.wait(5)
    try:
        result = sw.refresh_shopee_cookies(force_refresh=True)
        assert result["busy"] is True
        assert result["persisted"] is False
        assert result["status"] == "busy"
    finally:
        release.set()
        t.join(timeout=5)
    assert not t.is_alive()


# ---------------------------------------------------------------------------
# Lazy import, load_cookies, SHOPEE_REFRESH_ATTEMPTS
# ---------------------------------------------------------------------------

def test_importing_module_does_not_import_playwright():
    """Lazy-import contract: importing shopee_playwright must never pull in
    the playwright package — it is only needed for an actual browser run.

    Checked in a subprocess: the skipif marker on the no-playwright test calls
    is_available() at collection time, which legitimately imports playwright
    when it is installed — so the in-process sys.modules is not a clean probe."""
    import subprocess
    import sys
    from pathlib import Path

    probe = (
        "import shopee_playwright, sys\n"
        "assert 'playwright' not in sys.modules, 'playwright was imported'\n"
        "print('OK')\n"
    )
    run = subprocess.run(
        [sys.executable, "-c", probe],
        capture_output=True, text=True, cwd=Path(__file__).resolve().parent,
        timeout=30,
    )
    assert run.returncode == 0, run.stderr
    assert run.stdout.strip() == "OK"


def test_load_cookies_returns_cache(tmp_path):
    p = tmp_path / "c.json"
    p.write_text(
        json.dumps(
            {
                "saved_at": 1234.5,
                "cookies": [_browser_cookie("SPC_CDS")],
                "cookie_string": "SPC_CDS=v1",
            }
        )
    )
    data = sw.load_cookies(p)
    assert data["saved_at"] == 1234.5
    assert data["cookie_string"] == "SPC_CDS=v1"


def test_load_cookies_none_when_missing(tmp_path):
    assert sw.load_cookies(tmp_path / "absent.json") is None


def test_load_cookies_none_when_corrupt(tmp_path):
    p = tmp_path / "c.json"
    p.write_text("{not valid json")
    assert sw.load_cookies(p) is None
    assert sw.needs_refresh(p) is True  # corrupt cache -> refresh fresh


def test_attempts_env_controls_retry_count(monkeypatch, tmp_path):
    """SHOPEE_REFRESH_ATTEMPTS sets the retry budget when max_attempts is
    not passed explicitly."""
    monkeypatch.setenv("SHOPEE_REFRESH_ATTEMPTS", "2")
    monkeypatch.setattr(sw, "_get_sync_playwright", lambda: type("Fake", (), {})())
    monkeypatch.setattr(sw, "_seed_cookies", lambda source: [])
    attempts = {"n": 0}

    def fake_challenge(*a, **kw):
        attempts["n"] += 1
        return []  # never mints tokens

    monkeypatch.setattr(sw, "_run_challenge", fake_challenge)
    result = sw.refresh_shopee_cookies(
        cache_path=tmp_path / "c.json", force_refresh=True,
        wait_seconds=0, attempt_gap_s=0,
    )
    assert attempts["n"] == 2
    assert result["persisted"] is False
    assert result["status"] == "failed"


def test_browser_disables_automation_flags(monkeypatch):
    """The Chromium launch must pass the automation-disabling flag and the
    context must hide navigator.webdriver — otherwise the challenge
    fingerprints the browser as automated."""
    import types
    seen = {"launch_kwargs": None, "init_scripts": []}

    class FakeContext:
        def new_page(self):
            return types.SimpleNamespace(goto=lambda *a, **kw: None)

        def cookies(self):
            return []

        def add_init_script(self, script):
            seen["init_scripts"].append(script)

        def add_cookies(self, cookies):
            pass

    class FakeBrowser:
        def new_context(self, **kw):
            return FakeContext()

        def close(self):
            pass

    def recording_launch(**kw):
        seen["launch_kwargs"] = kw
        return FakeBrowser()

    class FakePlaywright:
        def __enter__(self):
            return types.SimpleNamespace(chromium=types.SimpleNamespace(
                launch=recording_launch))

        def __exit__(self, *a):
            return False

    def fake_playwright():
        return FakePlaywright()

    monkeypatch.setattr(sw, "_get_sync_playwright", lambda: fake_playwright)
    monkeypatch.setattr(sw, "_seed_cookies", lambda source: [])
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)

    sw._run_challenge(True, 8, 45000, [])
    assert "--disable-blink-features=AutomationControlled" in seen["launch_kwargs"]["args"]
    assert seen["init_scripts"] == [sw.STEALTH_INIT_SCRIPT]
    assert "navigator" in sw.STEALTH_INIT_SCRIPT and "webdriver" in sw.STEALTH_INIT_SCRIPT


def test_navigation_fallback_waits_on_homepage(monkeypatch):
    """When the flash-sale page fails to load, the challenge still runs on
    the homepage — the browser must be pointed back there and given the same
    settle time."""
    import types
    navigations = []

    class FakePage:
        def goto(self, url, **kw):
            pass  # recording happens in the patched wrapper below

    class FakeContext:
        def new_page(self):
            return FakePage()

        def cookies(self):
            return []

        def add_init_script(self, script):
            pass

        def add_cookies(self, cookies):
            pass

    class FakeBrowser:
        def new_context(self, **kw):
            return FakeContext()

        def close(self):
            pass

    class FakePlaywright:
        def __enter__(self):
            return types.SimpleNamespace(chromium=types.SimpleNamespace(
                launch=lambda **kw: FakeBrowser()))

        def __exit__(self, *a):
            return False

    def fake_playwright():  # _run_challenge calls sync_playwright() -> context manager
        return FakePlaywright()

    monkeypatch.setattr(sw, "_get_sync_playwright", lambda: fake_playwright)
    monkeypatch.setattr(sw, "_seed_cookies", lambda source: [])

    # Record every navigation attempt; the flash-sale one throws -> the
    # fallback to the homepage must happen.
    def recording_goto(self, url, **kw):
        navigations.append(url)
        if sw.SHOPEE_FLASH_SALE in url:
            raise TimeoutError("navigation timed out")

    monkeypatch.setattr(FakePage, "goto", recording_goto)
    # Keep the test fast: no real sleeps.
    monkeypatch.setattr(sw.time, "sleep", lambda s: None)

    sw._run_challenge(True, 8, 45000, [])
    assert navigations.count(sw.SHOPEE_HOME) == 2  # initial + fallback
    assert sw.SHOPEE_FLASH_SALE in navigations  # attempted once

