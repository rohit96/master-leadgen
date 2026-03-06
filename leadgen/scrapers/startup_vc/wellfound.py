"""Wellfound (AngelList) scraper — startup people directory.

Scrapes the public Wellfound company profiles to find founders and team.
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


class WellfoundScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "wellfound"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.STARTUP_VC

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        for company in ctx.company_names:
            async for lead in self._scrape_company(company):
                yield lead

    async def _scrape_company(self, company: str) -> AsyncIterator[Lead]:
        slug = company.lower().replace(" ", "-")
        slug = re.sub(r"[^a-z0-9-]", "", slug)
        url = f"https://wellfound.com/company/{slug}/people"

        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("Wellfound CAPTCHA")
                    return

                if "404" in (await page.title()) or "not found" in html.lower()[:500]:
                    # Try search instead
                    async for lead in self._search_wellfound(company, page):
                        yield lead
                    return

                # Extract people cards
                people = await page.query_selector_all('[class*="person"], [class*="team-member"], [data-test="team-member"]')
                if not people:
                    # Broader search
                    people = await page.query_selector_all("a[href*='/u/']")

                for person in people:
                    try:
                        name_el = await person.query_selector("h3, h4, [class*='name']")
                        name = await name_el.inner_text() if name_el else ""
                        name = name.strip()

                        role_el = await person.query_selector("[class*='role'], [class*='title'], p")
                        role = await role_el.inner_text() if role_el else ""

                        link_el = await person.query_selector("a[href*='/u/']")
                        profile_url = ""
                        if link_el:
                            profile_url = await link_el.get_attribute("href") or ""

                        if not name:
                            if link_el:
                                name = await link_el.inner_text()
                                name = name.strip()

                        if not name or len(name) < 2:
                            continue

                        lead = Lead(
                            full_name=name,
                            title=role.strip()[:100] if role else "",
                            company_name=company,
                            source_platforms=["wellfound"],
                        )

                        if profile_url:
                            full_url = f"https://wellfound.com{profile_url}" if profile_url.startswith("/") else profile_url
                            lead.add_profile("wellfound", full_url)

                        parts = name.split(None, 1)
                        lead.first_name = parts[0] if parts else ""
                        lead.last_name = parts[1] if len(parts) > 1 else ""

                        for tag in ["founder", "co-founder", "ceo", "cto", "coo"]:
                            if tag in (role or "").lower():
                                lead.tags.append(tag)

                        yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.warning(f"Wellfound scrape failed for {company}: {e}")

    async def _search_wellfound(self, query: str, page) -> AsyncIterator[Lead]:
        try:
            search_url = f"https://wellfound.com/search?q={quote_plus(query)}"
            await page.goto(search_url, wait_until="domcontentloaded", timeout=15000)
            await asyncio.sleep(2)

            company_links = await page.query_selector_all('a[href*="/company/"]')
            for link in company_links[:3]:
                href = await link.get_attribute("href") or ""
                match = re.search(r"/company/([^/?]+)", href)
                if match:
                    slug = match.group(1)
                    async for lead in self._scrape_company(query):
                        yield lead
                    break
        except Exception as e:
            logger.debug(f"Wellfound search failed: {e}")
