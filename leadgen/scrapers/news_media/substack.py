"""Substack scraper — finds newsletter authors and their profiles."""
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


class SubstackScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "substack"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.NEWS_MEDIA

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = ctx.company_names + ctx.keywords
        for query in queries[:10]:
            url = f"https://substack.com/search/{quote_plus(query)}"
            try:
                async with get_page() as page:
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(2)

                    results = await page.query_selector_all("[class*='publication'], [class*='search-result']")
                    for result in results[:15]:
                        text = await result.inner_text()
                        link_el = await result.query_selector("a[href]")
                        href = ""
                        if link_el:
                            href = await link_el.get_attribute("href") or ""

                        lines = [l.strip() for l in text.strip().split("\n") if l.strip()]
                        if not lines:
                            continue

                        lead = Lead(
                            bio=text.strip()[:300],
                            source_platforms=["substack"],
                            tags=["author", "newsletter"],
                        )

                        # First line usually newsletter name, look for author
                        author_match = re.search(r"[Bb]y\s+([A-Z][a-z]+ [A-Z][a-z]+)", text)
                        if author_match:
                            lead.full_name = author_match.group(1)

                        if href and "substack.com" in href:
                            lead.add_profile("substack", href)

                        if lead.full_name or lead.profiles:
                            yield lead
            except Exception as e:
                logger.debug(f"Substack search failed: {e}")
