"""Shared fixtures for the backend test suite."""

import pytest

import shopee


@pytest.fixture(autouse=True)
def _no_auto_cookie_refresh(monkeypatch):
    """Keep tests hermetic: never launch Playwright or hit the cookie-refresh
    path, no matter what SHOPEE_AUTO_REFRESH says in the environment. Tests
    that exercise the retry/lock/failure logic override these with their own
    stubs (set _playwright_available -> True and stub the refresher)."""
    monkeypatch.setattr(shopee, "_ensure_fresh_cookies", lambda: None)
    monkeypatch.setattr(shopee, "_playwright_available", lambda: False)
    # Never route through the browser client in tests unless a test
    # explicitly re-enables it (browser routing tests override this).
    monkeypatch.setattr(shopee, "_browser_mode_active", lambda: False)
