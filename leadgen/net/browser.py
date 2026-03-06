"""Playwright browser pool for JS-rendered pages."""
from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import AsyncIterator

from leadgen.net.ua_rotator import get_random_ua

logger = logging.getLogger(__name__)

_playwright = None
_browser = None
_lock = asyncio.Lock()


async def _ensure_browser():
    """Lazy-init Playwright browser."""
    global _playwright, _browser
    if _browser is None:
        from playwright.async_api import async_playwright
        _playwright = await async_playwright().start()
        _browser = await _playwright.chromium.launch(
            headless=True,
            args=["--disable-blink-features=AutomationControlled"],
        )
        logger.info("Playwright browser launched")
    return _browser


@asynccontextmanager
async def get_page(**kwargs) -> AsyncIterator:
    """Get a new browser page (context manager)."""
    async with _lock:
        browser = await _ensure_browser()

    context = await browser.new_context(
        user_agent=kwargs.get("user_agent", get_random_ua()),
        viewport={"width": 1920, "height": 1080},
        locale="en-US",
    )
    page = await context.new_page()

    # Block heavy resources for speed
    await page.route("**/*.{png,jpg,jpeg,gif,svg,woff,woff2,ttf}", lambda route: route.abort())

    try:
        yield page
    finally:
        await page.close()
        await context.close()


async def close_browser() -> None:
    """Shut down the browser."""
    global _playwright, _browser
    if _browser:
        await _browser.close()
        _browser = None
    if _playwright:
        await _playwright.stop()
        _playwright = None
