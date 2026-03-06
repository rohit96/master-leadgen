"""Email pattern guesser — generates probable emails from name + domain.

No API key needed. Generates common email patterns and optionally
validates via SMTP/DNS MX checks.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

# Common corporate email patterns (ordered by frequency)
PATTERNS = [
    "{first}.{last}",           # john.smith@
    "{first}{last}",            # johnsmith@
    "{f}{last}",                # jsmith@
    "{first}_{last}",           # john_smith@
    "{first}",                  # john@
    "{last}.{first}",           # smith.john@
    "{f}.{last}",               # j.smith@
    "{first}{l}",               # johns@
    "{first}-{last}",           # john-smith@
    "{last}",                   # smith@
    "{last}{first}",            # smithjohn@
    "{last}{f}",                # smithj@
]


def _generate_emails(first: str, last: str, domain: str) -> list[str]:
    """Generate probable email addresses from name components."""
    if not first or not last or not domain:
        return []

    first = re.sub(r"[^a-z]", "", first.lower())
    last = re.sub(r"[^a-z]", "", last.lower())
    f = first[0] if first else ""
    l = last[0] if last else ""

    emails = []
    for pat in PATTERNS:
        email = pat.format(first=first, last=last, f=f, l=l)
        emails.append(f"{email}@{domain.lower()}")

    return emails


async def _check_mx(domain: str) -> bool:
    """Check if domain has MX records (indicates email capability)."""
    try:
        import dns.resolver
        answers = dns.resolver.resolve(domain, "MX")
        return len(answers) > 0
    except Exception:
        return True  # Assume valid if we can't check


class EmailGuesserScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "email_guesser"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.EMAIL_DISCOVERY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API  # No network calls, just computation

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (1000, 60.0)  # Effectively unlimited

    def supports_context(self, ctx: SearchContext) -> bool:
        # Needs domain + company names to be useful
        return bool(ctx.domain_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        # This scraper works best as an enricher, but can also generate
        # leads from known name+domain combos passed via extra config
        name_domain_pairs = ctx.extra.get("name_domain_pairs", [])

        for pair in name_domain_pairs:
            first = pair.get("first_name", "")
            last = pair.get("last_name", "")
            domain = pair.get("domain", "")

            if not first or not last or not domain:
                continue

            emails = _generate_emails(first, last, domain)
            if not emails:
                continue

            # Use the most common pattern as primary
            lead = Lead(
                full_name=f"{first} {last}",
                first_name=first,
                last_name=last,
                email=emails[0],
                company_domain=domain,
                source_platforms=["email_guesser"],
                tags=["email-guessed"],
            )
            lead.signals["guessed_emails"] = emails[:5]
            lead.signals["email_pattern"] = PATTERNS[0]

            yield lead

    async def enrich(self, lead: Lead) -> Lead:
        """Generate email guesses for leads that have name + domain but no email."""
        if lead.email:
            return lead

        if not lead.first_name or not lead.last_name:
            return lead

        domain = lead.company_domain
        if not domain:
            return lead

        # Strip protocol if present
        domain = re.sub(r"^https?://", "", domain).split("/")[0]

        # Check MX records
        has_mx = await _check_mx(domain)
        if not has_mx:
            return lead

        emails = _generate_emails(lead.first_name, lead.last_name, domain)
        if emails:
            lead.email = emails[0]
            lead.signals["guessed_emails"] = emails[:5]
            lead.signals["email_pattern"] = PATTERNS[0]
            lead.tags.append("email-guessed")
            if "email_guesser" not in lead.source_platforms:
                lead.source_platforms.append("email_guesser")

        return lead
