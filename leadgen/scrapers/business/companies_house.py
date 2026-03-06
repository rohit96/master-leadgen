"""Companies House scraper — finds UK company officers via the official API.

Uses the UK Companies House REST API (free, requires API key).
Auth: HTTP Basic with API key as username, empty password.
Docs: https://developer.company-information.service.gov.uk/
"""
from __future__ import annotations

import base64
import logging
import os
from typing import AsyncIterator

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

CH_API = "https://api.company-information.service.gov.uk"


class CompaniesHouseScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "companies_house"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.BUSINESS

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def required_env_vars(self) -> list[str]:
        return ["COMPANIES_HOUSE_API_KEY"]

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Companies House rate limit: 600 requests per 5 minutes
        return (100, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    def _auth_headers(self) -> dict[str, str]:
        """Build HTTP Basic auth headers (API key as username, empty password)."""
        api_key = os.getenv("COMPANIES_HOUSE_API_KEY", "")
        # Basic auth: base64(api_key + ":")
        credentials = base64.b64encode(f"{api_key}:".encode()).decode()
        return {"Authorization": f"Basic {credentials}"}

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        headers = self._auth_headers()

        queries = list(ctx.company_names)
        for kw in ctx.keywords:
            if kw not in queries:
                queries.append(kw)

        yielded = 0
        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break
            async for lead in self._search_companies(query, headers, limiter, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    async def _search_companies(
        self, query: str, headers: dict, limiter: RateLimiter, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search Companies House for companies matching the query."""
        try:
            data = await fetch_json(
                f"{CH_API}/search/companies",
                params={"q": query, "items_per_page": 20},
                headers=headers,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.warning(f"Companies House search failed for '{query}': {e}")
            return

        items = data.get("items", [])
        if not items:
            logger.debug(f"Companies House: no results for '{query}'")
            return

        for company in items:
            company_number = company.get("company_number", "")
            company_name = company.get("title", "")
            company_status = company.get("company_status", "")
            company_type = company.get("company_type", "")
            date_of_creation = company.get("date_of_creation", "")
            date_of_cessation = company.get("date_of_cessation", "")
            registered_office = company.get("address_snippet", "")
            links = company.get("links", {})
            company_link = links.get("self", "")

            if not company_name or not company_number:
                continue

            # Yield company-level lead
            company_lead = Lead(
                full_name=company_name,
                company_name=company_name,
                location=registered_office,
                country="United Kingdom",
                lead_type=LeadType.COMPANY,
                source_platforms=["companies_house"],
                tags=["company-record", "uk-company"],
            )
            company_lead.signals["company_number"] = company_number
            company_lead.signals["company_status"] = company_status
            company_lead.signals["company_type"] = company_type
            company_lead.signals["date_of_creation"] = date_of_creation

            if date_of_cessation:
                company_lead.signals["date_of_cessation"] = date_of_cessation
                company_lead.tags.append("dissolved")

            if company_link:
                full_url = f"https://find-and-update.company-information.service.gov.uk{company_link}"
                company_lead.add_profile("companies_house", full_url)

            company_lead.set_scraped_now()
            yield company_lead

            # Fetch officers for this company
            async for officer_lead in self._fetch_officers(
                company_number, company_name, headers, limiter
            ):
                yield officer_lead

    async def _fetch_officers(
        self,
        company_number: str,
        company_name: str,
        headers: dict,
        limiter: RateLimiter,
    ) -> AsyncIterator[Lead]:
        """Fetch officers for a specific UK company."""
        try:
            data = await fetch_json(
                f"{CH_API}/company/{company_number}/officers",
                params={"items_per_page": 50},
                headers=headers,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.debug(
                f"Companies House officers fetch failed for {company_number}: {e}"
            )
            return

        items = data.get("items", [])

        for officer in items:
            officer_name = officer.get("name", "").strip()
            officer_role = officer.get("officer_role", "")
            appointed_on = officer.get("appointed_on", "")
            resigned_on = officer.get("resigned_on", "")
            nationality = officer.get("nationality", "")
            occupation = officer.get("occupation", "")
            country_of_residence = officer.get("country_of_residence", "")
            date_of_birth = officer.get("date_of_birth", {})
            address = officer.get("address", {})
            officer_links = officer.get("links", {})

            if not officer_name or len(officer_name) < 2:
                continue

            # Skip corporate officers
            if self._is_corporate_officer(officer_name):
                continue

            lead = Lead(
                full_name=self._normalize_name(officer_name),
                title=self._humanize_role(officer_role),
                company_name=company_name,
                country=country_of_residence or nationality or "United Kingdom",
                lead_type=LeadType.PERSON,
                source_platforms=["companies_house"],
            )

            # Parse name parts
            parts = lead.full_name.split(None, 1)
            if parts:
                lead.first_name = parts[0]
                lead.last_name = parts[1] if len(parts) > 1 else ""

            # Build address string
            address_parts = []
            for field in ["premises", "address_line_1", "address_line_2",
                          "locality", "region", "postal_code", "country"]:
                val = address.get(field, "")
                if val:
                    address_parts.append(val)
            if address_parts:
                lead.location = ", ".join(address_parts)

            # Tags based on role
            role_lower = officer_role.lower()
            role_tag_map = {
                "director": "director",
                "secretary": "secretary",
                "llp-member": "partner",
                "llp-designated-member": "partner",
                "member": "member",
                "nominee-director": "nominee-director",
                "nominee-secretary": "nominee-secretary",
                "corporate-director": "corporate-director",
            }
            tag = role_tag_map.get(role_lower, "officer")
            lead.tags.append(tag)

            # Appointment info
            lead.signals["appointed_on"] = appointed_on
            if resigned_on:
                lead.signals["resigned_on"] = resigned_on
                lead.tags.append("former-officer")
            else:
                lead.tags.append("current-officer")

            if nationality:
                lead.signals["nationality"] = nationality
            if occupation:
                lead.signals["occupation"] = occupation
            if date_of_birth:
                lead.signals["birth_year"] = date_of_birth.get("year", "")
                lead.signals["birth_month"] = date_of_birth.get("month", "")

            lead.signals["company_number"] = company_number

            # Officer profile link
            officer_self = officer_links.get("self", "")
            if officer_self:
                lead.add_profile(
                    "companies_house",
                    f"https://find-and-update.company-information.service.gov.uk{officer_self}",
                )

            lead.set_scraped_now()
            yield lead

    @staticmethod
    def _normalize_name(name: str) -> str:
        """Normalize UK Companies House names.

        Companies House stores names as 'SURNAME, Firstname Middlename'.
        """
        name = name.strip()
        if "," in name:
            parts = name.split(",", 1)
            surname = parts[0].strip()
            given = parts[1].strip()
            if given:
                name = f"{given} {surname}"
            else:
                name = surname

        # Title-case if ALL CAPS
        if name == name.upper():
            name = name.title()

        return name

    @staticmethod
    def _humanize_role(role: str) -> str:
        """Convert Companies House role codes to human-readable titles."""
        role_map = {
            "director": "Director",
            "secretary": "Company Secretary",
            "llp-member": "LLP Member",
            "llp-designated-member": "Designated LLP Member",
            "member": "Member",
            "nominee-director": "Nominee Director",
            "nominee-secretary": "Nominee Secretary",
            "corporate-director": "Corporate Director",
            "corporate-nominee-director": "Corporate Nominee Director",
            "corporate-secretary": "Corporate Secretary",
            "corporate-nominee-secretary": "Corporate Nominee Secretary",
            "judicial-factor": "Judicial Factor",
        }
        return role_map.get(role.lower(), role.replace("-", " ").title())

    @staticmethod
    def _is_corporate_officer(name: str) -> bool:
        """Detect corporate entities acting as officers."""
        corporate_markers = [
            " ltd", " llc", " inc", " plc", " gmbh", " limited",
            " corporation", " company", " llp", " lp", " nominees",
            " trustees", " secretaries", " services", " corporate",
        ]
        name_lower = name.lower()
        return any(marker in name_lower for marker in corporate_markers)
