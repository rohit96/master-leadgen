"""Startup Graveyard scraper — startupgraveyard.io tracks dead startups."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)


class StartupGraveyardScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "startup_graveyard"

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
        url = "https://www.startupgraveyard.io/"
        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(3)

                # Find startup cards/entries
                cards = await page.query_selector_all("[class*='startup'], [class*='card'], .grave-card")
                if not cards:
                    cards = await page.query_selector_all("a[href*='startup']")

                for card in cards[:50]:
                    try:
                        text = await card.inner_text()

                        matched_company = None
                        for company in ctx.company_names:
                            if company.lower() in text.lower():
                                matched_company = company
                                break

                        if not matched_company and ctx.company_names:
                            continue

                        company_name = matched_company or text.split("\n")[0].strip()[:80]

                        href = await card.get_attribute("href") or ""

                        lead = Lead(
                            company_name=company_name,
                            bio=text.strip()[:500],
                            tags=["dead-startup"],
                            source_platforms=["startup_graveyard"],
                        )
                        lead.signals["company_status"] = "shut_down"

                        if href:
                            full_url = href if href.startswith("http") else f"https://www.startupgraveyard.io{href}"
                            lead.add_profile("startup_graveyard", full_url)

                        # Extract founder if mentioned
                        founder_match = re.search(
                            r"(?:founded|founder|ceo|by)[:\s]+([A-Z][a-z]+ [A-Z][a-z]+)", text, re.I
                        )
                        if founder_match:
                            lead.full_name = founder_match.group(1)
                            lead.title = "Founder"
                            lead.tags.append("founder")

                        yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.warning(f"Startup Graveyard scrape failed: {e}")
