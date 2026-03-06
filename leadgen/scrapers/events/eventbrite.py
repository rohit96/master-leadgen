"""Eventbrite scraper — finds event organizers."""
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


class EventbriteScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "eventbrite"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.EVENTS

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = ctx.company_names + ctx.keywords
        for query in queries[:10]:
            url = f"https://www.eventbrite.com/d/online/{quote_plus(query)}/"
            try:
                async with get_page() as page:
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(2)

                    cards = await page.query_selector_all("[class*='event-card'], [class*='search-result']")
                    for card in cards[:15]:
                        text = await card.inner_text()
                        link_el = await card.query_selector("a[href*='/e/']")
                        href = await link_el.get_attribute("href") if link_el else ""

                        lead = Lead(
                            bio=text.strip()[:300],
                            source_platforms=["eventbrite"],
                            tags=["event-organizer"],
                        )

                        # Try to find organizer
                        org_match = re.search(r"(?:by|organized by|hosted by)\s+(.+?)(?:\n|$)", text, re.I)
                        if org_match:
                            organizer = org_match.group(1).strip()[:80]
                            if len(organizer.split()) <= 4:
                                lead.full_name = organizer
                            else:
                                lead.company_name = organizer

                        if href:
                            lead.add_profile("eventbrite", href)

                        if lead.full_name or lead.company_name:
                            yield lead
            except Exception as e:
                logger.debug(f"Eventbrite search failed: {e}")
