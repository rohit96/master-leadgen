"""Packagist.org scraper — finds PHP package maintainers.

Uses the public Packagist API (no auth required):
  - Search: https://packagist.org/search.json?q={query}
  - Package detail: https://packagist.org/packages/{vendor}/{name}.json

Extracts maintainer names, GitHub profiles, and package statistics.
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

PACKAGIST_API = "https://packagist.org"


class PackagistScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "packagist"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.PACKAGE_REGISTRY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Packagist is generous but be polite
        return (20, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        seen_maintainers: set[str] = set()

        for kw in ctx.keywords:
            async for lead in self._search_packages(kw, limiter, seen_maintainers):
                yield lead

    async def _search_packages(
        self,
        query: str,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Search Packagist packages and extract maintainer info."""
        try:
            data = await fetch_json(
                f"{PACKAGIST_API}/search.json",
                rate_limiter=limiter,
                params={"q": query, "per_page": 30},
            )

            if not isinstance(data, dict):
                return

            results = data.get("results", [])
            if not isinstance(results, list):
                return

            for result in results:
                if not isinstance(result, dict):
                    continue

                pkg_name = result.get("name", "") or ""
                if not pkg_name or "/" not in pkg_name:
                    continue

                description = result.get("description", "") or ""
                url = result.get("url", "") or ""
                repository = result.get("repository", "") or ""
                downloads = result.get("downloads", 0)
                favers = result.get("favers", 0)

                # Fetch detailed package info for maintainers
                async for lead in self._fetch_package_detail(
                    pkg_name=pkg_name,
                    description=description,
                    repository=repository,
                    downloads=downloads,
                    favers=favers,
                    limiter=limiter,
                    seen=seen,
                ):
                    yield lead

        except Exception as e:
            logger.debug(f"Packagist search failed for '{query}': {e}")

    async def _fetch_package_detail(
        self,
        pkg_name: str,
        description: str,
        repository: str,
        downloads: int,
        favers: int,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Fetch package detail and extract maintainer info."""
        try:
            data = await fetch_json(
                f"{PACKAGIST_API}/packages/{pkg_name}.json",
                rate_limiter=limiter,
            )

            if not isinstance(data, dict):
                return

            package = data.get("package", {})
            if not isinstance(package, dict):
                return

            maintainers = package.get("maintainers", []) or []
            versions = package.get("versions", {}) or {}

            # Get latest version metadata
            latest_version_data: dict = {}
            for ver_key in sorted(versions.keys(), reverse=True):
                ver_data = versions.get(ver_key, {})
                if isinstance(ver_data, dict) and not ver_key.startswith("dev-"):
                    latest_version_data = ver_data
                    break

            # Fallback to dev-master if no stable version
            if not latest_version_data and "dev-master" in versions:
                latest_version_data = versions["dev-master"]

            # Authors from version metadata
            authors = (
                latest_version_data.get("authors", []) or []
                if latest_version_data
                else []
            )

            # License
            license_list = (
                latest_version_data.get("license", []) or []
                if latest_version_data
                else []
            )
            license_name = (
                ", ".join(license_list)
                if isinstance(license_list, list)
                else str(license_list)
            )

            # Process maintainers first (have usernames)
            for maintainer in maintainers:
                if not isinstance(maintainer, dict):
                    continue

                username = maintainer.get("name", "") or ""
                avatar_url = maintainer.get("avatar_url", "") or ""

                if not username:
                    continue

                dedup_key = username.lower()
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                # Try to find matching author record for email/name
                author_email = ""
                author_homepage = ""
                author_full_name = username
                for author in authors:
                    if not isinstance(author, dict):
                        continue
                    # Match by name similarity
                    a_name = author.get("name", "") or ""
                    a_email = author.get("email", "") or ""
                    a_homepage = author.get("homepage", "") or ""
                    if a_name.lower() == username.lower() or (
                        a_name and username.lower() in a_name.lower()
                    ):
                        author_email = a_email
                        author_homepage = a_homepage
                        author_full_name = a_name
                        break

                lead = Lead(
                    full_name=author_full_name,
                    email=author_email,
                    source_platforms=["packagist"],
                    tags=["packagist-maintainer", "php-developer"],
                )

                # Parse name
                parts = author_full_name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                # Packagist profile
                lead.add_profile(
                    "packagist",
                    f"{PACKAGIST_API}/packages/{pkg_name}",
                    username,
                )

                # GitHub from repository URL
                if repository and "github.com" in repository:
                    lead.add_profile("github", repository)
                    gh_match = re.search(
                        r"github\.com/([a-zA-Z0-9_-]+)", repository
                    )
                    if gh_match:
                        gh_user = gh_match.group(1)
                        lead.add_profile(
                            "github",
                            f"https://github.com/{gh_user}",
                            gh_user,
                        )

                # Author homepage
                if author_homepage:
                    if "github.com" in author_homepage:
                        lead.add_profile("github", author_homepage)
                    elif "twitter.com" in author_homepage or "x.com" in author_homepage:
                        lead.add_profile("twitter", author_homepage)
                    else:
                        lead.company_domain = author_homepage

                # Signals
                lead.signals["packagist_package"] = pkg_name
                lead.signals["packagist_downloads"] = downloads
                lead.signals["packagist_favers"] = favers
                lead.signals["packagist_version_count"] = len(versions)
                lead.signals["packagist_license"] = license_name

                if description:
                    lead.bio = description[:500]

                if downloads >= 1_000_000:
                    lead.tags.append("popular-package")
                if len(versions) >= 50:
                    lead.tags.append("prolific-maintainer")
                elif len(versions) >= 10:
                    lead.tags.append("active-maintainer")

                lead.set_scraped_now()
                yield lead

            # Process authors not already seen (from version metadata)
            for author in authors:
                if not isinstance(author, dict):
                    continue

                a_name = author.get("name", "") or ""
                a_email = author.get("email", "") or ""
                a_homepage = author.get("homepage", "") or ""

                if not a_name:
                    continue

                dedup_key = a_name.lower()
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                lead = Lead(
                    full_name=a_name,
                    email=a_email,
                    source_platforms=["packagist"],
                    tags=["packagist-author", "php-developer"],
                )

                parts = a_name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                lead.add_profile(
                    "packagist",
                    f"{PACKAGIST_API}/packages/{pkg_name}",
                    pkg_name,
                )

                if repository and "github.com" in repository:
                    lead.add_profile("github", repository)

                if a_homepage:
                    if "github.com" in a_homepage:
                        lead.add_profile("github", a_homepage)
                    else:
                        lead.company_domain = a_homepage

                lead.signals["packagist_package"] = pkg_name
                lead.signals["packagist_downloads"] = downloads
                lead.signals["packagist_favers"] = favers

                if description:
                    lead.bio = description[:500]

                lead.set_scraped_now()
                yield lead

        except Exception as e:
            logger.debug(f"Packagist package detail failed for '{pkg_name}': {e}")
