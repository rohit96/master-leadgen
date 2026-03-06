"""NPI Registry scraper — finds healthcare providers by name/specialty."""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

NPI_API = "https://npiregistry.cms.hhs.gov/api/"


class NpiRegistryScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "npi_registry"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.HEALTHCARE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (20, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return "healthcare" in ctx.target_industries or any(
            kw in " ".join(ctx.keywords).lower()
            for kw in ["doctor", "physician", "nurse", "npi", "healthcare"]
        )

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        for keyword in ctx.keywords:
            parts = keyword.split(None, 1)
            params = {"version": "2.1", "limit": 50}
            if len(parts) >= 2:
                params["first_name"] = parts[0]
                params["last_name"] = parts[1]
            else:
                params["organization_name"] = keyword

            try:
                data = await fetch_json(NPI_API, params=params, rate_limiter=limiter)
                for result in data.get("results", []):
                    lead = self._parse_result(result)
                    if lead:
                        yield lead
            except Exception as e:
                logger.debug(f"NPI search failed: {e}")

    def _parse_result(self, result: dict) -> Lead | None:
        basic = result.get("basic", {})
        name = f"{basic.get('first_name', '')} {basic.get('last_name', '')}".strip()
        if not name:
            name = basic.get("organization_name", "")
        if not name:
            return None

        lead = Lead(
            full_name=name,
            first_name=basic.get("first_name", ""),
            last_name=basic.get("last_name", ""),
            title=basic.get("credential", ""),
            source_platforms=["npi_registry"],
            tags=["healthcare"],
        )

        lead.signals["npi_number"] = result.get("number", "")
        lead.signals["enumeration_type"] = result.get("enumeration_type", "")

        # Taxonomies (specialties)
        taxonomies = result.get("taxonomies", [])
        if taxonomies:
            lead.industry = taxonomies[0].get("desc", "")

        # Addresses
        addresses = result.get("addresses", [])
        if addresses:
            addr = addresses[0]
            lead.location = f"{addr.get('city', '')}, {addr.get('state', '')}"
            lead.state = addr.get("state", "")
            lead.city = addr.get("city", "")
            lead.phone = addr.get("telephone_number", "")

        return lead
