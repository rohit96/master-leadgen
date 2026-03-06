"""Australian Business Number (ABN) Lookup scraper — free API.

Uses the ABR (Australian Business Register) public API at abr.business.gov.au
to search businesses by ABN or name and extract business details.
Free API — requires a GUID key (register at abr.business.gov.au).
"""
from __future__ import annotations

import logging
import os
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

ABR_API = "https://abr.business.gov.au/json"


class AbnLookupScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "abn_lookup"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.BUSINESS

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def required_env_vars(self) -> list[str]:
        return ["ABR_GUID"]

    @property
    def rate_limit(self) -> tuple[int, float]:
        # ABR is generous but be respectful
        return (20, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        guid = os.getenv("ABR_GUID", "")
        limiter = RateLimiter(*self.rate_limit)

        queries = list(ctx.company_names)
        for kw in ctx.keywords:
            if kw not in queries:
                queries.append(kw)

        yielded = 0
        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break

            # If the query looks like an ABN (11 digits), do ABN lookup
            abn_clean = query.replace(" ", "")
            if abn_clean.isdigit() and len(abn_clean) == 11:
                async for lead in self._lookup_by_abn(abn_clean, guid, limiter):
                    yield lead
                    yielded += 1
                    if yielded >= ctx.max_leads_per_scraper:
                        break
            else:
                async for lead in self._search_by_name(query, guid, limiter):
                    yield lead
                    yielded += 1
                    if yielded >= ctx.max_leads_per_scraper:
                        break

    async def _lookup_by_abn(
        self, abn: str, guid: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Look up a specific ABN."""
        try:
            data = await fetch_json(
                f"{ABR_API}/AbnDetails.aspx",
                params={
                    "abn": abn,
                    "callback": "",
                    "guid": guid,
                },
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.warning(f"ABN lookup failed for '{abn}': {e}")
            return

        if not data or data.get("Message"):
            logger.debug(f"ABN lookup: no result for '{abn}'")
            return

        lead = self._parse_abn_result(data)
        if lead:
            yield lead

    async def _search_by_name(
        self, name: str, guid: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search businesses by name."""
        try:
            data = await fetch_json(
                f"{ABR_API}/MatchingNames.aspx",
                params={
                    "name": name,
                    "maxResults": 20,
                    "callback": "",
                    "guid": guid,
                },
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.warning(f"ABN name search failed for '{name}': {e}")
            return

        if not data:
            return

        # The API returns a list of matching names
        names_list = data.get("Names", [])
        if not names_list:
            logger.debug(f"ABN search: no results for '{name}'")
            return

        for entry in names_list:
            abn = entry.get("Abn", "")
            if not abn:
                continue

            # Fetch full details for each ABN
            async for lead in self._lookup_by_abn(abn, guid, limiter):
                yield lead

    def _parse_abn_result(self, data: dict) -> Lead | None:
        """Parse a single ABN detail response into a Lead."""
        abn = data.get("Abn", "")
        abn_status = data.get("AbnStatus", "")
        entity_name = data.get("EntityName", "")
        entity_type = data.get("EntityTypeName", "")
        entity_type_code = data.get("EntityTypeCode", "")

        # Business names (trading names)
        business_names = data.get("BusinessName", [])
        trading_name = ""
        if business_names and isinstance(business_names, list):
            for bn in business_names:
                if isinstance(bn, str):
                    trading_name = bn
                    break
                elif isinstance(bn, dict):
                    trading_name = bn.get("Name", "")
                    if trading_name:
                        break

        # State and postcode
        state = data.get("AddressState", "")
        postcode = data.get("AddressPostcode", "")
        location_parts = [p for p in [state, postcode] if p]
        location = ", ".join(location_parts) if location_parts else ""

        # GST registration
        gst = data.get("Gst", "")

        if not entity_name and not trading_name:
            return None

        display_name = entity_name or trading_name

        # Determine lead type: individuals vs companies
        individual_types = ["IND", "STR"]
        is_individual = entity_type_code in individual_types

        lead = Lead(
            full_name=display_name,
            company_name=trading_name or entity_name,
            location=location,
            state=state,
            country="Australia",
            lead_type=LeadType.PERSON if is_individual else LeadType.COMPANY,
            source_platforms=["abn_lookup"],
            tags=["business-record", "australia-business"],
        )

        if is_individual:
            # Parse name parts for individuals
            parts = display_name.split(None, 1)
            if parts:
                lead.first_name = parts[0]
                lead.last_name = parts[1] if len(parts) > 1 else ""
            lead.tags.append("sole-trader" if entity_type_code == "IND" else "individual")

        # Signals
        lead.signals["abn"] = abn
        lead.signals["abn_status"] = abn_status
        lead.signals["entity_type"] = entity_type

        if trading_name and trading_name != entity_name:
            lead.signals["trading_name"] = trading_name

        if gst:
            lead.signals["gst_registered"] = gst

        if abn_status.lower() == "cancelled":
            lead.tags.append("cancelled")
        elif abn_status.lower() == "active":
            lead.tags.append("active")

        # Profile link to ABN Lookup
        lead.add_profile(
            "abn_lookup",
            f"https://abr.business.gov.au/ABN/View?abn={abn}",
            abn,
        )

        lead.set_scraped_now()
        return lead
