"""Dribbble scraper — finds designers and creative professionals.

Uses Dribbble's public pages (no API key needed) via Playwright.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.net.captcha_detector import detect_captcha
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)


class DribbbleScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "dribbble"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.CREATIVE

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

        for query in queries[:10]:
            async for lead in self._search_designers(query):
                yield lead

    async def _search_designers(self, query: str) -> AsyncIterator[Lead]:
        """Search Dribbble for designers matching a query."""
        url = f"https://dribbble.com/search/users?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("Dribbble CAPTCHA detected")
                    return

                # Find designer cards
                cards = await page.query_selector_all(
                    '[class*="user-card"], [class*="designer"], .search-result'
                )
                if not cards:
                    cards = await page.query_selector_all('a[href*="/"][class*="shot"]')

                for card in cards[:20]:
                    try:
                        # Name
                        name_el = await card.query_selector(
                            'h3, h4, [class*="name"], [class*="display-name"]'
                        )
                        name = await name_el.inner_text() if name_el else ""
                        name = name.strip()

                        if not name or len(name) < 2:
                            continue

                        # Bio/headline
                        bio_el = await card.query_selector(
                            '[class*="bio"], [class*="tagline"], p'
                        )
                        bio = await bio_el.inner_text() if bio_el else ""

                        # Profile URL
                        link_el = await card.query_selector("a[href]")
                        profile_url = ""
                        if link_el:
                            href = await link_el.get_attribute("href") or ""
                            if href.startswith("/"):
                                profile_url = f"https://dribbble.com{href}"
                            elif "dribbble.com" in href:
                                profile_url = href

                        # Location
                        loc_el = await card.query_selector(
                            '[class*="location"], [class*="city"]'
                        )
                        location = await loc_el.inner_text() if loc_el else ""

                        lead = Lead(
                            full_name=name,
                            bio=bio.strip()[:500] if bio else "",
                            location=location.strip() if location else "",
                            source_platforms=["dribbble"],
                            tags=["designer"],
                        )

                        if profile_url:
                            lead.add_profile("dribbble", profile_url)

                        parts = name.split(None, 1)
                        lead.first_name = parts[0] if parts else ""
                        lead.last_name = parts[1] if len(parts) > 1 else ""

                        # Tags from bio
                        if bio:
                            bio_lower = bio.lower()
                            for tag in ["founder", "freelancer", "creative director", "art director"]:
                                if tag in bio_lower:
                                    lead.tags.append(tag.replace(" ", "-"))
                            if not lead.title:
                                lead.title = bio.strip()[:100]

                        yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.warning(f"Dribbble search failed for '{query}': {e}")
