"""SEC EDGAR scraper — finds company officers from public filings.

Uses the free EDGAR Full-Text Search API (EFTS) and company search.
No API key needed. Rate limit: 10 requests/second.
"""
from __future__ import annotations

import logging
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

EDGAR_SEARCH_API = "https://efts.sec.gov/LATEST/search-index?q="
EDGAR_COMPANY_API = "https://efts.sec.gov/LATEST/search-index"
EDGAR_SUBMISSIONS = "https://data.sec.gov/submissions"
EDGAR_COMPANY_TICKERS = "https://www.sec.gov/files/company_tickers.json"


class SECEdgarScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "sec_edgar"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.BUSINESS

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (8, 1.0)  # SEC allows 10/sec, keep margin

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        headers = {
            "User-Agent": "LeadGenEngine contact@example.com",
            "Accept": "application/json",
        }

        for company in ctx.company_names:
            async for lead in self._search_company(company, headers, limiter):
                yield lead

    async def _search_company(
        self, company: str, headers: dict, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search EDGAR for a company and extract officer data."""
        # Use the full-text search to find the company
        try:
            data = await fetch_json(
                "https://efts.sec.gov/LATEST/search-index",
                params={
                    "q": f'"{company}"',
                    "dateRange": "custom",
                    "startdt": "2015-01-01",
                    "forms": "10-K,10-Q,8-K,DEF 14A",
                },
                headers=headers,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception:
            # Fallback: try company search endpoint
            try:
                data = await fetch_json(
                    f"https://efts.sec.gov/LATEST/search-index?q=%22{company}%22&forms=10-K",
                    headers=headers,
                    rate_limiter=limiter,
                    rotate_ua=False,
                )
            except Exception as e:
                logger.debug(f"EDGAR search failed for {company}: {e}")
                return

        hits = data.get("hits", {}).get("hits", [])
        if not hits:
            return

        # Get CIK from first hit
        cik = None
        for hit in hits[:3]:
            source = hit.get("_source", {})
            entity_name = source.get("entity_name", "").lower()
            if company.lower() in entity_name or entity_name in company.lower():
                file_num = source.get("file_num", "")
                cik_match = re.search(r"(\d{10})", source.get("file_path", ""))
                if cik_match:
                    cik = cik_match.group(1)
                    break

        if not cik:
            return

        # Fetch company submissions (contains officer data)
        try:
            sub_data = await fetch_json(
                f"{EDGAR_SUBMISSIONS}/CIK{cik}.json",
                headers=headers,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.debug(f"EDGAR submissions failed for CIK {cik}: {e}")
            return

        # Extract officer info from filings metadata
        company_name = sub_data.get("name", company)
        sic_desc = sub_data.get("sicDescription", "")

        # Officers are sometimes in the formerNames or in filing data
        # The main source is the DEF 14A proxy statement
        officers = sub_data.get("officers", [])
        if not officers:
            # Try to extract from other metadata
            addresses = sub_data.get("addresses", {})
            mailing = addresses.get("mailing", {})

            # At minimum, create a company-level lead
            lead = Lead(
                company_name=company_name,
                industry=sic_desc,
                source_platforms=["sec_edgar"],
            )

            if mailing:
                parts = [
                    mailing.get("street1", ""),
                    mailing.get("city", ""),
                    mailing.get("stateOrCountry", ""),
                    mailing.get("zipCode", ""),
                ]
                lead.location = ", ".join(p for p in parts if p)

            lead.signals["sec_cik"] = cik
            lead.signals["sec_sic"] = sub_data.get("sic", "")

            # Check former names (signal of pivots/shutdowns)
            former = sub_data.get("formerNames", [])
            if former:
                lead.signals["former_names"] = [f.get("name", "") for f in former[:5]]

            yield lead
            return

        # If officers are available (some filings include them)
        for officer in officers:
            name = officer.get("name", "")
            title = officer.get("title", "")

            if not name:
                continue

            lead = Lead(
                full_name=name,
                title=title,
                company_name=company_name,
                industry=sic_desc,
                source_platforms=["sec_edgar"],
            )

            parts = name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

            lead.signals["sec_cik"] = cik

            title_lower = title.lower()
            for tag in ["founder", "ceo", "cto", "cfo", "coo", "director", "president"]:
                if tag in title_lower:
                    lead.tags.append(tag)

            yield lead
