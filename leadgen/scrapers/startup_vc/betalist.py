"""BetaList scraper — directory of early-stage startups."""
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


class BetaListScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "betalist"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.STARTUP_VC

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = ctx.company_names + ctx.keywords
        for query in queries[:10]:
            url = f"https://betalist.com/search?q={quote_plus(query)}"
            try:
                async with get_page() as page:
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(2)

                    cards = await page.query_selector_all("[class*='startup'], [class*='card']")
                    for card in cards[:15]:
                        text = await card.inner_text()
                        name = text.strip().split("\n")[0][:80]

                        lead = Lead(
                            company_name=name,
                            bio=text.strip()[:300],
                            source_platforms=["betalist"],
                        )

                        founder_match = re.search(
                            r"(?:by|founder)[:\s]+([A-Z][a-z]+ [A-Z][a-z]+)", text, re.I
                        )
                        if founder_match:
                            lead.full_name = founder_match.group(1)
                            lead.title = "Founder"
                            lead.tags.append("founder")

                        yield lead
            except Exception as e:
                logger.debug(f"BetaList search failed: {e}")
