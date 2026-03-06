"""AngelList / Wellfound investor profile scraper.

Uses Playwright to browse the AngelList (now Wellfound) public investor
directory. Extracts investor names, portfolio companies, LinkedIn URLs,
and investment focus areas.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.browser import get_page
from leadgen.net.captcha_detector import detect_captcha
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

AL_BASE = "https://wellfound.com"


class AngelListInvestorsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "angellist_investors"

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

    # ------------------------------------------------------------------
    # Main entry
    # ------------------------------------------------------------------

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = list(ctx.company_names)
        for kw in ctx.keywords:
            if kw not in queries:
                queries.append(kw)

        yielded = 0
        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break
            async for lead in self._search_investors(query, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    # ------------------------------------------------------------------
    # Investor search
    # ------------------------------------------------------------------

    async def _search_investors(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search for investors related to a company/keyword on Wellfound."""
        # Strategy 1: Search the company page for investors section
        slug = query.lower().replace(" ", "-")
        slug = re.sub(r"[^a-z0-9-]", "", slug)

        # Try company funding page which lists investors
        funding_url = f"{AL_BASE}/company/{slug}/funding"
        async for lead in self._scrape_funding_page(funding_url, query, ctx):
            yield lead

        # Strategy 2: Search for investors via Wellfound search
        search_url = f"{AL_BASE}/search?q={quote_plus(query)}&type=people"
        async for lead in self._scrape_people_search(search_url, query, ctx):
            yield lead

        # Strategy 3: Google dork for AngelList/Wellfound investor pages
        async for lead in self._google_dork_investors(query, ctx):
            yield lead

    # ------------------------------------------------------------------
    # Funding page (company investors)
    # ------------------------------------------------------------------

    async def _scrape_funding_page(
        self, url: str, company: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Scrape a company's funding page for investor names."""
        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("Wellfound funding page CAPTCHA")
                    return

                title = await page.title()
                if "404" in title or "not found" in title.lower():
                    return

                # Find investor cards/links
                investor_cards = await page.query_selector_all(
                    '[class*="investor"], [class*="backer"], '
                    'a[href*="/u/"], a[href*="/p/"]'
                )

                seen_names: set[str] = set()
                for card in investor_cards:
                    try:
                        name_el = await card.query_selector(
                            'h3, h4, [class*="name"], [class*="Name"], strong'
                        )
                        name = ""
                        if name_el:
                            name = (await name_el.inner_text()).strip()
                        if not name:
                            name = (await card.inner_text()).strip()
                            # Only take the first line (name part)
                            name = name.split("\n")[0].strip()

                        if not name or name in seen_names or len(name) < 2:
                            continue
                        # Skip if it looks like a company/fund name (too many words)
                        if len(name.split()) > 5:
                            continue
                        seen_names.add(name)

                        lead = Lead(
                            full_name=name,
                            company_name=company,
                            source_platforms=["angellist"],
                            tags=["investor"],
                        )

                        parts = name.split(None, 1)
                        lead.first_name = parts[0] if parts else ""
                        lead.last_name = parts[1] if len(parts) > 1 else ""

                        # Profile URL
                        href = await card.get_attribute("href")
                        if href:
                            full_url = f"{AL_BASE}{href}" if href.startswith("/") else href
                            lead.add_profile("wellfound", full_url)

                        # Check for role info
                        role_el = await card.query_selector(
                            '[class*="role"], [class*="title"], small, span'
                        )
                        if role_el:
                            role = (await role_el.inner_text()).strip()
                            lead.title = role[:100]
                            role_lower = role.lower()
                            for tag in ["angel", "partner", "managing director",
                                        "principal", "venture", "board"]:
                                if tag in role_lower:
                                    lead.tags.append(tag)

                        lead.signals["invested_in"] = company
                        lead.set_scraped_now()
                        yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.debug(f"Wellfound funding page failed for {url}: {e}")

    # ------------------------------------------------------------------
    # People search
    # ------------------------------------------------------------------

    async def _scrape_people_search(
        self, url: str, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search Wellfound people for investors related to query."""
        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    return

                # Find people cards
                people_links = await page.query_selector_all(
                    'a[href*="/u/"], [class*="person"], [class*="result"] a'
                )

                seen_names: set[str] = set()
                for link in people_links[:20]:
                    try:
                        href = await link.get_attribute("href") or ""
                        name = (await link.inner_text()).strip()
                        name = name.split("\n")[0].strip()

                        if not name or name in seen_names or len(name) < 2 or len(name.split()) > 5:
                            continue
                        seen_names.add(name)

                        lead = Lead(
                            full_name=name,
                            source_platforms=["angellist"],
                        )

                        parts = name.split(None, 1)
                        lead.first_name = parts[0] if parts else ""
                        lead.last_name = parts[1] if len(parts) > 1 else ""

                        if href:
                            full_url = f"{AL_BASE}{href}" if href.startswith("/") else href
                            lead.add_profile("wellfound", full_url)

                        # Try to determine role from surrounding text
                        parent = await link.evaluate_handle("el => el.closest('div, li, tr')")
                        if parent:
                            parent_text = await parent.evaluate("el => el.innerText")
                            text_lower = parent_text.lower()
                            for tag in ["investor", "angel", "founder", "partner",
                                        "ceo", "cto", "advisor"]:
                                if tag in text_lower:
                                    lead.tags.append(tag)
                                    if not lead.title:
                                        lead.title = tag.title()

                        if not lead.tags:
                            lead.tags.append("investor")

                        lead.set_scraped_now()
                        yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.debug(f"Wellfound people search failed: {e}")

    # ------------------------------------------------------------------
    # Google dorking
    # ------------------------------------------------------------------

    async def _google_dork_investors(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Use Google to find AngelList investor profiles related to query."""
        dork = f'site:wellfound.com/u/ OR site:angel.co/u/ "{query}" investor'
        search_url = f"https://www.google.com/search?q={quote_plus(dork)}&num=10"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    return

                # Find result links
                results = await page.query_selector_all("div.g a, a[href*='wellfound.com/u/']")

                for result in results[:10]:
                    try:
                        href = await result.get_attribute("href") or ""
                        if "wellfound.com/u/" not in href and "angel.co/u/" not in href:
                            continue

                        result_text = await result.inner_text()
                        # Parse name from search result title
                        # Format: "Name - Title | AngelList"
                        clean = re.sub(r"\s*[\|–\-]\s*(AngelList|Wellfound).*$", "", result_text, flags=re.I)
                        parts = re.split(r"\s*[\|–\-]\s*", clean)

                        name = parts[0].strip() if parts else ""
                        title = parts[1].strip() if len(parts) > 1 else ""

                        if not name or len(name) < 2 or len(name.split()) > 5:
                            continue

                        lead = Lead(
                            full_name=name,
                            title=title[:100],
                            source_platforms=["angellist"],
                            tags=["investor"],
                        )

                        name_parts = name.split(None, 1)
                        lead.first_name = name_parts[0] if name_parts else ""
                        lead.last_name = name_parts[1] if len(name_parts) > 1 else ""

                        lead.add_profile("wellfound", href)

                        # Tag based on role
                        for tag in ["investor", "angel", "partner", "founder", "advisor"]:
                            if tag in (title or "").lower():
                                if tag not in lead.tags:
                                    lead.tags.append(tag)

                        lead.signals["search_query"] = query
                        lead.set_scraped_now()
                        yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.debug(f"Google dork for AngelList investors failed: {e}")
