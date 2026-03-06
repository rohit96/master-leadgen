"""GLEIF (Global Legal Entity Identifier Foundation) scraper — free API.

Uses the GLEIF API (api.gleif.org) to search for legal entities by name
and extract registration details, LEI codes, and entity relationships.
No API key required.
"""
from __future__ import annotations

import logging
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

GLEIF_API = "https://api.gleif.org/api/v1"


class GleifScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "gleif"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.BUSINESS

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # GLEIF API is generous for public queries
        return (30, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        queries = list(ctx.company_names)
        for kw in ctx.keywords:
            if kw not in queries:
                queries.append(kw)

        yielded = 0
        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break
            async for lead in self._search_entities(query, limiter, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    async def _search_entities(
        self, query: str, limiter: RateLimiter, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search GLEIF for legal entities matching the query."""
        params: dict = {
            "filter[entity.legalName]": query,
            "page[size]": 50,
            "page[number]": 1,
        }

        # Add country filter if locations are specified
        country_code = self._resolve_country_code(ctx)
        if country_code:
            params["filter[entity.legalAddress.country]"] = country_code

        try:
            data = await fetch_json(
                f"{GLEIF_API}/lei-records",
                params=params,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.warning(f"GLEIF search failed for '{query}': {e}")
            return

        records = data.get("data", [])
        if not records:
            # Try fuzzy search as fallback
            try:
                data = await fetch_json(
                    f"{GLEIF_API}/fuzzycompletions",
                    params={"field": "entity.legalName", "q": query},
                    rate_limiter=limiter,
                    rotate_ua=False,
                )
                completions = data.get("data", [])
                if completions:
                    # Re-search with the top fuzzy match
                    top_match = completions[0].get("attributes", {}).get("value", "")
                    if top_match and top_match.lower() != query.lower():
                        params["filter[entity.legalName]"] = top_match
                        data = await fetch_json(
                            f"{GLEIF_API}/lei-records",
                            params=params,
                            rate_limiter=limiter,
                            rotate_ua=False,
                        )
                        records = data.get("data", [])
            except Exception:
                pass

        if not records:
            logger.debug(f"GLEIF: no results for '{query}'")
            return

        for record in records:
            lead = self._parse_lei_record(record)
            if lead:
                yield lead

    def _parse_lei_record(self, record: dict) -> Lead | None:
        """Parse a single LEI record into a Lead."""
        attributes = record.get("attributes", {})
        lei = attributes.get("lei", "")

        entity = attributes.get("entity", {})
        legal_name = entity.get("legalName", {}).get("name", "")
        legal_name_lang = entity.get("legalName", {}).get("language", "")

        # Other names (trading names)
        other_names = entity.get("otherNames", [])
        trading_name = ""
        if other_names:
            for on in other_names:
                if isinstance(on, dict):
                    trading_name = on.get("name", "")
                    if trading_name:
                        break

        # Legal address
        legal_address = entity.get("legalAddress", {})
        address_lines = legal_address.get("addressLines", [])
        city = legal_address.get("city", "")
        region = legal_address.get("region", "")
        country_code = legal_address.get("country", "")
        postal_code = legal_address.get("postalCode", "")

        address_parts = []
        if address_lines:
            address_parts.extend(address_lines)
        for part in [city, region, postal_code, country_code]:
            if part:
                address_parts.append(part)
        location = ", ".join(address_parts) if address_parts else ""

        # Entity status
        entity_status = entity.get("status", "")
        entity_category = entity.get("category", "")
        legal_form = entity.get("legalForm", {}).get("id", "")
        entity_creation_date = entity.get("creationDate", "")

        # Registration
        registration = attributes.get("registration", {})
        reg_status = registration.get("status", "")
        initial_reg_date = registration.get("initialRegistrationDate", "")
        last_update = registration.get("lastUpdateDate", "")
        next_renewal = registration.get("nextRenewalDate", "")
        managing_lou = registration.get("managingLou", "")

        if not legal_name:
            return None

        country = self._code_to_country(country_code)

        lead = Lead(
            full_name=legal_name,
            company_name=legal_name,
            location=location,
            city=city,
            state=region,
            country=country,
            lead_type=LeadType.COMPANY,
            source_platforms=["gleif"],
            tags=["lei-record", "legal-entity"],
        )

        # Signals
        lead.signals["lei"] = lei
        lead.signals["entity_status"] = entity_status
        lead.signals["registration_status"] = reg_status

        if entity_category:
            lead.signals["entity_category"] = entity_category
        if legal_form:
            lead.signals["legal_form"] = legal_form
        if entity_creation_date:
            lead.signals["entity_creation_date"] = entity_creation_date
        if initial_reg_date:
            lead.signals["lei_initial_registration"] = initial_reg_date
        if last_update:
            lead.signals["lei_last_update"] = last_update
        if next_renewal:
            lead.signals["lei_next_renewal"] = next_renewal
        if managing_lou:
            lead.signals["managing_lou"] = managing_lou
        if trading_name and trading_name != legal_name:
            lead.signals["trading_name"] = trading_name

        # Status-based tags
        if entity_status.lower() == "active":
            lead.tags.append("active")
        elif entity_status.lower() == "inactive":
            lead.tags.append("inactive")

        if reg_status.lower() == "lapsed":
            lead.tags.append("lei-lapsed")
        elif reg_status.lower() == "retired":
            lead.tags.append("lei-retired")

        # Profile link
        lead.add_profile(
            "gleif",
            f"https://search.gleif.org/#/record/{lei}",
            lei,
        )

        lead.set_scraped_now()
        return lead

    @staticmethod
    def _resolve_country_code(ctx: SearchContext) -> str:
        """Map location context to ISO 3166-1 alpha-2 country code."""
        location_map = {
            "united kingdom": "GB", "uk": "GB", "england": "GB",
            "united states": "US", "usa": "US",
            "germany": "DE", "france": "FR", "netherlands": "NL",
            "ireland": "IE", "australia": "AU", "canada": "CA",
            "india": "IN", "singapore": "SG", "hong kong": "HK",
            "japan": "JP", "south korea": "KR", "korea": "KR",
            "brazil": "BR", "mexico": "MX",
            "switzerland": "CH", "sweden": "SE", "norway": "NO",
            "italy": "IT", "spain": "ES", "portugal": "PT",
        }
        for loc in ctx.locations:
            code = location_map.get(loc.lower())
            if code:
                return code
        return ""

    @staticmethod
    def _code_to_country(code: str) -> str:
        """Convert ISO country code to country name."""
        code_map = {
            "GB": "United Kingdom", "US": "United States",
            "DE": "Germany", "FR": "France", "NL": "Netherlands",
            "IE": "Ireland", "AU": "Australia", "CA": "Canada",
            "IN": "India", "SG": "Singapore", "HK": "Hong Kong",
            "JP": "Japan", "KR": "South Korea", "BR": "Brazil",
            "MX": "Mexico", "CH": "Switzerland", "SE": "Sweden",
            "NO": "Norway", "IT": "Italy", "ES": "Spain", "PT": "Portugal",
        }
        return code_map.get(code.upper(), code)
