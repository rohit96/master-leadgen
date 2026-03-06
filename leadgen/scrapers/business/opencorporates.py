"""OpenCorporates scraper — finds company officers and directors via the free API.

Uses the OpenCorporates REST API (v0.4) which provides free access to
basic company search and officer lookups without requiring an API key.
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
        # Free tier: ~5 requests per second, stay conservative
        return (10, 60.0)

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
            async for lead in self._search_companies(query, limiter, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    async def _search_companies(
        self, query: str, limiter: RateLimiter, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search OpenCorporates for companies matching the query."""
        search_url = f"{OC_API}/companies/search"
        params: dict = {"q": query, "per_page": 30}

        # Apply jurisdiction filter if locations are specified
        jurisdiction = self._resolve_jurisdiction(ctx)
        if jurisdiction:
            params["jurisdiction_code"] = jurisdiction

        try:
            data = await fetch_json(
                search_url,
                params=params,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.warning(f"OpenCorporates search failed for '{query}': {e}")
            return

        results = data.get("results", {})
        companies = results.get("companies", [])

        if not companies:
            logger.debug(f"OpenCorporates: no results for '{query}'")
            return

        for entry in companies:
            company_data = entry.get("company", {})
            company_name = company_data.get("name", "")
            jurisdiction_code = company_data.get("jurisdiction_code", "")
            company_number = company_data.get("company_number", "")
            opencorporates_url = company_data.get("opencorporates_url", "")
            registry_url = company_data.get("registry_url", "")
            current_status = company_data.get("current_status", "")
            incorporation_date = company_data.get("incorporation_date", "")
            dissolution_date = company_data.get("dissolution_date", "")
            registered_address = company_data.get("registered_address_in_full", "")

            if not company_name:
                continue

            # Yield a company lead with basic info
            company_lead = Lead(
                full_name=company_name,
                company_name=company_name,
                location=registered_address,
                country=self._jurisdiction_to_country(jurisdiction_code),
                lead_type=LeadType.COMPANY,
                source_platforms=["opencorporates"],
                tags=["company-record"],
            )
            company_lead.signals["jurisdiction_code"] = jurisdiction_code
            company_lead.signals["company_number"] = company_number
            company_lead.signals["current_status"] = current_status
            company_lead.signals["incorporation_date"] = incorporation_date

            if dissolution_date:
                company_lead.signals["dissolution_date"] = dissolution_date
                company_lead.tags.append("dissolved")

            if opencorporates_url:
                company_lead.add_profile("opencorporates", opencorporates_url)
            if registry_url:
                company_lead.signals["registry_url"] = registry_url

            company_lead.set_scraped_now()
            yield company_lead

            # Fetch officers for this company
            if jurisdiction_code and company_number:
                async for officer_lead in self._fetch_officers(
                    jurisdiction_code, company_number, company_name,
                    opencorporates_url, limiter,
                ):
                    yield officer_lead

    async def _fetch_officers(
        self,
        jurisdiction_code: str,
        company_number: str,
        company_name: str,
        company_url: str,
        limiter: RateLimiter,
    ) -> AsyncIterator[Lead]:
        """Fetch officers/directors for a specific company."""
        officers_url = (
            f"{OC_API}/companies/{jurisdiction_code}/{company_number}/officers"
        )
        try:
            data = await fetch_json(
                officers_url,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.debug(
                f"OpenCorporates officers fetch failed for "
                f"{jurisdiction_code}/{company_number}: {e}"
            )
            return

        results = data.get("results", {})
        officers = results.get("officers", [])

        for entry in officers:
            officer_data = entry.get("officer", {})
            officer_name = officer_data.get("name", "").strip()
            position = officer_data.get("position", "")
            start_date = officer_data.get("start_date", "")
            end_date = officer_data.get("end_date", "")
            nationality = officer_data.get("nationality", "")
            occupation = officer_data.get("occupation", "")
            officer_url = officer_data.get("opencorporates_url", "")

            if not officer_name or len(officer_name) < 2:
                continue

            # Skip corporate entities acting as officers
            if self._is_corporate_entity(officer_name):
                continue

            lead = Lead(
                full_name=self._normalize_name(officer_name),
                title=position.title() if position else "",
                company_name=company_name,
                lead_type=LeadType.PERSON,
                source_platforms=["opencorporates"],
            )

            # Parse name parts
            parts = lead.full_name.split(None, 1)
            if parts:
                lead.first_name = parts[0]
                lead.last_name = parts[1] if len(parts) > 1 else ""

            if nationality:
                lead.country = nationality

            # Build tags from position
            position_lower = (position or "").lower()
            for role in ["director", "secretary", "officer", "ceo", "cto",
                         "cfo", "president", "chairman", "treasurer",
                         "founder", "manager", "partner"]:
                if role in position_lower:
                    lead.tags.append(role)

            if occupation:
                lead.signals["occupation"] = occupation

            lead.signals["appointment_start"] = start_date
            if end_date:
                lead.signals["appointment_end"] = end_date
                lead.tags.append("former-officer")
            else:
                lead.tags.append("current-officer")

            if officer_url:
                lead.add_profile("opencorporates", officer_url)
            if company_url:
                lead.signals["company_opencorporates_url"] = company_url

            lead.set_scraped_now()
            yield lead

    @staticmethod
    def _normalize_name(name: str) -> str:
        """Normalize officer names from company registries.

        Registry data is often in 'SURNAME, Firstname' format or ALL CAPS.
        """
        name = name.strip()
        # Handle 'SURNAME, Firstname Middlename' format
        if "," in name:
            parts = name.split(",", 1)
            surname = parts[0].strip()
            given = parts[1].strip() if len(parts) > 1 else ""
            if given:
                name = f"{given} {surname}"
            else:
                name = surname

        # Title-case if ALL CAPS
        if name == name.upper():
            name = name.title()

        return name

    @staticmethod
    def _is_corporate_entity(name: str) -> bool:
        """Detect if an officer name is actually a company acting as an officer."""
        corporate_markers = [
            " ltd", " llc", " inc", " corp", " plc", " gmbh", " ag",
            " limited", " corporation", " company", " llp", " lp",
            " nominees", " trustees", " secretaries", " services",
        ]
        name_lower = name.lower()
        return any(marker in name_lower for marker in corporate_markers)

    @staticmethod
    def _resolve_jurisdiction(ctx: SearchContext) -> str:
        """Map location context to an OpenCorporates jurisdiction code."""
        location_map = {
            "united kingdom": "gb", "uk": "gb", "england": "gb",
            "united states": "us", "usa": "us",
            "germany": "de", "france": "fr", "netherlands": "nl",
            "ireland": "ie", "australia": "au", "canada": "ca",
            "india": "in", "singapore": "sg", "hong kong": "hk",
            "delaware": "us_de", "california": "us_ca",
            "new york": "us_ny", "texas": "us_tx",
        }
        for loc in ctx.locations:
            code = location_map.get(loc.lower())
            if code:
                return code
        return ""

    @staticmethod
    def _jurisdiction_to_country(code: str) -> str:
        """Convert jurisdiction code to country name."""
        code_map = {
            "gb": "United Kingdom", "us": "United States",
            "de": "Germany", "fr": "France", "nl": "Netherlands",
            "ie": "Ireland", "au": "Australia", "ca": "Canada",
            "in": "India", "sg": "Singapore", "hk": "Hong Kong",
        }
        # Handle sub-jurisdictions like 'us_de'
        prefix = code.split("_")[0] if "_" in code else code
        return code_map.get(prefix, "")
