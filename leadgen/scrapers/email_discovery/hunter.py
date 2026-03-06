"""Hunter.io scraper — find and verify emails by domain.

Free tier: 25 searches/month + 50 verifications/month.
API docs: https://hunter.io/api-documentation/v2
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

HUNTER_API = "https://api.hunter.io/v2"


class HunterScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "hunter"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.EMAIL_DISCOVERY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def required_env_vars(self) -> list[str]:
        return ["HUNTER_API_KEY"]

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (10, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.domain_names or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        api_key = os.getenv("HUNTER_API_KEY", "")
        limiter = RateLimiter(*self.rate_limit)

        # Domain search — finds all emails at a domain
        for domain in ctx.domain_names:
            async for lead in self._domain_search(domain, api_key, limiter):
                yield lead

        # Company name search — uses Hunter's company name lookup
        for company in ctx.company_names:
            if company not in ctx.domain_names:
                async for lead in self._company_search(company, api_key, limiter):
                    yield lead

    async def _domain_search(
        self, domain: str, api_key: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search for all emails at a given domain."""
        offset = 0
        while True:
            try:
                data = await fetch_json(
                    f"{HUNTER_API}/domain-search",
                    params={
                        "domain": domain,
                        "api_key": api_key,
                        "limit": 100,
                        "offset": offset,
                    },
                    rate_limiter=limiter,
                    rotate_ua=False,
                )
            except Exception as e:
                logger.warning(f"Hunter domain search failed for {domain}: {e}")
                break

            result = data.get("data", {})
            emails = result.get("emails", [])
            if not emails:
                break

            org_name = result.get("organization", "")

            for entry in emails:
                lead = self._parse_email_entry(entry, domain, org_name)
                if lead:
                    yield lead

            total = result.get("total", 0) or 0
            offset += len(emails)
            if offset >= total:
                break

    async def _company_search(
        self, company: str, api_key: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search by company name (Hunter resolves to domain internally)."""
        try:
            data = await fetch_json(
                f"{HUNTER_API}/domain-search",
                params={
                    "company": company,
                    "api_key": api_key,
                    "limit": 100,
                },
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.debug(f"Hunter company search failed for {company}: {e}")
            return

        result = data.get("data", {})
        domain = result.get("domain", "")
        org_name = result.get("organization", company)

        for entry in result.get("emails", []):
            lead = self._parse_email_entry(entry, domain, org_name)
            if lead:
                yield lead

    def _parse_email_entry(self, entry: dict, domain: str, org_name: str) -> Lead | None:
        email = entry.get("value", "").strip()
        if not email:
            return None

        first = entry.get("first_name", "") or ""
        last = entry.get("last_name", "") or ""
        full_name = f"{first} {last}".strip()

        lead = Lead(
            full_name=full_name,
            first_name=first,
            last_name=last,
            email=email,
            company_name=org_name,
            company_domain=domain,
            source_platforms=["hunter"],
        )

        # Confidence → email_verified
        confidence = entry.get("confidence", 0)
        if confidence and confidence >= 90:
            lead.email_verified = True
        lead.signals["hunter_confidence"] = confidence

        # Position / seniority
        position = entry.get("position", "") or ""
        if position:
            lead.title = position

        department = entry.get("department", "") or ""
        seniority = entry.get("seniority", "") or ""

        if seniority:
            lead.signals["seniority"] = seniority
        if department:
            lead.signals["department"] = department

        # LinkedIn
        linkedin = entry.get("linkedin", "") or ""
        if linkedin:
            lead.add_profile("linkedin", linkedin)

        # Twitter
        twitter = entry.get("twitter", "") or ""
        if twitter:
            if not twitter.startswith("http"):
                twitter = f"https://twitter.com/{twitter}"
            lead.add_profile("twitter", twitter)

        # Phone
        phone = entry.get("phone_number", "") or ""
        if phone:
            lead.phone = phone

        # Tags from position
        pos_lower = position.lower()
        for tag in ["founder", "co-founder", "ceo", "cto", "coo", "vp", "director"]:
            if tag in pos_lower:
                lead.tags.append(tag)

        return lead

    async def enrich(self, lead: Lead) -> Lead:
        """Enrich a lead by finding/verifying their email."""
        api_key = os.getenv("HUNTER_API_KEY", "")
        if not api_key:
            return lead

        limiter = RateLimiter(5, 60.0)

        # If we have a domain + name, use email finder
        if lead.company_domain and lead.full_name and not lead.email:
            try:
                data = await fetch_json(
                    f"{HUNTER_API}/email-finder",
                    params={
                        "domain": lead.company_domain,
                        "first_name": lead.first_name,
                        "last_name": lead.last_name,
                        "api_key": api_key,
                    },
                    rate_limiter=limiter,
                    rotate_ua=False,
                )
                result = data.get("data", {})
                email = result.get("email", "")
                if email:
                    lead.email = email
                    confidence = result.get("confidence", 0)
                    if confidence >= 90:
                        lead.email_verified = True
                    lead.signals["hunter_confidence"] = confidence
                    if "hunter" not in lead.source_platforms:
                        lead.source_platforms.append("hunter")
            except Exception as e:
                logger.debug(f"Hunter email finder failed: {e}")

        # If we have an email, verify it
        elif lead.email and not lead.email_verified:
            try:
                data = await fetch_json(
                    f"{HUNTER_API}/email-verifier",
                    params={
                        "email": lead.email,
                        "api_key": api_key,
                    },
                    rate_limiter=limiter,
                    rotate_ua=False,
                )
                result = data.get("data", {})
                status = result.get("status", "")
                if status == "valid":
                    lead.email_verified = True
                lead.signals["hunter_email_status"] = status
            except Exception as e:
                logger.debug(f"Hunter email verify failed: {e}")

        return lead
