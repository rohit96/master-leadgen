"""About.me scraper — personal profile pages with social links."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)


class AboutMeScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "about_me"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.AGGREGATOR

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        for kw in ctx.keywords[:10]:
            # Use Google to find about.me profiles
            slug = kw.lower().replace(" ", "")
            url = f"https://about.me/{slug}"
            try:
                async with get_page() as page:
                    resp = await page.goto(url, wait_until="domcontentloaded", timeout=10000)
                    if not resp or resp.status == 404:
                        continue

                    await asyncio.sleep(1)
                    html = await page.content()

                    name_el = await page.query_selector("h1, [class*='name']")
                    name = await name_el.inner_text() if name_el else ""

                    bio_el = await page.query_selector("[class*='bio'], [class*='headline']")
                    bio = await bio_el.inner_text() if bio_el else ""

                    lead = Lead(
                        full_name=name.strip(),
                        bio=bio.strip()[:300],
                        source_platforms=["about_me"],
                    )
                    lead.add_profile("about_me", url)

                    # Extract social links
                    social_links = await page.query_selector_all("a[href*='linkedin.com'], a[href*='twitter.com'], a[href*='github.com']")
                    for link in social_links:
                        href = await link.get_attribute("href") or ""
                        if "linkedin.com" in href:
                            lead.add_profile("linkedin", href)
                        elif "twitter.com" in href or "x.com" in href:
                            lead.add_profile("twitter", href)
                        elif "github.com" in href:
                            lead.add_profile("github", href)

                    if lead.full_name:
                        yield lead
            except Exception:
                continue
