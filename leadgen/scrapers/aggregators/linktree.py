"""Linktree scraper — personal link pages with social profiles."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)


class LinktreeScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "linktree"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.AGGREGATOR

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        for kw in ctx.keywords[:10]:
            slug = kw.lower().replace(" ", "").replace(".", "")
            url = f"https://linktr.ee/{slug}"
            try:
                async with get_page() as page:
                    resp = await page.goto(url, wait_until="domcontentloaded", timeout=10000)
                    if not resp or resp.status == 404:
                        continue

                    await asyncio.sleep(1)

                    name_el = await page.query_selector("h1, [data-testid*='profile']")
                    name = await name_el.inner_text() if name_el else ""

                    lead = Lead(
                        full_name=name.strip() if name else kw,
                        source_platforms=["linktree"],
                    )
                    lead.add_profile("linktree", url)

                    # Extract all links
                    links = await page.query_selector_all("a[href]")
                    for link in links:
                        href = await link.get_attribute("href") or ""
                        if "linkedin.com/in/" in href:
                            lead.add_profile("linkedin", href)
                        elif "twitter.com/" in href or "x.com/" in href:
                            lead.add_profile("twitter", href)
                        elif "github.com/" in href:
                            lead.add_profile("github", href)
                        elif "instagram.com/" in href:
                            lead.add_profile("instagram", href)

                    if lead.full_name:
                        yield lead
            except Exception:
                continue
