"""USPTO Trademark Search scraper — finds trademark owners and attorneys.

Uses Playwright to scrape the USPTO TSDR (Trademark Status & Document Retrieval)
system and TESS (Trademark Electronic Search System) for trademark ownership data.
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

TESS_SEARCH = "https://tmsearch.uspto.gov/bin/gate.exe?f=searchss&state=4801:uf1bao.1.1"
TSDR_BASE = "https://tsdr.uspto.gov"


class TrademarkSearchScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "trademark_search"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.GOVERNMENT

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        # USPTO TESS is rate-sensitive; be very conservative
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
            async for lead in self._search_trademarks(query):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    async def _search_trademarks(self, query: str) -> AsyncIterator[Lead]:
        """Search USPTO TESS for trademarks matching the query."""
        try:
            async with get_page() as page:
                # Navigate to TESS search
                await page.goto(
                    TESS_SEARCH,
                    wait_until="domcontentloaded",
                    timeout=20000,
                )
                await asyncio.sleep(3)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("USPTO TESS CAPTCHA detected")
                    return

                # Find and fill search input
                search_input = await page.query_selector(
                    'input[name="p_s_PARA1"], input[name="p_s_ALL"], '
                    'input[type="text"][name*="search"], input[type="text"]'
                )
                if not search_input:
                    logger.warning("USPTO TESS: search input not found")
                    return

                await search_input.fill(query)
                await asyncio.sleep(1)

                # Submit the form
                submit_btn = await page.query_selector(
                    'input[type="submit"], button[type="submit"]'
                )
                if submit_btn:
                    await submit_btn.click()
                else:
                    await search_input.press("Enter")

                await asyncio.sleep(4)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("USPTO TESS CAPTCHA on results page")
                    return

                # Check for results
                if "no results" in html.lower() or "no tess records" in html.lower():
                    logger.debug(f"USPTO TESS: no results for '{query}'")
                    return

                # Parse results table
                rows = await page.query_selector_all(
                    "table tr, .result-row, [class*='trademark-result']"
                )

                for row in rows:
                    try:
                        cells = await row.query_selector_all("td")
                        if len(cells) < 2:
                            continue

                        serial_number = ""
                        reg_number = ""
                        mark_text = ""
                        owner_name = ""
                        status = ""
                        filing_date = ""

                        for cell in cells:
                            text = (await cell.inner_text()).strip()
                            if not text:
                                continue

                            # Serial number: 8 digits
                            if re.match(r"^\d{8}$", text) and not serial_number:
                                serial_number = text
                            # Registration number
                            elif re.match(r"^\d{7}$", text) and not reg_number:
                                reg_number = text
                            # Date pattern
                            elif re.match(r"\d{4}-\d{2}-\d{2}|\d{2}/\d{2}/\d{4}", text):
                                if not filing_date:
                                    filing_date = text
                            # Status keywords
                            elif any(s in text.lower() for s in [
                                "live", "dead", "registered", "pending", "abandoned",
                                "cancelled",
                            ]):
                                status = text

                        # Try to extract mark text and owner from links/text
                        link = await row.query_selector("a")
                        if link:
                            link_text = (await link.inner_text()).strip()
                            if link_text and not mark_text:
                                mark_text = link_text

                        # Extract all text from row for owner detection
                        full_text = (await row.inner_text()).strip()

                        # Try to find owner name from detail navigation
                        if serial_number:
                            async for lead in self._fetch_trademark_detail(
                                serial_number, mark_text, query
                            ):
                                yield lead
                            continue

                        # If no serial number, try to parse inline
                        if mark_text or full_text:
                            owner = self._extract_owner_from_text(full_text)
                            if owner:
                                lead = self._build_lead(
                                    owner, mark_text, serial_number,
                                    reg_number, status, filing_date, query,
                                )
                                if lead:
                                    yield lead

                    except Exception as e:
                        logger.debug(f"TESS row parse error: {e}")
                        continue

        except Exception as e:
            logger.warning(f"USPTO TESS scrape failed for '{query}': {e}")

    async def _fetch_trademark_detail(
        self, serial_number: str, mark_text: str, query: str
    ) -> AsyncIterator[Lead]:
        """Fetch detailed trademark info from TSDR."""
        try:
            async with get_page() as page:
                url = f"{TSDR_BASE}/documentviewer?caseId=sn{serial_number}"
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(3)

                html = await page.content()
                if detect_captcha(html):
                    return

                # Extract owner/applicant info
                owner_name = ""
                owner_address = ""
                attorney_name = ""
                filing_date = ""
                reg_number = ""
                status = ""
                goods_services = ""

                # Look for labeled fields
                labels = await page.query_selector_all(
                    "[class*='label'], th, dt, .field-label"
                )
                for label_el in labels:
                    try:
                        label_text = (await label_el.inner_text()).strip().lower()
                        # Find the corresponding value element
                        value_el = await label_el.evaluate_handle(
                            "el => el.nextElementSibling"
                        )
                        value_text = ""
                        if value_el:
                            value_text = (await value_el.inner_text()).strip()

                        if "owner" in label_text or "applicant" in label_text:
                            owner_name = value_text
                        elif "attorney" in label_text:
                            attorney_name = value_text
                        elif "filing date" in label_text:
                            filing_date = value_text
                        elif "registration" in label_text and "number" in label_text:
                            reg_number = value_text
                        elif "status" in label_text:
                            status = value_text
                        elif "goods" in label_text or "services" in label_text:
                            goods_services = value_text
                    except Exception:
                        continue

                # Fallback: regex extraction from full HTML
                if not owner_name:
                    owner_match = re.search(
                        r"(?:Owner|Applicant|Registrant)[\s:]+([A-Z][A-Za-z\s,\.]+?)(?:<|$|\n)",
                        html,
                    )
                    if owner_match:
                        owner_name = owner_match.group(1).strip()

                if not mark_text:
                    mark_match = re.search(
                        r"(?:Mark|Word Mark)[\s:]+([^\n<]+)",
                        html,
                    )
                    if mark_match:
                        mark_text = mark_match.group(1).strip()

                # Yield owner as lead
                if owner_name:
                    lead = self._build_lead(
                        owner_name, mark_text, serial_number,
                        reg_number, status, filing_date, query,
                    )
                    if lead:
                        if goods_services:
                            lead.signals["goods_services"] = goods_services[:300]
                        yield lead

                # Yield attorney as separate lead
                if attorney_name and len(attorney_name) > 2:
                    attorney_lead = Lead(
                        full_name=attorney_name,
                        title="Trademark Attorney",
                        company_name=owner_name if not self._is_person_name(owner_name) else "",
                        lead_type=LeadType.PERSON,
                        source_platforms=["trademark_search"],
                        tags=["trademark-attorney", "attorney"],
                    )

                    parts = attorney_name.split(None, 1)
                    if parts:
                        attorney_lead.first_name = parts[0]
                        attorney_lead.last_name = parts[1] if len(parts) > 1 else ""

                    attorney_lead.signals["trademark_serial"] = serial_number
                    attorney_lead.signals["trademark_mark"] = mark_text
                    attorney_lead.signals["trademark_owner"] = owner_name

                    if serial_number:
                        attorney_lead.add_profile(
                            "uspto_tsdr",
                            f"{TSDR_BASE}/documentviewer?caseId=sn{serial_number}",
                        )

                    attorney_lead.set_scraped_now()
                    yield attorney_lead

        except Exception as e:
            logger.debug(f"TSDR detail scrape failed for sn{serial_number}: {e}")

    def _build_lead(
        self,
        owner_name: str,
        mark_text: str,
        serial_number: str,
        reg_number: str,
        status: str,
        filing_date: str,
        query: str,
    ) -> Lead | None:
        """Build a Lead from trademark data."""
        if not owner_name or len(owner_name) < 2:
            return None

        is_person = self._is_person_name(owner_name)

        lead = Lead(
            full_name=owner_name,
            company_name="" if is_person else owner_name,
            lead_type=LeadType.PERSON if is_person else LeadType.COMPANY,
            source_platforms=["trademark_search"],
            tags=["trademark-owner"],
        )

        if is_person:
            parts = owner_name.split(None, 1)
            if parts:
                lead.first_name = parts[0]
                lead.last_name = parts[1] if len(parts) > 1 else ""

        if mark_text:
            lead.signals["trademark_mark"] = mark_text
        if serial_number:
            lead.signals["trademark_serial"] = serial_number
        if reg_number:
            lead.signals["trademark_registration"] = reg_number
        if status:
            lead.signals["trademark_status"] = status
            status_lower = status.lower()
            if "dead" in status_lower or "abandoned" in status_lower:
                lead.tags.append("trademark-dead")
            elif "live" in status_lower or "registered" in status_lower:
                lead.tags.append("trademark-live")
        if filing_date:
            lead.signals["filing_date"] = filing_date

        # Profile link
        if serial_number:
            lead.add_profile(
                "uspto_tsdr",
                f"{TSDR_BASE}/documentviewer?caseId=sn{serial_number}",
            )

        lead.set_scraped_now()
        return lead

    @staticmethod
    def _is_person_name(name: str) -> bool:
        """Heuristic: determine if name is a person vs. company."""
        corporate_markers = [
            " inc", " llc", " ltd", " corp", " co.", " company",
            " corporation", " limited", " plc", " gmbh", " ag",
            " sa", " srl", " bv", " nv",
        ]
        name_lower = name.lower()
        if any(marker in name_lower for marker in corporate_markers):
            return False
        # Person names: 2-4 words, no corporate markers
        words = name.split()
        return 2 <= len(words) <= 4

    @staticmethod
    def _extract_owner_from_text(text: str) -> str:
        """Try to extract owner name from raw result text."""
        patterns = [
            r"(?:Owner|Applicant|Registrant)[\s:]+([^\n]+)",
            r"(?:owned by|registered to|filed by)\s+(.+?)(?:\.|,|\n|$)",
        ]
        for pattern in patterns:
            match = re.search(pattern, text, re.IGNORECASE)
            if match:
                return match.group(1).strip()
        return ""
