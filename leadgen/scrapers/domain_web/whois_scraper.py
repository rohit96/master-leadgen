"""WHOIS lookup scraper — extracts registrant info from domain records.

Useful for finding company owners/contacts from expired or active domains.
Uses the free rdap.org API (ICANN standard, no API key needed).
"""
from __future__ import annotations

import logging
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)


class WhoisScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "whois_lookup"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DOMAIN_WEB

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (10, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.domain_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        for domain in ctx.domain_names:
            domain = re.sub(r"^https?://", "", domain).split("/")[0]
            async for lead in self._lookup_rdap(domain, limiter):
                yield lead

    async def _lookup_rdap(
        self, domain: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Query RDAP (modern WHOIS replacement) for domain info."""
        try:
            data = await fetch_json(
                f"https://rdap.org/domain/{domain}",
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.debug(f"RDAP lookup failed for {domain}: {e}")
            return

        # Extract entities (registrant, admin, tech contacts)
        entities = data.get("entities", [])
        status = data.get("status", [])

        for entity in entities:
            roles = entity.get("roles", [])
            if not any(r in roles for r in ["registrant", "administrative", "technical"]):
                continue

            vcard = self._extract_vcard(entity)
            if not vcard.get("fn"):
                continue

            lead = Lead(
                full_name=vcard.get("fn", ""),
                email=vcard.get("email", ""),
                phone=vcard.get("tel", ""),
                company_name=vcard.get("org", ""),
                company_domain=domain,
                location=vcard.get("adr", ""),
                source_platforms=["whois_lookup"],
            )

            parts = lead.full_name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

            # Domain status signals
            if "inactive" in status or "pendingDelete" in status:
                lead.signals["domain_status"] = "inactive"
                lead.tags.append("dead-domain")
            elif "active" in status:
                lead.signals["domain_status"] = "active"

            # Registration dates
            events = data.get("events", [])
            for event in events:
                action = event.get("eventAction", "")
                date = event.get("eventDate", "")
                if action == "registration":
                    lead.signals["domain_registered"] = date
                elif action == "expiration":
                    lead.signals["domain_expires"] = date
                elif action == "last changed":
                    lead.signals["domain_updated"] = date

            lead.signals["whois_role"] = ", ".join(roles)
            yield lead

    def _extract_vcard(self, entity: dict) -> dict:
        """Extract contact info from RDAP vCard array."""
        result: dict[str, str] = {}

        vcard_array = entity.get("vcardArray", [])
        if len(vcard_array) < 2:
            return result

        for item in vcard_array[1]:
            if not isinstance(item, list) or len(item) < 4:
                continue

            prop = item[0]
            value = item[3]

            if prop == "fn" and isinstance(value, str):
                # Skip privacy-redacted entries
                if "redacted" in value.lower() or "privacy" in value.lower():
                    continue
                result["fn"] = value.strip()
            elif prop == "email" and isinstance(value, str):
                if "@" in value and "redacted" not in value.lower():
                    result["email"] = value.strip()
            elif prop == "tel" and isinstance(value, str):
                result["tel"] = value.strip()
            elif prop == "org" and isinstance(value, str):
                result["org"] = value.strip()
            elif prop == "adr":
                if isinstance(value, list):
                    addr_parts = [str(v) for v in value if v]
                    result["adr"] = ", ".join(addr_parts)

        # Also check nested entities
        for sub_entity in entity.get("entities", []):
            sub_vcard = self._extract_vcard(sub_entity)
            for k, v in sub_vcard.items():
                if k not in result:
                    result[k] = v

        return result
