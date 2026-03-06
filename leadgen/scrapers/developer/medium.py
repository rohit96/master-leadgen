"""Medium — tech blog author profiles."""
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


class MediumScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "medium"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DEVELOPER

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = list(ctx.keywords[:5])
        for company in ctx.company_names[:10]:
            queries.append(company)

        seen_authors = set()

        for query in queries:
            try:
                async with get_page() as page:
                    url = f"https://medium.com/search?q={quote_plus(query)}"
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(3)

                    # Find article cards and author links
                    author_links = await page.query_selector_all(
                        "a[href*='/@'], a[data-testid*='author']"
                    )
                    for link in author_links[:30]:
                        try:
                            href = await link.get_attribute("href") or ""
                            name = await link.inner_text()
                            name = name.strip()

                            if not name or len(name) > 60 or name in seen_authors:
                                continue
                            seen_authors.add(name)

                            # Extract username from URL
                            username_match = re.search(r"/@([^/?]+)", href)
                            username = username_match.group(1) if username_match else ""

                            lead = Lead(
                                full_name=name,
                                source_platforms=["medium"],
                                tags=["writer", "tech-author"],
                            )
                            if username:
                                lead.add_profile("medium", f"https://medium.com/@{username}")

                            for company in ctx.company_names:
                                if company.lower() in name.lower():
                                    lead.company_name = company

                            yield lead
                        except Exception:
                            continue
            except Exception as e:
                logger.debug(f"Medium search failed: {e}")
