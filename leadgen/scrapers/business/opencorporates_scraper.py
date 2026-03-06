"""OpenCorporates scraper — global company registry data.

Free API: 50 requests/day. No API key needed for basic searches.
Covers 200+ jurisdictions worldwide.
"""
from __future__ import annotations

import logging
import os
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

OC_API = "https://api.opencorporates.com/v0.4"


class OpenCorporatesScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "opencorporates"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.BUSINESS

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (2, 60.0)  # Conservative for free tier

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        api_key = os.getenv("OPENCORPORATES_API_KEY", "")
        limiter = RateLimiter(*self.rate_limit)

        for company in ctx.company_names:
            async for lead in self._search_company(company, api_key, limiter):
                yield lead

    async def _search_company(
        self, company: str, api_key: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search OpenCorporates for a company and extract officers."""
        params: dict = {"q": company, "per_page": 5}
        if api_key:
            params["api_token"] = api_key

        try:
            data = await fetch_json(
                f"{OC_API}/companies/search",
                params=params,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.debug(f"OpenCorporates search failed for {company}: {e}")
            return

        companies = data.get("results", {}).get("companies", [])

        for co in companies[:3]:
            co_data = co.get("company", {})
            co_name = co_data.get("name", "")
            jurisdiction = co_data.get("jurisdiction_code", "")
            company_number = co_data.get("company_number", "")
            status = co_data.get("current_status", "") or ""
            incorporation_date = co_data.get("incorporation_date", "")
            dissolution_date = co_data.get("dissolution_date", "")

            # Try to get officers
            officers_url = co_data.get("officers", {}).get("url", "")
            if not officers_url:
                # Build URL from company data
                oc_url = co_data.get("opencorporates_url", "")
                if oc_url:
                    officers_url = f"{oc_url.replace('https://opencorporates.com', OC_API)}/officers"

            if officers_url:
                async for lead in self._fetch_officers(
                    officers_url, co_name, jurisdiction, status,
                    dissolution_date, api_key, limiter
                ):
                    yield lead
            else:
                # Return company-level lead
                lead = Lead(
                    company_name=co_name,
                    source_platforms=["opencorporates"],
                )

                if "dissolv" in status.lower() or "inactive" in status.lower():
                    lead.tags.append("dead-startup")
                    lead.signals["company_status"] = "dissolved"
                if dissolution_date:
                    lead.signals["dissolution_date"] = dissolution_date
                if incorporation_date:
                    lead.signals["incorporation_date"] = incorporation_date

                lead.signals["jurisdiction"] = jurisdiction
                lead.signals["company_number"] = company_number
                lead.signals["registry_status"] = status

                yield lead

    async def _fetch_officers(
        self, url: str, company_name: str, jurisdiction: str,
        company_status: str, dissolution_date: str,
        api_key: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Fetch officer data for a company."""
        params: dict = {"per_page": 20}
        if api_key:
            params["api_token"] = api_key

        try:
            data = await fetch_json(
                url,
                params=params,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.debug(f"OpenCorporates officers fetch failed: {e}")
            return

        officers = data.get("results", {}).get("officers", [])

        for officer_wrapper in officers:
            officer = officer_wrapper.get("officer", {})
            name = officer.get("name", "")
            position = officer.get("position", "") or ""

            if not name or len(name) < 3:
                continue

            # OpenCorporates names are often UPPERCASE
            if name.isupper():
                name = name.title()

            lead = Lead(
                full_name=name,
                title=position.title() if position else "",
                company_name=company_name,
                source_platforms=["opencorporates"],
            )

            parts = name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

            # Company status tags
            if "dissolv" in company_status.lower() or "inactive" in company_status.lower():
                lead.tags.append("dead-startup")
                lead.signals["company_status"] = "dissolved"
            if dissolution_date:
                lead.signals["dissolution_date"] = dissolution_date

            lead.signals["jurisdiction"] = jurisdiction
            lead.signals["officer_position"] = position

            # Tags from position
            pos_lower = position.lower()
            for tag in ["director", "secretary", "president", "treasurer", "officer"]:
                if tag in pos_lower:
                    lead.tags.append(tag)

            yield lead
