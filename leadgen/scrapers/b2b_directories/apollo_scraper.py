"""Apollo.io scraper — B2B contact and company data.

Free tier: 50 credits/month, 5 mobile credits.
API docs: https://apolloio.github.io/apollo-api-docs/
"""
from __future__ import annotations

import logging
import os
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

APOLLO_API = "https://api.apollo.io/v1"


class ApolloScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "apollo"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.B2B_DIRECTORY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def required_env_vars(self) -> list[str]:
        return ["APOLLO_API_KEY"]

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.domain_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        api_key = os.getenv("APOLLO_API_KEY", "")
        limiter = RateLimiter(*self.rate_limit)

        # Search by company domain → find people
        for domain in ctx.domain_names:
            async for lead in self._search_people_by_domain(domain, ctx, api_key, limiter):
                yield lead

        # Search by company name → find company then people
        for company in ctx.company_names:
            async for lead in self._search_people_by_company(company, ctx, api_key, limiter):
                yield lead

        # Generic people search by keywords
        for kw in ctx.keywords:
            async for lead in self._search_people(kw, ctx, api_key, limiter):
                yield lead

    async def _search_people_by_domain(
        self, domain: str, ctx: SearchContext, api_key: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Find people at a specific company domain."""
        titles = ctx.target_roles or ["founder", "ceo", "cto", "co-founder"]

        try:
            resp = await fetch(
                f"{APOLLO_API}/mixed_people/search",
                method="POST",
                json_body={
                    "api_key": api_key,
                    "q_organization_domains": domain,
                    "person_titles": titles,
                    "per_page": 25,
                    "page": 1,
                },
                rate_limiter=limiter,
                rotate_ua=False,
            )
            data = resp.json()
        except Exception as e:
            logger.debug(f"Apollo domain search failed for {domain}: {e}")
            return

        for person in data.get("people", []):
            lead = self._parse_person(person)
            if lead:
                yield lead

    async def _search_people_by_company(
        self, company: str, ctx: SearchContext, api_key: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search for people by company name."""
        titles = ctx.target_roles or ["founder", "ceo", "cto", "co-founder"]

        try:
            resp = await fetch(
                f"{APOLLO_API}/mixed_people/search",
                method="POST",
                json_body={
                    "api_key": api_key,
                    "q_organization_name": company,
                    "person_titles": titles,
                    "per_page": 25,
                    "page": 1,
                },
                rate_limiter=limiter,
                rotate_ua=False,
            )
            data = resp.json()
        except Exception as e:
            logger.debug(f"Apollo company search failed for {company}: {e}")
            return

        for person in data.get("people", []):
            lead = self._parse_person(person)
            if lead:
                lead.company_name = lead.company_name or company
                yield lead

    async def _search_people(
        self, keyword: str, ctx: SearchContext, api_key: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Generic people search."""
        try:
            resp = await fetch(
                f"{APOLLO_API}/mixed_people/search",
                method="POST",
                json_body={
                    "api_key": api_key,
                    "q_keywords": keyword,
                    "per_page": 25,
                    "page": 1,
                },
                rate_limiter=limiter,
                rotate_ua=False,
            )
            data = resp.json()
        except Exception as e:
            logger.debug(f"Apollo keyword search failed for {keyword}: {e}")
            return

        for person in data.get("people", []):
            lead = self._parse_person(person)
            if lead:
                yield lead

    def _parse_person(self, person: dict) -> Lead | None:
        first = person.get("first_name", "") or ""
        last = person.get("last_name", "") or ""
        full_name = f"{first} {last}".strip()

        if not full_name or len(full_name) < 2:
            return None

        lead = Lead(
            full_name=full_name,
            first_name=first,
            last_name=last,
            email=person.get("email", "") or "",
            phone=person.get("phone_number", "") or "",
            title=person.get("title", "") or "",
            source_platforms=["apollo"],
        )

        # Email verification
        email_status = person.get("email_status", "")
        if email_status == "verified":
            lead.email_verified = True
        lead.signals["apollo_email_status"] = email_status

        # Company
        org = person.get("organization", {}) or {}
        lead.company_name = org.get("name", "") or ""
        lead.company_domain = org.get("primary_domain", "") or ""
        lead.industry = org.get("industry", "") or ""

        # Location
        lead.city = person.get("city", "") or ""
        lead.state = person.get("state", "") or ""
        lead.country = person.get("country", "") or ""
        if lead.city and lead.state:
            lead.location = f"{lead.city}, {lead.state}"
        elif lead.city:
            lead.location = lead.city

        # LinkedIn
        linkedin_url = person.get("linkedin_url", "") or ""
        if linkedin_url:
            lead.add_profile("linkedin", linkedin_url)

        # Twitter
        twitter_url = person.get("twitter_url", "") or ""
        if twitter_url:
            lead.add_profile("twitter", twitter_url)

        # GitHub
        github_url = person.get("github_url", "") or ""
        if github_url:
            lead.add_profile("github", github_url)

        # Seniority
        seniority = person.get("seniority", "") or ""
        if seniority:
            lead.signals["seniority"] = seniority

        # Tags from title
        title_lower = (lead.title or "").lower()
        for tag in ["founder", "co-founder", "ceo", "cto", "coo", "vp", "director"]:
            if tag in title_lower:
                lead.tags.append(tag)

        # Company signals
        if org:
            estimated_revenue = org.get("estimated_num_employees", 0)
            if estimated_revenue:
                lead.signals["company_employees"] = estimated_revenue
            founded_year = org.get("founded_year")
            if founded_year:
                lead.signals["company_founded_year"] = founded_year

        return lead

    async def enrich(self, lead: Lead) -> Lead:
        """Enrich a lead using Apollo's enrichment endpoint."""
        api_key = os.getenv("APOLLO_API_KEY", "")
        if not api_key:
            return lead

        limiter = RateLimiter(3, 60.0)

        # Try people enrichment
        params: dict = {"api_key": api_key}
        if lead.email:
            params["email"] = lead.email
        elif lead.first_name and lead.last_name and lead.company_domain:
            params["first_name"] = lead.first_name
            params["last_name"] = lead.last_name
            params["organization_name"] = lead.company_name
            params["domain"] = lead.company_domain
        else:
            return lead

        try:
            resp = await fetch(
                f"{APOLLO_API}/people/match",
                method="POST",
                json_body=params,
                rate_limiter=limiter,
                rotate_ua=False,
            )
            data = resp.json()
            person = data.get("person", {})
            if person:
                enriched = self._parse_person(person)
                if enriched:
                    # Merge enriched data back
                    from leadgen.core.merge import merge_leads
                    lead = merge_leads(lead, enriched)
        except Exception as e:
            logger.debug(f"Apollo enrichment failed: {e}")

        return lead
