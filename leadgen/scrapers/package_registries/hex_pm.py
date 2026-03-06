"""Hex.pm scraper — finds Elixir/Erlang package maintainers.

Uses the public Hex.pm API (no auth required):
  - Search: https://hex.pm/api/packages?search={query}
  - Package detail: https://hex.pm/api/packages/{name}

Extracts maintainer/owner info, GitHub profiles, and package statistics.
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

HEX_API = "https://hex.pm/api"


class HexPmScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "hex_pm"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.PACKAGE_REGISTRY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Hex.pm: 100 requests per minute for unauthenticated
        return (50, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        seen_owners: set[str] = set()

        for kw in ctx.keywords:
            async for lead in self._search_packages(kw, limiter, seen_owners):
                yield lead

    async def _search_packages(
        self,
        query: str,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Search Hex.pm packages and extract owner/maintainer info."""
        try:
            packages = await fetch_json(
                f"{HEX_API}/packages",
                rate_limiter=limiter,
                params={
                    "search": query,
                    "sort": "downloads",
                    "page": 1,
                },
            )

            if not isinstance(packages, list):
                return

            for pkg in packages[:30]:
                if not isinstance(pkg, dict):
                    continue

                pkg_name = pkg.get("name", "") or ""
                if not pkg_name:
                    continue

                # Fetch full package detail for owners
                async for lead in self._fetch_package_detail(
                    pkg_name, pkg, limiter, seen
                ):
                    yield lead

        except Exception as e:
            logger.debug(f"Hex.pm search failed for '{query}': {e}")

    async def _fetch_package_detail(
        self,
        pkg_name: str,
        search_data: dict,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Fetch full package data including owners."""
        try:
            data = await fetch_json(
                f"{HEX_API}/packages/{pkg_name}",
                rate_limiter=limiter,
            )

            if not isinstance(data, dict):
                return

            # Package metadata from search or detail
            downloads = data.get("downloads", {}) or {}
            if isinstance(downloads, dict):
                total_downloads = downloads.get("all", 0)
                recent_downloads = downloads.get("recent", 0)
            else:
                total_downloads = downloads if isinstance(downloads, int) else 0
                recent_downloads = 0

            description = (
                search_data.get("meta", {}).get("description", "")
                or data.get("meta", {}).get("description", "")
                or ""
            )

            meta = data.get("meta", {}) or {}
            links = meta.get("links", {}) or {}
            licenses = meta.get("licenses", []) or []
            license_name = ", ".join(licenses) if isinstance(licenses, list) else ""

            # Releases for version count
            releases = data.get("releases", []) or []
            version_count = len(releases)
            latest_version = (
                releases[0].get("version", "") if releases else ""
            )

            # Owners
            owners = data.get("owners", []) or []

            # Also try the owners endpoint
            if not owners:
                owners = await self._fetch_owners(pkg_name, limiter)

            for owner in owners:
                if not isinstance(owner, dict):
                    continue

                username = owner.get("username", "") or ""
                email = owner.get("email", "") or ""
                full_name = owner.get("full_name", "") or username
                owner_url = owner.get("url", "") or ""

                if not username and not full_name:
                    continue

                dedup_key = (username or full_name).lower()
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                lead = Lead(
                    full_name=full_name,
                    email=email,
                    source_platforms=["hex_pm"],
                    tags=["hex-pm-owner", "elixir-developer"],
                )

                # Parse name
                parts = full_name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                # Hex.pm profile
                if username:
                    lead.add_profile(
                        "hex_pm",
                        f"https://hex.pm/users/{username}",
                        username,
                    )

                # Links from package metadata
                for link_name, link_url in links.items():
                    if not link_url:
                        continue
                    link_lower = link_name.lower()
                    if "github" in link_lower or "github.com" in link_url:
                        lead.add_profile("github", link_url)
                        gh_match = re.search(
                            r"github\.com/([a-zA-Z0-9_-]+)", link_url
                        )
                        if gh_match:
                            lead.add_profile(
                                "github",
                                f"https://github.com/{gh_match.group(1)}",
                                gh_match.group(1),
                            )
                    elif "homepage" in link_lower or "website" in link_lower:
                        if not lead.company_domain:
                            lead.company_domain = link_url

                # Signals
                lead.signals["hex_pm_package"] = pkg_name
                lead.signals["hex_pm_total_downloads"] = total_downloads
                lead.signals["hex_pm_recent_downloads"] = recent_downloads
                lead.signals["hex_pm_version_count"] = version_count
                lead.signals["hex_pm_latest_version"] = latest_version
                lead.signals["hex_pm_license"] = license_name

                if description:
                    lead.bio = description[:500]

                if total_downloads >= 1_000_000:
                    lead.tags.append("popular-package")
                if version_count >= 30:
                    lead.tags.append("prolific-maintainer")
                elif version_count >= 10:
                    lead.tags.append("active-maintainer")

                lead.set_scraped_now()
                yield lead

        except Exception as e:
            logger.debug(f"Hex.pm package detail failed for '{pkg_name}': {e}")

    async def _fetch_owners(
        self, pkg_name: str, limiter: RateLimiter
    ) -> list[dict]:
        """Fetch owners from the dedicated owners endpoint."""
        try:
            data = await fetch_json(
                f"{HEX_API}/packages/{pkg_name}/owners",
                rate_limiter=limiter,
            )
            return data if isinstance(data, list) else []
        except Exception:
            return []
