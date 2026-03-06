"""Kaggle — data science competition profiles."""
from __future__ import annotations

import asyncio
import logging
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)


class KaggleScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "kaggle"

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
                    url = f"https://www.kaggle.com/search?q={quote_plus(query)}&category=users"
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(3)

                    # User cards in search results
                    cards = await page.query_selector_all(
                        "[class*='user-card'], [class*='SearchResult'], li[class*='MuiListItem']"
                    )
                    for card in cards[:20]:
                        try:
                            name_el = await card.query_selector(
                                "a[href*='/'], h3, [class*='display-name']"
                            )
                            if not name_el:
                                continue
                            name = (await name_el.inner_text()).strip()
                            href = await name_el.get_attribute("href") or ""

                            if name in seen or not name or len(name) > 50:
                                continue
                            seen.add(name)

                            bio_el = await card.query_selector(
                                "[class*='bio'], [class*='occupation'], p"
                            )
                            bio = ""
                            if bio_el:
                                bio = (await bio_el.inner_text()).strip()

                            lead = Lead(
                                full_name=name,
                                bio=bio[:300],
                                source_platforms=["kaggle"],
                                tags=["data-scientist", "kaggle"],
                            )
                            if href:
                                profile_url = href if href.startswith("http") else f"https://www.kaggle.com{href}"
                                lead.add_profile("kaggle", profile_url)

                            yield lead
                        except Exception:
                            continue
            except Exception as e:
                logger.debug(f"Kaggle search failed: {e}")
