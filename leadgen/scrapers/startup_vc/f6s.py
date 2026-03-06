"""F6S scraper — startup directory with founder profiles."""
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


class F6SScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "f6s"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.STARTUP_VC

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = ctx.company_names + ctx.keywords
        for query in queries[:15]:
            url = f"https://www.f6s.com/search?q={quote_plus(query)}"
            try:
                async with get_page() as page:
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(2)

                    cards = await page.query_selector_all("a[href*='/company/'], a[href*='/profile/']")
                    for card in cards[:10]:
                        text = await card.inner_text()
                        href = await card.get_attribute("href") or ""
                        name = text.strip().split("\n")[0]

                        if not name or len(name) < 2:
                            continue

                        lead = Lead(source_platforms=["f6s"])
                        if "/profile/" in href:
                            lead.full_name = name
                            full_url = f"https://www.f6s.com{href}" if href.startswith("/") else href
                            lead.add_profile("f6s", full_url)
                        else:
                            lead.company_name = name

                        for company in ctx.company_names:
                            if company.lower() in text.lower():
                                lead.company_name = company
                                break

                        if lead.full_name or lead.company_name:
                            yield lead
            except Exception as e:
                logger.debug(f"F6S search failed: {e}")
