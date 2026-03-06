"""Hunter.io free-tier scraper — discovers emails by domain and name+domain.

Uses the Hunter.io v2 API (free plan: 25 searches/month).
Two modes:
  1. Domain Search — returns all known emails at a domain
  2. Email Finder — finds a specific person's email given name + domain

Requires env var: HUNTER_API_KEY
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

HUNTER_BASE = "https://api.hunter.io/v2"


class HunterFreeScraper(BaseScraper):
    """Discover professional emails via Hunter.io free API."""

    @property
    def name(self) -> str:
        return "hunter_free"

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
        # Hunter free: 25 searches/month; pace at ~1 req/30s to avoid bursts
        return (2, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.domain_names or ctx.company_names)

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        api_key = os.getenv("HUNTER_API_KEY", "")
        if not api_key:
            logger.error("HUNTER_API_KEY not set — skipping Hunter scraper")
            return

        limiter = RateLimiter(*self.rate_limit)

        # 1) Domain search for every configured domain
        for domain in ctx.domain_names:
            async for lead in self._domain_search(domain, api_key, limiter, ctx):
                yield lead

        # 2) If company names are provided but no domains, we cannot run
        #    domain-search (Hunter requires a domain). Log and move on.
        for company in ctx.company_names:
            if company.lower() not in {d.lower() for d in ctx.domain_names}:
                logger.debug(
                    f"Hunter: skipping company '{company}' — "
                    "no domain provided (Hunter requires domain, not company name)"
                )

    # ------------------------------------------------------------------
    # Domain Search
    # ------------------------------------------------------------------

    async def _domain_search(
        self,
        domain: str,
        api_key: str,
        limiter: RateLimiter,
        ctx: SearchContext,
    ) -> AsyncIterator[Lead]:
        """GET /v2/domain-search — returns all emails found for a domain."""
        url = f"{HUNTER_BASE}/domain-search"
        params: dict[str, str | int] = {
            "domain": domain,
            "api_key": api_key,
            "limit": 10,  # free tier cap
        }

        # Apply optional role filter from scraper overrides
        department = self.get_override(ctx, "department")
        if department:
            params["department"] = department

        try:
            data = await fetch_json(
                url, params=params, rate_limiter=limiter, rotate_ua=False,
            )
        except Exception as exc:
            logger.warning(f"Hunter domain-search failed for {domain}: {exc}")
            return

        if not isinstance(data, dict):
            logger.warning(f"Hunter: unexpected response type for {domain}")
            return

        emails = data.get("data", {}).get("emails", [])
        org_name = data.get("data", {}).get("organization", "") or ""

        for entry in emails:
            lead = self._email_entry_to_lead(entry, domain, org_name)
            if lead:
                yield lead

    # ------------------------------------------------------------------
    # Email Finder (enrichment)
    # ------------------------------------------------------------------

    async def enrich(self, lead: Lead) -> Lead:
        """Use the email-finder endpoint to resolve a person's email.

        Called during the enrichment phase for leads that have a name and
        company domain but no email.
        """
        if lead.email:
            return lead  # already has an email

        if not lead.first_name or not lead.last_name:
            return lead

        domain = lead.company_domain
        if not domain:
            return lead

        api_key = os.getenv("HUNTER_API_KEY", "")
        if not api_key:
            return lead

        limiter = RateLimiter(*self.rate_limit)
        url = f"{HUNTER_BASE}/email-finder"
        params = {
            "domain": domain,
            "first_name": lead.first_name,
            "last_name": lead.last_name,
            "api_key": api_key,
        }

        try:
            data = await fetch_json(
                url, params=params, rate_limiter=limiter, rotate_ua=False,
            )
        except Exception as exc:
            logger.debug(f"Hunter email-finder failed for {lead.full_name}: {exc}")
            return lead

        if not isinstance(data, dict):
            return lead

        result = data.get("data", {})
        email = result.get("email", "")
        confidence = result.get("confidence", 0)

        if email:
            lead.email = email
            lead.email_verified = confidence >= 90
            lead.signals["hunter_confidence"] = confidence
            lead.last_enriched_at = datetime.now(timezone.utc).isoformat()
            if "hunter" not in lead.source_platforms:
                lead.source_platforms.append("hunter")

        return lead

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _email_entry_to_lead(
        entry: dict, domain: str, org_name: str,
    ) -> Lead | None:
        """Convert a single Hunter email object to a Lead."""
        email = entry.get("value", "").strip()
        if not email:
            return None

        first_name = entry.get("first_name", "") or ""
        last_name = entry.get("last_name", "") or ""
        full_name = f"{first_name} {last_name}".strip()

        confidence = entry.get("confidence", 0)
        position = entry.get("position", "") or ""
        department = entry.get("department", "") or ""
        linkedin_url = entry.get("linkedin", "") or ""
        twitter_handle = entry.get("twitter", "") or ""
        phone = entry.get("phone_number", "") or ""

        lead = Lead(
            full_name=full_name,
            first_name=first_name,
            last_name=last_name,
            email=email,
            email_verified=confidence >= 90,
            phone=phone,
            title=position,
            company_name=org_name,
            company_domain=domain,
            source_platforms=["hunter"],
        )

        # Signals
        lead.signals["hunter_confidence"] = confidence
        if department:
            lead.signals["hunter_department"] = department

        # Social profiles
        if linkedin_url:
            lead.add_profile("linkedin", linkedin_url)
        if twitter_handle:
            lead.add_profile(
                "twitter",
                f"https://twitter.com/{twitter_handle}",
                twitter_handle,
            )

        # Tags from department/position
        pos_lower = position.lower()
        for tag in ("founder", "co-founder", "ceo", "cto", "coo", "vp"):
            if tag in pos_lower:
                lead.tags.append(tag)

        lead.set_scraped_now()
        return lead
