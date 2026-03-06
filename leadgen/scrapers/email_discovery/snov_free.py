"""Snov.io free-tier scraper — discovers emails by domain.

Uses the Snov.io API (free plan: 50 credits/month).
Auth flow:
  1. POST /v1/oauth/access_token  (client_credentials grant)
  2. POST /v2/domain-emails-with-info  (domain search, 1 credit each)

Requires env vars: SNOV_CLIENT_ID, SNOV_CLIENT_SECRET
"""
from __future__ import annotations

import logging
import os
from datetime import datetime, timezone
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch, fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

SNOV_BASE = "https://api.snov.io"


class SnovFreeScraper(BaseScraper):
    """Discover professional emails via Snov.io free API."""

    def __init__(self) -> None:
        super().__init__()
        self._access_token: str = ""

    @property
    def name(self) -> str:
        return "snov_free"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.EMAIL_DISCOVERY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def required_env_vars(self) -> list[str]:
        return ["SNOV_CLIENT_ID", "SNOV_CLIENT_SECRET"]

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Snov free: 50 credits/month; pace conservatively
        return (2, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.domain_names)

    # ------------------------------------------------------------------
    # OAuth token acquisition
    # ------------------------------------------------------------------

    async def _ensure_token(self) -> str:
        """Obtain (or reuse) an OAuth access token via client_credentials."""
        if self._access_token:
            return self._access_token

        client_id = os.getenv("SNOV_CLIENT_ID", "")
        client_secret = os.getenv("SNOV_CLIENT_SECRET", "")

        if not client_id or not client_secret:
            raise RuntimeError(
                "SNOV_CLIENT_ID and SNOV_CLIENT_SECRET must be set"
            )

        url = f"{SNOV_BASE}/v1/oauth/access_token"
        payload = {
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        }

        try:
            resp = await fetch(
                url,
                method="POST",
                json_body=payload,
                rotate_ua=False,
                max_retries=2,
            )
            data = resp.json()
        except Exception as exc:
            logger.error(f"Snov.io OAuth failed: {exc}")
            raise

        token = data.get("access_token", "")
        if not token:
            raise RuntimeError(
                f"Snov.io OAuth returned no token: {data}"
            )

        self._access_token = token
        logger.debug("Snov.io OAuth token acquired")
        return token

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        try:
            token = await self._ensure_token()
        except Exception as exc:
            logger.error(f"Snov.io auth failed — skipping scraper: {exc}")
            return

        limiter = RateLimiter(*self.rate_limit)

        for domain in ctx.domain_names:
            async for lead in self._domain_search(domain, token, limiter, ctx):
                yield lead

    # ------------------------------------------------------------------
    # Domain Email Search
    # ------------------------------------------------------------------

    async def _domain_search(
        self,
        domain: str,
        token: str,
        limiter: RateLimiter,
        ctx: SearchContext,
    ) -> AsyncIterator[Lead]:
        """POST /v2/domain-emails-with-info — 1 credit per call."""
        url = f"{SNOV_BASE}/v2/domain-emails-with-info"
        payload: dict = {
            "domain": domain,
            "type": "all",  # "all", "personal", "generic"
            "limit": 10,
            "lastId": 0,
            "access_token": token,
        }

        # Allow overriding the email type from YAML overrides
        email_type = self.get_override(ctx, "email_type")
        if email_type and email_type in ("all", "personal", "generic"):
            payload["type"] = email_type

        page = 0
        max_pages = self.get_override(ctx, "max_pages", 3)

        while page < max_pages:
            try:
                data = await fetch_json(
                    url,
                    method="POST",
                    json_body=payload,
                    rate_limiter=limiter,
                    rotate_ua=False,
                )
            except Exception as exc:
                logger.warning(
                    f"Snov.io domain search failed for {domain} "
                    f"(page {page}): {exc}"
                )
                return

            if not isinstance(data, dict):
                logger.warning(f"Snov.io unexpected response for {domain}")
                return

            if not data.get("success", True) is True:
                error_msg = data.get("message", "unknown error")
                logger.warning(f"Snov.io error for {domain}: {error_msg}")
                return

            company_name = data.get("companyName", "") or ""
            emails = data.get("emails", [])

            if not emails:
                break

            for entry in emails:
                lead = self._email_entry_to_lead(entry, domain, company_name)
                if lead:
                    yield lead

            # Pagination: Snov uses lastId-based cursor
            last_id = data.get("lastId", 0)
            if not last_id or last_id == payload.get("lastId"):
                break  # no more pages
            payload["lastId"] = last_id
            page += 1

    # ------------------------------------------------------------------
    # Enrichment — email finder by name + domain
    # ------------------------------------------------------------------

    async def enrich(self, lead: Lead) -> Lead:
        """Use Snov.io add-names-to-find-emails + check for a specific person."""
        if lead.email:
            return lead

        if not lead.first_name or not lead.last_name:
            return lead

        domain = lead.company_domain
        if not domain:
            return lead

        try:
            token = await self._ensure_token()
        except Exception:
            return lead

        limiter = RateLimiter(*self.rate_limit)

        # Step 1: Add prospect to search queue
        add_url = f"{SNOV_BASE}/v1/add-names-to-find-emails"
        add_payload = {
            "firstName": lead.first_name,
            "lastName": lead.last_name,
            "domain": domain,
            "access_token": token,
        }

        try:
            add_resp = await fetch_json(
                add_url,
                method="POST",
                json_body=add_payload,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as exc:
            logger.debug(f"Snov.io add-names failed for {lead.full_name}: {exc}")
            return lead

        if not isinstance(add_resp, dict) or not add_resp.get("success"):
            return lead

        # Step 2: Retrieve result
        get_url = f"{SNOV_BASE}/v1/get-emails-from-names"
        get_payload = {
            "firstName": lead.first_name,
            "lastName": lead.last_name,
            "domain": domain,
            "access_token": token,
        }

        try:
            get_resp = await fetch_json(
                get_url,
                method="POST",
                json_body=get_payload,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as exc:
            logger.debug(f"Snov.io get-emails failed for {lead.full_name}: {exc}")
            return lead

        if not isinstance(get_resp, dict):
            return lead

        data = get_resp.get("data", {})
        emails = data.get("emails", [])

        if emails:
            best = emails[0]
            email = best.get("email", "")
            status = best.get("emailStatus", "")
            if email:
                lead.email = email
                lead.email_verified = status == "valid"
                lead.signals["snov_email_status"] = status
                lead.last_enriched_at = datetime.now(timezone.utc).isoformat()
                if "snov" not in lead.source_platforms:
                    lead.source_platforms.append("snov")

        return lead

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _email_entry_to_lead(
        entry: dict, domain: str, company_name: str,
    ) -> Lead | None:
        """Convert a Snov.io email entry into a Lead."""
        email = entry.get("email", "").strip()
        if not email:
            return None

        first_name = entry.get("firstName", "") or ""
        last_name = entry.get("lastName", "") or ""
        full_name = f"{first_name} {last_name}".strip()

        position = entry.get("position", "") or ""
        source_page = entry.get("sourcePage", "") or ""
        email_status = entry.get("emailStatus", "")  # "valid", "invalid", "unknown"
        company = entry.get("companyName", "") or company_name

        lead = Lead(
            full_name=full_name,
            first_name=first_name,
            last_name=last_name,
            email=email,
            email_verified=email_status == "valid",
            title=position,
            company_name=company,
            company_domain=domain,
            source_platforms=["snov"],
        )

        # Signals
        lead.signals["snov_email_status"] = email_status
        if source_page:
            lead.signals["snov_source_page"] = source_page

        # Social profiles from the entry
        social_links = entry.get("socialLinks", []) or []
        for link in social_links:
            link_url = link.get("link", "") or ""
            link_type = link.get("type", "").lower()
            if link_url:
                if "linkedin" in link_type or "linkedin.com" in link_url:
                    lead.add_profile("linkedin", link_url)
                elif "twitter" in link_type or "twitter.com" in link_url:
                    lead.add_profile("twitter", link_url)
                elif "github" in link_type or "github.com" in link_url:
                    lead.add_profile("github", link_url)

        # Tags from position
        pos_lower = position.lower()
        for tag in ("founder", "co-founder", "ceo", "cto", "coo", "vp"):
            if tag in pos_lower:
                lead.tags.append(tag)

        lead.set_scraped_now()
        return lead
