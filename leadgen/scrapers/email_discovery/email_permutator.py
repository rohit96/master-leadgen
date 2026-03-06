"""Email permutator — generates probable email addresses from name + domain.

NO API key required. Produces all common email permutations for a given
first_name, last_name, and company domain. Every generated lead has
email_verified=False and should be passed through the SMTP verifier or
another verification step before use.

Supported patterns (for "Jane Doe" at "acme.com"):
  jane@acme.com
  jane.doe@acme.com
  janed@acme.com
  j.doe@acme.com
  jdoe@acme.com
  jane_doe@acme.com
  doe@acme.com
  janedoe@acme.com
"""
from __future__ import annotations

import logging
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

# Ordered by empirical frequency in corporate environments
_PATTERNS: list[str] = [
    "{first}.{last}",       # jane.doe
    "{first}",              # jane
    "{first}{last}",        # janedoe
    "{f}{last}",            # jdoe
    "{first}{l}",           # janed
    "{f}.{last}",           # j.doe
    "{first}_{last}",       # jane_doe
    "{last}",               # doe
]


def _sanitize(name_part: str) -> str:
    """Lowercase, strip whitespace, remove non-alpha characters."""
    cleaned = re.sub(r"[^a-z]", "", name_part.lower().strip())
    return cleaned


def generate_permutations(
    first_name: str,
    last_name: str,
    domain: str,
) -> list[str]:
    """Return a deduplicated list of email permutations.

    Any input that cannot produce valid local parts (empty after sanitise)
    returns an empty list.
    """
    first = _sanitize(first_name)
    last = _sanitize(last_name)

    if not first or not last:
        # Need both parts for most patterns
        if first and not last:
            return [f"{first}@{domain}"]
        return []

    f = first[0]  # first initial
    l = last[0]   # last initial

    seen: set[str] = set()
    emails: list[str] = []

    for pattern in _PATTERNS:
        local = pattern.format(first=first, last=last, f=f, l=l)
        address = f"{local}@{domain}"
        if address not in seen:
            seen.add(address)
            emails.append(address)

    return emails


class EmailPermutatorScraper(BaseScraper):
    """Generate all common email permutations for leads with a name and domain.

    This is a purely local scraper: no network calls, no API keys.
    It iterates over existing leads (via scrape context keywords acting as
    name+domain pairs) or is used as an enrichment step to fill in the
    email field of existing leads.
    """

    @property
    def name(self) -> str:
        return "email_permutator"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.EMAIL_DISCOVERY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.HTTP  # no real network calls

    @property
    def rate_limit(self) -> tuple[int, float]:
        # No external calls — effectively unlimited
        return (10_000, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.domain_names)

    # ------------------------------------------------------------------
    # Main entry point
    # ------------------------------------------------------------------

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        """Generate email permutations from context.

        The scraper interprets SearchContext.keywords as "FirstName LastName"
        strings. For each name and each domain in ctx.domain_names, it
        produces one Lead per email permutation.
        """
        names = self._extract_names(ctx)
        if not names:
            logger.debug(
                "EmailPermutator: no name keywords found in context — "
                "use enrich() for existing leads instead"
            )
            return

        for first_name, last_name in names:
            for domain in ctx.domain_names:
                emails = generate_permutations(first_name, last_name, domain)
                for email in emails:
                    lead = Lead(
                        full_name=f"{first_name} {last_name}".strip(),
                        first_name=first_name,
                        last_name=last_name,
                        email=email,
                        email_verified=False,
                        company_domain=domain,
                        source_platforms=["email_permutator"],
                        tags=["permuted-email"],
                    )
                    lead.set_scraped_now()
                    yield lead

    # ------------------------------------------------------------------
    # Enrichment — fill email field for leads that have name + domain
    # ------------------------------------------------------------------

    async def enrich(self, lead: Lead) -> Lead:
        """Add permuted email candidates to a lead.

        If the lead already has a verified email, it is returned unchanged.
        Otherwise, the first (most common) permutation is set as the
        primary email with email_verified=False. All permutations are
        stored in lead.signals["email_permutations"] for downstream
        verification.
        """
        if lead.email and lead.email_verified:
            return lead  # nothing to do

        domain = lead.company_domain
        if not domain:
            return lead

        first_name = lead.first_name
        last_name = lead.last_name

        if not first_name:
            return lead

        emails = generate_permutations(first_name, last_name, domain)
        if not emails:
            return lead

        # Store all permutations for downstream SMTP verification
        lead.signals["email_permutations"] = emails

        # Set the most-likely pattern as primary email if none exists
        if not lead.email:
            lead.email = emails[0]
            lead.email_verified = False

        if "email_permutator" not in lead.source_platforms:
            lead.source_platforms.append("email_permutator")

        return lead

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_names(ctx: SearchContext) -> list[tuple[str, str]]:
        """Parse 'FirstName LastName' pairs from ctx.keywords.

        Returns a list of (first_name, last_name) tuples. Keywords that
        don't look like personal names (single words, all-caps acronyms,
        etc.) are silently skipped.
        """
        names: list[tuple[str, str]] = []
        for kw in ctx.keywords:
            parts = kw.strip().split()
            if len(parts) < 2:
                continue
            # Basic heuristic: skip if it looks like a company or acronym
            if any(p.isupper() and len(p) > 2 for p in parts):
                continue
            first = parts[0]
            last = parts[-1]  # handle middle names by taking last token
            if first.isalpha() and last.isalpha():
                names.append((first, last))
        return names
