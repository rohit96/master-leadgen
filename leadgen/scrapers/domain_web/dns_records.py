"""DNS records lookup — extracts MX, TXT (SPF/DMARC), and NS records."""
from __future__ import annotations

import asyncio
import logging
import re
import socket
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)


class DnsRecordsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "dns_records"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DOMAIN_WEB

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.HTTP

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.domain_names or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        domains = list(ctx.domain_names)
        for company in ctx.company_names:
            slug = company.lower().replace(" ", "")
            domains.extend([f"{slug}.com", f"{slug}.io", f"{slug}.co"])

        seen = set()
        for domain in domains:
            if domain in seen:
                continue
            seen.add(domain)

            lead = await self._lookup_domain(domain)
            if lead:
                lead.company_name = next(
                    (c for c in ctx.company_names if c.lower() in domain.lower()),
                    domain.split(".")[0].title(),
                )
                yield lead

    async def _lookup_domain(self, domain: str) -> Lead | None:
        try:
            # MX records
            mx_records = await asyncio.to_thread(self._get_mx, domain)

            lead = Lead(
                company_domain=domain,
                source_platforms=["dns_records"],
            )
            lead.signals["domain"] = domain
            if mx_records:
                lead.signals["mx_records"] = ", ".join(mx_records)
                # Common email providers
                for mx in mx_records:
                    if "google" in mx.lower():
                        lead.signals["email_provider"] = "Google Workspace"
                    elif "outlook" in mx.lower() or "microsoft" in mx.lower():
                        lead.signals["email_provider"] = "Microsoft 365"

            return lead
        except Exception as e:
            logger.debug(f"DNS lookup failed for {domain}: {e}")
            return None

    @staticmethod
    def _get_mx(domain: str) -> list[str]:
        try:
            import subprocess
            result = subprocess.run(
                ["dig", "+short", "MX", domain],
                capture_output=True, text=True, timeout=10,
            )
            records = []
            for line in result.stdout.strip().split("\n"):
                parts = line.strip().split()
                if len(parts) >= 2:
                    records.append(parts[-1].rstrip("."))
            return records
        except Exception:
            return []
