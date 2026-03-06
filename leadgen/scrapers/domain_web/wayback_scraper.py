"""Wayback Machine scraper — checks Internet Archive for dead company sites.

Uses the Wayback Availability API (free, no key needed) plus CDX API
to find archived team/about pages and extract names.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch, fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

WAYBACK_AVAIL_API = "https://archive.org/wayback/available"
WAYBACK_CDX_API = "https://web.archive.org/cdx/search/cdx"


class WaybackScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "wayback_machine"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DOMAIN_WEB

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.domain_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        for domain in ctx.domain_names:
            domain = re.sub(r"^https?://", "", domain).split("/")[0]

            # Check if site is archived
            is_archived = await self._check_availability(domain, limiter)
            if not is_archived:
                logger.debug(f"No archive found for {domain}")
                continue

            # Find team/about pages in the archive
            async for lead in self._find_team_pages(domain, limiter):
                yield lead

    async def _check_availability(self, domain: str, limiter: RateLimiter) -> bool:
        """Check if the Wayback Machine has snapshots of this domain."""
        try:
            data = await fetch_json(
                WAYBACK_AVAIL_API,
                params={"url": domain},
                rate_limiter=limiter,
                rotate_ua=False,
            )
            snapshot = data.get("archived_snapshots", {}).get("closest", {})
            return snapshot.get("available", False)
        except Exception:
            return False

    async def _find_team_pages(
        self, domain: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search CDX for team/about pages and extract people from them."""
        # Look for common team page patterns
        team_paths = [
            f"{domain}/team",
            f"{domain}/about",
            f"{domain}/about-us",
            f"{domain}/our-team",
            f"{domain}/people",
            f"{domain}/founders",
            f"{domain}/leadership",
        ]

        for path in team_paths:
            try:
                # CDX API returns tab-separated data
                resp = await fetch(
                    WAYBACK_CDX_API,
                    params={
                        "url": path,
                        "output": "json",
                        "limit": 1,
                        "fl": "timestamp,original,statuscode",
                        "filter": "statuscode:200",
                        "sort": "closest",
                        "from": "20200101",
                    },
                    rate_limiter=limiter,
                    rotate_ua=False,
                )
                data = resp.json()

                if not data or len(data) < 2:
                    continue

                # First row is headers, second is data
                row = data[1]
                timestamp = row[0]
                original_url = row[1]

                # Fetch the archived page
                archive_url = f"https://web.archive.org/web/{timestamp}/{original_url}"
                async for lead in self._extract_people(
                    archive_url, domain, limiter
                ):
                    yield lead

            except Exception as e:
                logger.debug(f"CDX search failed for {path}: {e}")
                continue

    async def _extract_people(
        self, archive_url: str, domain: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Fetch an archived page and extract people names from it."""
        try:
            resp = await fetch(
                archive_url,
                rate_limiter=limiter,
                rotate_ua=False,
            )
            html = resp.text
        except Exception as e:
            logger.debug(f"Failed to fetch archive page: {e}")
            return

        try:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html, "lxml")
        except ImportError:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html, "html.parser")

        text = soup.get_text(" ", strip=True)

        # Extract people using various patterns
        people = set()

        # Pattern: "Name — Role" or "Name, Role"
        role_pattern = (
            r"([A-Z][a-z]+\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)"
            r"\s*[,\-–|]\s*"
            r"((?:Co-)?(?:Founder|CEO|CTO|COO|CFO|VP|Director|Head|Chief|Partner|President)[\w\s]*)"
        )
        for match in re.finditer(role_pattern, text):
            name = match.group(1).strip()
            role = match.group(2).strip()
            if 2 <= len(name.split()) <= 4:
                people.add((name, role))

        # Pattern: "Founded by Name and Name"
        founded_pattern = r"[Ff]ounded\s+by\s+((?:[A-Z][a-z]+\s+[A-Z][a-z]+(?:\s+and\s+)?)+)"
        for match in re.finditer(founded_pattern, text):
            names = re.split(r"\s+and\s+|,\s*", match.group(1))
            for name in names:
                name = name.strip()
                if 2 <= len(name.split()) <= 4:
                    people.add((name, "Founder"))

        # Also look at headings (h2, h3) near img tags — common team page layout
        for heading in soup.find_all(["h2", "h3", "h4"]):
            heading_text = heading.get_text(strip=True)
            words = heading_text.split()
            if 2 <= len(words) <= 4 and all(w[0].isupper() for w in words if w):
                # Check if there's a role nearby
                sibling = heading.find_next_sibling(["p", "span", "div"])
                role = ""
                if sibling:
                    sibling_text = sibling.get_text(strip=True)
                    for r in ["Founder", "CEO", "CTO", "COO", "Engineer", "Designer"]:
                        if r.lower() in sibling_text.lower():
                            role = r
                            break
                people.add((heading_text, role))

        for name, role in people:
            lead = Lead(
                full_name=name,
                title=role if role else "",
                company_domain=domain,
                source_platforms=["wayback_machine"],
                tags=["dead-startup", "archived"] if role else ["archived"],
            )

            parts = name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

            if role:
                role_lower = role.lower()
                for tag in ["founder", "co-founder", "ceo", "cto", "coo"]:
                    if tag in role_lower:
                        lead.tags.append(tag)

            lead.signals["source_url"] = archive_url
            yield lead
