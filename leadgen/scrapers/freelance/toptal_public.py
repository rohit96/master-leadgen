"""Toptal public profiles scraper — finds top freelancers."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)


class ToptalPublicScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "toptal_public"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.FREELANCE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (3, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = ctx.keywords or ["developer"]
        for query in queries[:5]:
            url = f"https://www.toptal.com/developers?q={quote_plus(query)}"
            try:
                async with get_page() as page:
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(2)

                    cards = await page.query_selector_all("[class*='talent'], [class*='developer-card']")
                    for card in cards[:20]:
                        text = await card.inner_text()
                        link_el = await card.query_selector("a[href*='/resume']")
                        href = await link_el.get_attribute("href") if link_el else ""

                        lines = [l.strip() for l in text.split("\n") if l.strip()]
                        if not lines:
                            continue

                        lead = Lead(
                            full_name=lines[0][:50] if lines else "",
                            title=lines[1][:100] if len(lines) > 1 else "",
                            bio=text.strip()[:300],
                            source_platforms=["toptal"],
                            tags=["freelancer", "toptal"],
                        )
                        if href:
                            full_url = f"https://www.toptal.com{href}" if href.startswith("/") else href
                            lead.add_profile("toptal", full_url)

                        if lead.full_name:
                            yield lead
            except Exception as e:
                logger.debug(f"Toptal search failed: {e}")
