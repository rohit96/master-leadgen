"""Trustpilot scraper — finds companies and their review profiles."""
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


class TrustpilotScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "trustpilot"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.REVIEW_SITE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = ctx.company_names + ctx.keywords
        for query in queries[:15]:
            url = f"https://www.trustpilot.com/search?query={quote_plus(query)}"
            try:
                async with get_page() as page:
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(2)

                    results = await page.query_selector_all("[class*='business-unit'], [class*='result']")
                    for result in results[:10]:
                        text = await result.inner_text()
                        name = text.strip().split("\n")[0][:80]

                        link_el = await result.query_selector("a[href*='/review/']")
                        href = ""
                        if link_el:
                            href = await link_el.get_attribute("href") or ""

                        lead = Lead(
                            company_name=name,
                            bio=text.strip()[:300],
                            source_platforms=["trustpilot"],
                            lead_type="company",
                        )

                        if href:
                            full_url = f"https://www.trustpilot.com{href}" if href.startswith("/") else href
                            lead.add_profile("trustpilot", full_url)

                        yield lead
            except Exception as e:
                logger.debug(f"Trustpilot search failed: {e}")
