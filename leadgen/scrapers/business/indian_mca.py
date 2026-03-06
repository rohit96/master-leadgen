"""India Ministry of Corporate Affairs scraper — company director lookup.

Scrapes mca.gov.in company/director search pages via Playwright.
The MCA portal requires browser rendering for its search forms.
Extracts company details, director names, and DIN numbers.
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

MCA_BASE = "https://www.mca.gov.in"
MCA_SEARCH = "https://www.mca.gov.in/mcafoportal/showCompanyMaster.do"


class IndianMcaScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "indian_mca"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.BUSINESS

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        # MCA is slow and rate-limited; be very conservative
        return (3, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = list(ctx.company_names)
        for kw in ctx.keywords:
            if kw not in queries:
                queries.append(kw)

        yielded = 0
        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break
            async for lead in self._search_company(query):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    async def _search_company(self, query: str) -> AsyncIterator[Lead]:
        """Search MCA portal for companies matching the query."""
        try:
            async with get_page() as page:
                # Navigate to the MCA company search page
                await page.goto(
                    MCA_SEARCH,
                    wait_until="domcontentloaded",
                    timeout=20000,
                )
                await asyncio.sleep(3)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("MCA CAPTCHA detected — aborting search")
                    return

                # Try to fill the company name search field
                search_input = await page.query_selector(
                    'input[name="companyName"], input[id*="companyName"], '
                    'input[placeholder*="company"], input[type="text"]'
                )
                if not search_input:
                    logger.warning("MCA: search input not found")
                    return

                await search_input.fill(query)
                await asyncio.sleep(1)

                # Click search button
                submit_btn = await page.query_selector(
                    'input[type="submit"], button[type="submit"], '
                    'button[id*="search"], input[value*="Search"]'
                )
                if submit_btn:
                    await submit_btn.click()
                    await asyncio.sleep(4)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("MCA CAPTCHA on results page")
                    return

                # Extract company results from table rows
                rows = await page.query_selector_all(
                    "table tbody tr, .result-row, [class*='company-result']"
                )

                for row in rows:
                    try:
                        cells = await row.query_selector_all("td")
                        if len(cells) < 2:
                            continue

                        cin_text = await cells[0].inner_text() if len(cells) > 0 else ""
                        company_name = await cells[1].inner_text() if len(cells) > 1 else ""
                        status = await cells[2].inner_text() if len(cells) > 2 else ""
                        reg_date = await cells[3].inner_text() if len(cells) > 3 else ""
                        state = await cells[4].inner_text() if len(cells) > 4 else ""

                        cin_text = cin_text.strip()
                        company_name = company_name.strip()

                        if not company_name or len(company_name) < 2:
                            continue

                        # Yield company-level lead
                        company_lead = Lead(
                            full_name=company_name,
                            company_name=company_name,
                            country="India",
                            state=state.strip() if state else "",
                            lead_type=LeadType.COMPANY,
                            source_platforms=["indian_mca"],
                            tags=["company-record", "india-company"],
                        )

                        if cin_text:
                            company_lead.signals["cin"] = cin_text
                        if status:
                            company_lead.signals["company_status"] = status.strip()
                            if "strike" in status.lower() or "dissolved" in status.lower():
                                company_lead.tags.append("dissolved")
                        if reg_date:
                            company_lead.signals["registration_date"] = reg_date.strip()

                        company_lead.set_scraped_now()
                        yield company_lead

                        # Try to navigate to the company detail page for directors
                        link_el = await row.query_selector("a[href]")
                        if link_el:
                            href = await link_el.get_attribute("href") or ""
                            if href:
                                async for director in self._scrape_directors(
                                    href, company_name, page
                                ):
                                    yield director

                    except Exception as e:
                        logger.debug(f"MCA row parse error: {e}")
                        continue

        except Exception as e:
            logger.warning(f"MCA scrape failed for '{query}': {e}")

    async def _scrape_directors(
        self, detail_url: str, company_name: str, parent_page
    ) -> AsyncIterator[Lead]:
        """Scrape the company detail page to extract director information."""
        try:
            async with get_page() as page:
                full_url = (
                    detail_url
                    if detail_url.startswith("http")
                    else f"{MCA_BASE}{detail_url}"
                )
                await page.goto(full_url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(3)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("MCA CAPTCHA on detail page")
                    return

                # Look for directors section
                director_rows = await page.query_selector_all(
                    "[class*='director'] tr, "
                    "[id*='director'] tr, "
                    "table tr"
                )

                for row in director_rows:
                    try:
                        cells = await row.query_selector_all("td")
                        if len(cells) < 2:
                            continue

                        din = ""
                        director_name = ""
                        designation = ""
                        appointment_date = ""

                        for i, cell in enumerate(cells):
                            text = (await cell.inner_text()).strip()
                            # DIN is typically 8-digit number
                            if re.match(r"^\d{7,8}$", text):
                                din = text
                            elif self._looks_like_name(text):
                                director_name = text
                            elif self._looks_like_designation(text):
                                designation = text
                            elif re.match(r"\d{2}[/-]\d{2}[/-]\d{4}", text):
                                appointment_date = text

                        if not director_name or len(director_name) < 2:
                            continue

                        # Skip corporate directors
                        if self._is_corporate_entity(director_name):
                            continue

                        lead = Lead(
                            full_name=self._normalize_name(director_name),
                            title=designation or "Director",
                            company_name=company_name,
                            country="India",
                            lead_type=LeadType.PERSON,
                            source_platforms=["indian_mca"],
                            tags=["director", "india-company"],
                        )

                        parts = lead.full_name.split(None, 1)
                        if parts:
                            lead.first_name = parts[0]
                            lead.last_name = parts[1] if len(parts) > 1 else ""

                        if din:
                            lead.signals["din"] = din
                            lead.add_profile(
                                "mca",
                                f"https://www.mca.gov.in/mcafoportal/showDirectorMaster.do?DIN={din}",
                                din,
                            )

                        if appointment_date:
                            lead.signals["appointment_date"] = appointment_date

                        # Tag based on designation
                        designation_lower = (designation or "").lower()
                        for role in [
                            "managing director", "whole-time director",
                            "additional director", "independent director",
                            "nominee director", "chairman", "ceo", "cfo",
                            "company secretary",
                        ]:
                            if role in designation_lower:
                                lead.tags.append(role.replace(" ", "-"))

                        lead.set_scraped_now()
                        yield lead

                    except Exception as e:
                        logger.debug(f"MCA director parse error: {e}")
                        continue

        except Exception as e:
            logger.debug(f"MCA director scrape failed for {company_name}: {e}")

    @staticmethod
    def _normalize_name(name: str) -> str:
        """Normalize Indian registry names (often ALL CAPS)."""
        name = name.strip()
        if name == name.upper():
            name = name.title()
        # Handle 'SURNAME, Firstname' format
        if "," in name:
            parts = name.split(",", 1)
            surname = parts[0].strip()
            given = parts[1].strip()
            if given:
                name = f"{given} {surname}"
        return name

    @staticmethod
    def _looks_like_name(text: str) -> bool:
        """Heuristic to detect if a cell value looks like a person name."""
        if not text or len(text) < 3:
            return False
        # Names are typically alphabetic with spaces
        cleaned = text.replace(".", "").replace("-", "").replace(" ", "")
        if not cleaned.isalpha():
            return False
        words = text.split()
        return 2 <= len(words) <= 5

    @staticmethod
    def _looks_like_designation(text: str) -> bool:
        """Heuristic to detect if a cell value is a designation/title."""
        designations = [
            "director", "managing", "whole-time", "additional",
            "independent", "nominee", "chairman", "secretary",
            "ceo", "cfo", "cto",
        ]
        return any(d in text.lower() for d in designations)

    @staticmethod
    def _is_corporate_entity(name: str) -> bool:
        """Detect corporate entities acting as directors."""
        markers = [
            " ltd", " llc", " inc", " plc", " pvt", " private",
            " limited", " corporation", " company", " llp",
            " nominees", " trustees", " services",
        ]
        name_lower = name.lower()
        return any(marker in name_lower for marker in markers)
