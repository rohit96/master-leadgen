"""Crunchbase scraper — finds startup founders, officers, and company data.

Uses the free Crunchbase search (public website) via Playwright.
For each company, visits its Crunchbase page and extracts people.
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

CB_BASE = "https://www.crunchbase.com"


class CrunchbaseScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "crunchbase"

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
            async for lead in self._scrape_company(company, ctx):
                yield lead

        for kw in ctx.keywords:
            if kw not in ctx.company_names:
                async for lead in self._search_and_scrape(kw, ctx):
                    yield lead

    async def _search_and_scrape(self, query: str, ctx: SearchContext) -> AsyncIterator[Lead]:
        """Search Crunchbase for a query and scrape results."""
        search_url = f"{CB_BASE}/textsearch?q={quote_plus(query)}"
        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(3)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("Crunchbase CAPTCHA detected")
                    return

                # Find org links
                links = await page.query_selector_all('a[href*="/organization/"]')
                org_slugs = set()
                for link in links[:10]:
                    href = await link.get_attribute("href") or ""
                    match = re.search(r"/organization/([^/?#]+)", href)
                    if match:
                        org_slugs.add(match.group(1))

                for slug in org_slugs:
                    async for lead in self._scrape_org_page(slug, query, page):
                        yield lead

        except Exception as e:
            logger.warning(f"Crunchbase search failed: {e}")

    async def _scrape_company(self, company: str, ctx: SearchContext) -> AsyncIterator[Lead]:
        """Try to find a company on Crunchbase and scrape its people."""
        slug = company.lower().replace(" ", "-").replace(".", "")
        slug = re.sub(r"[^a-z0-9-]", "", slug)

        try:
            async with get_page() as page:
                # Try direct slug
                url = f"{CB_BASE}/organization/{slug}"
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("Crunchbase CAPTCHA")
                    return

                if page.url != url and "/organization/" not in page.url:
                    # Slug didn't work, try search
                    async for lead in self._search_and_scrape(company, SearchContext()):
                        lead.company_name = company
                        yield lead
                    return

                async for lead in self._scrape_org_page(slug, company, page):
                    yield lead

        except Exception as e:
            logger.warning(f"Crunchbase scrape failed for {company}: {e}")

    async def _scrape_org_page(self, slug: str, company: str, page) -> AsyncIterator[Lead]:
        """Extract people from a Crunchbase organization page."""
        try:
            # Navigate to people section
            people_url = f"{CB_BASE}/organization/{slug}/people"
            await page.goto(people_url, wait_until="domcontentloaded", timeout=20000)
            await asyncio.sleep(2)

            html = await page.content()

            # Look for person links
            person_links = await page.query_selector_all('a[href*="/person/"]')

            seen_hrefs = set()
            for link in person_links:
                href = await link.get_attribute("href") or ""
                if href in seen_hrefs:
                    continue
                seen_hrefs.add(href)

                name = await link.inner_text()
                name = name.strip()
                if not name or len(name) < 2:
                    continue

                lead = Lead(
                    full_name=name,
                    company_name=company,
                    source_platforms=["crunchbase"],
                )
                lead.add_profile("crunchbase", f"{CB_BASE}{href}" if href.startswith("/") else href)

                parts = name.split(None, 1)
                if parts:
                    lead.first_name = parts[0]
                    lead.last_name = parts[1] if len(parts) > 1 else ""

                # Try to get their role from adjacent text
                parent = await link.evaluate_handle("el => el.closest('tr, li, div')")
                if parent:
                    parent_text = await parent.evaluate("el => el.innerText")
                    for role in ["founder", "co-founder", "ceo", "cto", "coo", "board", "advisor"]:
                        if role in parent_text.lower():
                            lead.tags.append(role)
                            if not lead.title:
                                lead.title = role.title()

                yield lead

            # Also try to extract from the overview
            if not person_links:
                async for lead in self._extract_from_overview(html, company, slug):
                    yield lead

        except Exception as e:
            logger.debug(f"People page scrape failed for {slug}: {e}")

    async def _extract_from_overview(self, html: str, company: str, slug: str) -> AsyncIterator[Lead]:
        """Fallback: extract founder names from overview text."""
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "lxml")
        text = soup.get_text(" ", strip=True)

        # Look for "Founded by <name>" patterns
        patterns = [
            r"[Ff]ounded by ([A-Z][a-z]+ [A-Z][a-z]+(?:\s+and\s+[A-Z][a-z]+ [A-Z][a-z]+)*)",
            r"[Ff]ounder[s]?:?\s*([A-Z][a-z]+ [A-Z][a-z]+)",
        ]
        for pattern in patterns:
            matches = re.findall(pattern, text)
            for match in matches:
                names = re.split(r"\s+and\s+|,\s*", match)
                for name in names:
                    name = name.strip()
                    if 2 <= len(name.split()) <= 4:
                        lead = Lead(
                            full_name=name,
                            company_name=company,
                            tags=["founder"],
                            title="Founder",
                            source_platforms=["crunchbase"],
                        )
                        lead.add_profile("crunchbase", f"{CB_BASE}/organization/{slug}")
                        yield lead
