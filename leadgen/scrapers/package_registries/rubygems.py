"""RubyGems.org scraper — finds Ruby gem owners and maintainers.

Uses the public RubyGems API (no auth required):
  - Search: https://rubygems.org/api/v1/search.json?query={query}
  - Gem owners: https://rubygems.org/api/v1/gems/{name}/owners.json

Extracts owner name, email, GitHub handle, and gem statistics.
"""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

RUBYGEMS_API = "https://rubygems.org/api/v1"


class RubyGemsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "rubygems"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.PACKAGE_REGISTRY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # RubyGems: 10 requests per 10 seconds
        return (10, 10.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        seen_owners: set[str] = set()

        for kw in ctx.keywords:
            async for lead in self._search_gems(kw, limiter, seen_owners):
                yield lead

    async def _search_gems(
        self,
        query: str,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Search gems and extract author/owner info."""
        try:
            gems = await fetch_json(
                f"{RUBYGEMS_API}/search.json",
                rate_limiter=limiter,
                params={"query": query, "page": 1},
            )

            if not isinstance(gems, list):
                return

            for gem in gems[:30]:
                if not isinstance(gem, dict):
                    continue

                gem_name = gem.get("name", "")
                if not gem_name:
                    continue

                authors = gem.get("authors", "") or ""
                downloads = gem.get("downloads", 0)
                version_downloads = gem.get("version_downloads", 0)
                info = gem.get("info", "") or ""
                homepage_uri = gem.get("homepage_uri", "") or ""
                source_code_uri = gem.get("source_code_uri", "") or ""
                project_uri = gem.get("project_uri", "") or ""

                # Fetch owners for detailed contact info
                owners = await self._fetch_gem_owners(gem_name, limiter)

                if owners:
                    for owner in owners:
                        async for lead in self._build_lead_from_owner(
                            owner=owner,
                            gem_name=gem_name,
                            downloads=downloads,
                            version_downloads=version_downloads,
                            info=info,
                            homepage_uri=homepage_uri,
                            source_code_uri=source_code_uri,
                            seen=seen,
                        ):
                            yield lead
                else:
                    # Fallback: parse the "authors" string field
                    async for lead in self._build_lead_from_authors_string(
                        authors=authors,
                        gem_name=gem_name,
                        downloads=downloads,
                        version_downloads=version_downloads,
                        info=info,
                        homepage_uri=homepage_uri,
                        source_code_uri=source_code_uri,
                        seen=seen,
                    ):
                        yield lead

        except Exception as e:
            logger.debug(f"RubyGems search failed for '{query}': {e}")

    async def _fetch_gem_owners(
        self, gem_name: str, limiter: RateLimiter
    ) -> list[dict]:
        """Fetch owners for a specific gem (may require API key)."""
        try:
            data = await fetch_json(
                f"{RUBYGEMS_API}/gems/{gem_name}/owners.json",
                rate_limiter=limiter,
            )
            return data if isinstance(data, list) else []
        except Exception:
            # Owner endpoint often requires auth; this is expected to fail
            return []

    async def _build_lead_from_owner(
        self,
        owner: dict,
        gem_name: str,
        downloads: int,
        version_downloads: int,
        info: str,
        homepage_uri: str,
        source_code_uri: str,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Build a Lead from a RubyGems owner record."""
        handle = owner.get("handle", "") or ""
        email = owner.get("email", "") or ""

        dedup_key = handle.lower() if handle else email.lower()
        if not dedup_key or dedup_key in seen:
            return
        seen.add(dedup_key)

        lead = Lead(
            full_name=handle,
            email=email,
            source_platforms=["rubygems"],
            tags=["rubygems-owner", "ruby-developer"],
        )

        # RubyGems profile
        if handle:
            lead.add_profile(
                "rubygems",
                f"https://rubygems.org/profiles/{handle}",
                handle,
            )

        # GitHub (often same username)
        if handle:
            lead.add_profile(
                "github",
                f"https://github.com/{handle}",
                handle,
            )

        # Source code link
        if source_code_uri and "github.com" in source_code_uri:
            lead.add_profile("github", source_code_uri)

        # Homepage
        if homepage_uri:
            lead.company_domain = homepage_uri

        # Signals
        lead.signals["rubygems_gem"] = gem_name
        lead.signals["rubygems_downloads"] = downloads
        lead.signals["rubygems_version_downloads"] = version_downloads

        if info:
            lead.bio = info[:500]

        lead.set_scraped_now()
        yield lead

    async def _build_lead_from_authors_string(
        self,
        authors: str,
        gem_name: str,
        downloads: int,
        version_downloads: int,
        info: str,
        homepage_uri: str,
        source_code_uri: str,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Fallback: parse the comma-separated authors string."""
        if not authors:
            return

        author_list = [a.strip() for a in authors.split(",") if a.strip()]

        for author_name in author_list:
            dedup_key = author_name.lower()
            if dedup_key in seen:
                continue
            seen.add(dedup_key)

            lead = Lead(
                full_name=author_name,
                source_platforms=["rubygems"],
                tags=["rubygems-author", "ruby-developer"],
            )

            # Parse name
            parts = author_name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

            # RubyGems project page
            lead.add_profile(
                "rubygems",
                f"https://rubygems.org/gems/{gem_name}",
                gem_name,
            )

            # Source code link
            if source_code_uri and "github.com" in source_code_uri:
                lead.add_profile("github", source_code_uri)

            # Homepage
            if homepage_uri:
                lead.company_domain = homepage_uri

            # Signals
            lead.signals["rubygems_gem"] = gem_name
            lead.signals["rubygems_downloads"] = downloads
            lead.signals["rubygems_version_downloads"] = version_downloads

            if info:
                lead.bio = info[:500]

            lead.set_scraped_now()
            yield lead
