"""Replit — online IDE developer profiles."""
from __future__ import annotations

import asyncio
import logging
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)


class ReplitScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "replit"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DEVELOPER

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (3, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = list(ctx.keywords[:5])

        seen = set()
        for query in queries:
            try:
                async with get_page() as page:
                    url = f"https://replit.com/search?q={quote_plus(query)}&type=users"
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(2)

                    cards = await page.query_selector_all(
                        "[class*='user'], [class*='UserCard'], [class*='search-result']"
                    )
                    for card in cards[:20]:
                        try:
                            name_el = await card.query_selector("a, h3, [class*='username']")
                            if not name_el:
                                continue
                            name = (await name_el.inner_text()).strip()
                            href = await name_el.get_attribute("href") or ""

                            if name in seen or not name or len(name) > 50:
                                continue
                            seen.add(name)

                            bio_el = await card.query_selector("[class*='bio'], p")
                            bio = ""
                            if bio_el:
                                bio = (await bio_el.inner_text()).strip()

                            lead = Lead(
                                full_name=name,
                                bio=bio[:300],
                                source_platforms=["replit"],
                                tags=["developer"],
                            )
                            if href:
                                profile_url = href if href.startswith("http") else f"https://replit.com{href}"
                                lead.add_profile("replit", profile_url)

                            yield lead
                        except Exception:
                            continue
            except Exception as e:
                logger.debug(f"Replit search failed: {e}")
