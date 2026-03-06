"""Clearbit scraper — company and person enrichment.

Free tier for company lookup. Person lookup requires paid plan.
API docs: https://dashboard.clearbit.com/docs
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


class ClearbitScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "clearbit"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.AGGREGATOR

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def required_env_vars(self) -> list[str]:
        return ["CLEARBIT_API_KEY"]

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (10, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.domain_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        api_key = os.getenv("CLEARBIT_API_KEY", "")
        limiter = RateLimiter(*self.rate_limit)

        for domain in ctx.domain_names:
            async for lead in self._company_lookup(domain, api_key, limiter):
                yield lead

    async def _company_lookup(
        self, domain: str, api_key: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Look up company data by domain."""
        try:
            data = await fetch_json(
                f"https://company.clearbit.com/v2/companies/find",
                params={"domain": domain},
                headers={"Authorization": f"Bearer {api_key}"},
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.debug(f"Clearbit company lookup failed for {domain}: {e}")
            return

        if not data or "error" in data:
            return

        company_name = data.get("name", "")

        # Create a company-type lead with enriched data
        lead = Lead(
            company_name=company_name,
            company_domain=domain,
            industry=data.get("category", {}).get("industry", "") or "",
            location=data.get("geo", {}).get("city", "") or "",
            bio=data.get("description", "") or "",
            source_platforms=["clearbit"],
        )

        # Location
        geo = data.get("geo", {}) or {}
        lead.city = geo.get("city", "") or ""
        lead.state = geo.get("state", "") or ""
        lead.country = geo.get("country", "") or ""
        if lead.city and lead.state:
            lead.location = f"{lead.city}, {lead.state}"

        # Company signals
        metrics = data.get("metrics", {}) or {}
        lead.signals["company_employees"] = metrics.get("employees", 0) or 0
        lead.signals["company_employees_range"] = metrics.get("employeesRange", "") or ""
        lead.signals["company_annual_revenue"] = metrics.get("estimatedAnnualRevenue", "") or ""
        lead.signals["company_raised"] = metrics.get("raised", 0) or 0

        founded_year = data.get("foundedYear")
        if founded_year:
            lead.signals["company_founded_year"] = founded_year

        # Tech
        tech = data.get("tech", []) or []
        if tech:
            lead.signals["tech_stack"] = tech[:20]

        # Social profiles
        linkedin = data.get("linkedin", {}) or {}
        if linkedin.get("handle"):
            lead.add_profile("linkedin", f"https://linkedin.com/company/{linkedin['handle']}")

        twitter = data.get("twitter", {}) or {}
        if twitter.get("handle"):
            lead.add_profile("twitter", f"https://twitter.com/{twitter['handle']}", twitter["handle"])
            lead.signals["twitter_followers"] = twitter.get("followers", 0) or 0

        crunchbase = data.get("crunchbase", {}) or {}
        if crunchbase.get("handle"):
            lead.add_profile("crunchbase", f"https://crunchbase.com/organization/{crunchbase['handle']}")

        # Tags
        category = data.get("category", {}) or {}
        sector = category.get("sector", "")
        if sector:
            lead.tags.append(sector.lower().replace(" ", "-"))

        sub_industry = category.get("subIndustry", "")
        if sub_industry:
            lead.tags.append(sub_industry.lower().replace(" ", "-"))

        # CEO info (sometimes available)
        ceo_name = data.get("site", {}).get("emailAddresses", [])
        # Note: CEO isn't directly in company API, but we return the company lead

        yield lead

    async def enrich(self, lead: Lead) -> Lead:
        """Enrich with Clearbit person API (requires paid plan)."""
        api_key = os.getenv("CLEARBIT_API_KEY", "")
        if not api_key or not lead.email:
            return lead

        limiter = RateLimiter(5, 60.0)

        try:
            data = await fetch_json(
                f"https://person.clearbit.com/v2/people/find",
                params={"email": lead.email},
                headers={"Authorization": f"Bearer {api_key}"},
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.debug(f"Clearbit person lookup failed: {e}")
            return lead

        if not data or "error" in data:
            return lead

        # Merge person data
        if not lead.full_name and data.get("name", {}).get("fullName"):
            lead.full_name = data["name"]["fullName"]
        if not lead.first_name and data.get("name", {}).get("givenName"):
            lead.first_name = data["name"]["givenName"]
        if not lead.last_name and data.get("name", {}).get("familyName"):
            lead.last_name = data["name"]["familyName"]

        if not lead.title and data.get("employment", {}).get("title"):
            lead.title = data["employment"]["title"]
        if not lead.company_name and data.get("employment", {}).get("name"):
            lead.company_name = data["employment"]["name"]
        if not lead.company_domain and data.get("employment", {}).get("domain"):
            lead.company_domain = data["employment"]["domain"]

        if not lead.bio and data.get("bio"):
            lead.bio = data["bio"]

        if not lead.location and data.get("geo", {}).get("city"):
            lead.location = data["geo"]["city"]

        # Social profiles
        linkedin_handle = data.get("linkedin", {}).get("handle")
        if linkedin_handle:
            lead.add_profile("linkedin", f"https://linkedin.com/in/{linkedin_handle}")

        twitter_handle = data.get("twitter", {}).get("handle")
        if twitter_handle:
            lead.add_profile("twitter", f"https://twitter.com/{twitter_handle}", twitter_handle)

        github_handle = data.get("github", {}).get("handle")
        if github_handle:
            lead.add_profile("github", f"https://github.com/{github_handle}", github_handle)

        if "clearbit" not in lead.source_platforms:
            lead.source_platforms.append("clearbit")

        return lead
