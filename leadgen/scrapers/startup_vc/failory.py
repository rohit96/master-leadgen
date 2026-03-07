"""Failory scraper — database of failed startups and their founders.

Failory.com has a 'startup cemetery' and interviews with founders
of failed startups — great for finding dead startup leads.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.net.captcha_detector import detect_captcha
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)


class FailoryScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "failory"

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
        # Scrape the cemetery
        async for lead in self._scrape_cemetery(ctx):
            yield lead

        # Scrape interviews
        async for lead in self._scrape_interviews(ctx):
            yield lead

    async def _scrape_cemetery(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        """Scrape Failory's startup cemetery."""
        url = "https://www.failory.com/cemetery"
        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(3)

                html = await page.content()
                if detect_captcha(html):
                    return

                # Find startup cards
                cards = await page.query_selector_all('[class*="cemetery"] a, .startup-card, [class*="startup"]')
                if not cards:
                    cards = await page.query_selector_all("a[href*='/cemetery/']")

                for card in cards[:50]:
                    try:
                        text = await card.inner_text()
                        href = await card.get_attribute("href") or ""

                        # Check if this matches any of our target companies
                        matched_company = None
                        for company in ctx.company_names:
                            if company.lower() in text.lower():
                                matched_company = company
                                break

                        if not matched_company and ctx.company_names:
                            continue

                        company_name = matched_company or text.split("\n")[0].strip()

                        # Extract founder name from text
                        founder_match = re.search(
                            r"(?:founder|ceo|by)[:\s]+([A-Z][a-z]+ [A-Z][a-z]+)", text, re.I
                        )

                        lead = Lead(
                            company_name=company_name,
                            tags=["dead-startup", "founder"],
                            source_platforms=["failory"],
                        )

                        if founder_match:
                            lead.full_name = founder_match.group(1)
                            parts = lead.full_name.split(None, 1)
                            lead.first_name = parts[0]
                            lead.last_name = parts[1] if len(parts) > 1 else ""
                            lead.title = "Founder"

                        if href:
                            full_url = f"https://www.failory.com{href}" if href.startswith("/") else href
                            lead.add_profile("failory", full_url)

                        lead.signals["company_status"] = "shut_down"
                        yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.warning(f"Failory cemetery scrape failed: {e}")

    async def _scrape_interviews(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        """Scrape Failory interview pages."""
        url = "https://www.failory.com/interviews"
        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(2)

                links = await page.query_selector_all("a[href*='/interview/']")

                for link in links[:30]:
                    try:
                        text = await link.inner_text()
                        href = await link.get_attribute("href") or ""

                        matched = False
                        for company in ctx.company_names:
                            if company.lower() in text.lower():
                                matched = True
                                break

                        if not matched and ctx.company_names:
                            continue

                        lead = Lead(
                            bio=text.strip()[:500],
                            tags=["dead-startup", "founder", "interview"],
                            source_platforms=["failory"],
                        )

                        if href:
                            full_url = f"https://www.failory.com{href}" if href.startswith("/") else href
                            lead.add_profile("failory", full_url)

                        # Try to extract name
                        name_match = re.search(r"(?:with|by)\s+([A-Z][a-z]+ [A-Z][a-z]+)", text, re.I)
                        if name_match:
                            lead.full_name = name_match.group(1)
                            lead.title = "Founder"

                        if lead.full_name or lead.profiles:
                            yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.debug(f"Failory interviews scrape failed: {e}")
