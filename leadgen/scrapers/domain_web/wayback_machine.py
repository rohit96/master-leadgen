"""Wayback Machine scraper — finds archived team/about pages of dead startups.

Uses the Wayback Machine CDX API to find snapshots, then scrapes
archived team pages for founder/team member information.
"""
from __future__ import annotations

import logging
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch, fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

CDX_API = "https://web.archive.org/cdx/search/cdx"
WAYBACK_BASE = "https://web.archive.org/web"


class WaybackMachineScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "wayback_machine"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DOMAIN_WEB

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.HTTP

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (10, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.domain_names or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        domains = list(ctx.domain_names)

        # Guess domains from company names
        for company in ctx.company_names:
            slug = company.lower().replace(" ", "")
            domains.extend([f"{slug}.com", f"{slug}.io", f"{slug}.co"])

        seen_domains = set()
        for domain in domains:
            if domain in seen_domains:
                continue
            seen_domains.add(domain)

            async for lead in self._scrape_domain(domain, limiter, ctx):
                yield lead

    async def _scrape_domain(
        self, domain: str, limiter: RateLimiter, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Find team/about page snapshots and extract people."""
        team_paths = [
            f"{domain}/team", f"{domain}/about", f"{domain}/about-us",
            f"{domain}/our-team", f"{domain}/people", f"{domain}/leadership",
        ]

        for path in team_paths:
            # Query CDX API for snapshots
            try:
                data = await fetch_json(
                    CDX_API,
                    params={
                        "url": path,
                        "output": "json",
                        "limit": 3,
                        "filter": "statuscode:200",
                        "sort": "closest",
                        "fl": "timestamp,original",
                    },
                    rate_limiter=limiter,
                )

                if not data or len(data) < 2:  # First row is headers
                    continue

                for row in data[1:]:
                    timestamp = row[0]
                    original_url = row[1]
                    wayback_url = f"{WAYBACK_BASE}/{timestamp}/{original_url}"

                    async for lead in self._extract_people_from_snapshot(
                        wayback_url, domain, limiter, ctx
                    ):
                        yield lead
                    break  # One good snapshot is enough

            except Exception as e:
                logger.debug(f"CDX query failed for {path}: {e}")

    async def _extract_people_from_snapshot(
        self, url: str, domain: str, limiter: RateLimiter, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Download an archived page and extract people."""
        try:
            resp = await fetch(url, rate_limiter=limiter)
            html = resp.text

            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html, "lxml")

            # Remove script and style
            for tag in soup(["script", "style", "nav", "footer"]):
                tag.decompose()

            text = soup.get_text(" ", strip=True)

            # Find LinkedIn URLs
            linkedin_pattern = re.compile(
                r"https?://(?:www\.)?linkedin\.com/in/([a-zA-Z0-9_-]+)"
            )
            for match in linkedin_pattern.finditer(html):
                username = match.group(1)
                li_url = match.group(0)

                lead = Lead(
                    source_platforms=["wayback_machine"],
                    tags=["team-page"],
                )
                lead.add_profile("linkedin", li_url, username)

                # Try to find the name near the LinkedIn URL
                name = self._find_name_near_url(soup, li_url)
                if name:
                    lead.full_name = name

                # Guess company from domain
                company_name = domain.split(".")[0].title()
                for c in ctx.company_names:
                    if c.lower() in domain.lower():
                        company_name = c
                        break
                lead.company_name = company_name

                yield lead

            # Also extract names with title patterns
            # Name - Role pattern (ensure name doesn't end with "Co" from "Co-Founder")
            title_patterns = [
                # "John Smith - CEO" or "John Smith, Founder"
                (r"([A-Z][a-z]{2,15} [A-Z][a-z]{2,15})\s*[\-–,]\s*((?:Co-?)?Founder|CEO|CTO|COO|CFO|VP|Director|Head of Engineering)", "name_first"),
                # "CEO - John Smith" or "Founder: John Smith"
                (r"((?:Co-?)?Founder|CEO|CTO|COO|CFO)\s*[\-–,:]?\s+([A-Z][a-z]{2,15} [A-Z][a-z]{2,15})", "role_first"),
            ]
            seen_names: set[str] = set()
            for pattern, order in title_patterns:
                for match in re.finditer(pattern, text):
                    groups = match.groups()
                    if order == "name_first":
                        name, title_str = groups[0].strip(), groups[1].strip()
                    else:
                        title_str, name = groups[0].strip(), groups[1].strip()

                    # Validate the name
                    validated = self._validate_person_name(name)
                    if not validated or validated in seen_names:
                        continue
                    seen_names.add(validated)

                    company_name = domain.split(".")[0].title()
                    for c in ctx.company_names:
                        if c.lower() in domain.lower():
                            company_name = c
                            break

                    lead = Lead(
                        full_name=validated,
                        title=title_str,
                        company_name=company_name,
                        tags=["team-page"],
                        source_platforms=["wayback_machine"],
                    )
                    parts = validated.split(None, 1)
                    lead.first_name = parts[0] if parts else ""
                    lead.last_name = parts[1] if len(parts) > 1 else ""
                    lead.company_domain = domain
                    lead.signals["company_status"] = "shut_down"
                    lead.set_scraped_now()
                    yield lead

        except Exception as e:
            logger.debug(f"Wayback snapshot extraction failed: {e}")

    # Common two-word phrases that match [A-Z][a-z]+ [A-Z][a-z]+ but are not names
    _FALSE_NAME_PHRASES = {
        "In Profile", "Female Network", "Research Institutes", "Learn More",
        "Read More", "Click Here", "View All", "See More", "Get Started",
        "Sign Up", "Log In", "Contact Us", "About Us", "Our Team",
        "Our Story", "Join Us", "Follow Us", "View Profile", "Company Info",
        "Terms Conditions", "Privacy Policy", "Chalmers University",
        "Corporate Office", "Head Office", "North America", "South America",
        "Northern Europe", "Southern Europe", "Western Europe", "Eastern Europe",
        "Problem Solver", "General Manager", "Managing Director",
        "Design Gaatha", "Knight President", "Greenprint Watch",
        "Investors Cascade", "Founder Andrew", "Book Accommodations",
    }

    def _find_name_near_url(self, soup, url: str) -> str:
        """Try to find a person's name near a LinkedIn URL in HTML."""
        link = soup.find("a", href=re.compile(re.escape(url[:50])))
        if not link:
            return ""

        # First try: look for name in heading/strong elements near the link
        parent = link.parent
        for _ in range(4):
            if parent is None:
                break

            # Prefer heading or strong tags with person names
            for tag in parent.find_all(["h2", "h3", "h4", "h5", "strong", "b", "span"]):
                tag_text = tag.get_text(" ", strip=True)
                name = self._validate_person_name(tag_text)
                if name:
                    return name

            parent = parent.parent

        # Second try: look in text near the link
        parent = link.parent
        for _ in range(3):
            if parent is None:
                break
            text = parent.get_text(" ", strip=True)
            name = self._validate_person_name(text)
            if name:
                return name
            parent = parent.parent

        return ""

    def _validate_person_name(self, text: str) -> str:
        """Extract and validate a person name from text."""
        if not text or len(text) > 200:
            return ""
        match = re.search(r"([A-Z][a-z]{1,20} [A-Z][a-z]{1,20}(?:\s[A-Z][a-z]{1,20})?)", text)
        if not match:
            return ""

        candidate = match.group(1).strip()
        if candidate in self._FALSE_NAME_PHRASES:
            return ""
        # Reject if any word is a very common non-name word
        common_words = {
            "the", "our", "view", "read", "more", "click", "here", "about",
            "join", "follow", "see", "sign", "log", "get", "learn", "company",
            "profile", "office", "network", "research", "female", "corporate",
            "general", "managing", "head", "northern", "southern", "western",
            "eastern", "investors", "knight", "problem", "design", "greenprint",
            "book", "founder", "cascade",
        }
        words = candidate.lower().split()
        if any(w in common_words for w in words):
            return ""
        return candidate
