"""NuGet.org scraper — finds .NET package authors and owners.

Uses the public NuGet V3 API (no auth required):
  - Search: https://azuresearch-usnc.nuget.org/query?q={query}
  - Package metadata: https://api.nuget.org/v3/registration5-gz-semver2/{id}/index.json

Extracts author names, project URLs, and package statistics.
"""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

NUGET_SEARCH_API = "https://azuresearch-usnc.nuget.org/query"
NUGET_REGISTRATION_API = "https://api.nuget.org/v3/registration5-gz-semver2"


class NuGetScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "nuget"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.PACKAGE_REGISTRY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # NuGet API is quite generous
        return (30, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        seen_authors: set[str] = set()

        for kw in ctx.keywords:
            async for lead in self._search_packages(kw, limiter, seen_authors):
                yield lead

    async def _search_packages(
        self,
        query: str,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Search NuGet packages and extract author metadata."""
        try:
            data = await fetch_json(
                NUGET_SEARCH_API,
                rate_limiter=limiter,
                params={
                    "q": query,
                    "take": 50,
                    "prerelease": "false",
                    "semVerLevel": "2.0.0",
                },
            )

            if not isinstance(data, dict):
                return

            packages = data.get("data", [])
            if not isinstance(packages, list):
                return

            for pkg in packages:
                if not isinstance(pkg, dict):
                    continue

                pkg_id = pkg.get("id", "") or ""
                if not pkg_id:
                    continue

                # Authors (can be a list or comma-separated string)
                authors_raw = pkg.get("authors", []) or []
                if isinstance(authors_raw, str):
                    author_names = [a.strip() for a in authors_raw.split(",") if a.strip()]
                elif isinstance(authors_raw, list):
                    author_names = [str(a).strip() for a in authors_raw if a]
                else:
                    continue

                # Package metadata
                description = pkg.get("description", "") or ""
                summary = pkg.get("summary", "") or ""
                total_downloads = pkg.get("totalDownloads", 0)
                project_url = pkg.get("projectUrl", "") or ""
                license_url = pkg.get("licenseUrl", "") or ""
                icon_url = pkg.get("iconUrl", "") or ""
                tags = pkg.get("tags", []) or []
                versions = pkg.get("versions", []) or []
                version_count = len(versions)
                latest_version = pkg.get("version", "") or ""

                # Owners (separate from authors)
                owners = pkg.get("owners", []) or []
                if isinstance(owners, str):
                    owners = [o.strip() for o in owners.split(",") if o.strip()]

                for author_name in author_names:
                    if not author_name or len(author_name) < 2:
                        continue

                    # Skip company/org names that are clearly not people
                    if author_name.lower() in (
                        "microsoft", "google", "amazon", ".net foundation",
                        "the .net foundation", "jetbrains",
                    ):
                        continue

                    dedup_key = author_name.lower()
                    if dedup_key in seen:
                        continue
                    seen.add(dedup_key)

                    lead = Lead(
                        full_name=author_name,
                        source_platforms=["nuget"],
                        tags=["nuget-author", "dotnet-developer"],
                    )

                    # Parse name
                    parts = author_name.split(None, 1)
                    lead.first_name = parts[0] if parts else ""
                    lead.last_name = parts[1] if len(parts) > 1 else ""

                    # NuGet package page
                    lead.add_profile(
                        "nuget",
                        f"https://www.nuget.org/packages/{pkg_id}",
                        pkg_id,
                    )

                    # NuGet owner profile (if author matches an owner)
                    for owner in owners:
                        if isinstance(owner, str) and owner.lower() == dedup_key:
                            lead.add_profile(
                                "nuget_profile",
                                f"https://www.nuget.org/profiles/{owner}",
                                owner,
                            )
                            break

                    # Project URL
                    if project_url:
                        if "github.com" in project_url:
                            lead.add_profile("github", project_url)
                            # Extract GitHub username
                            import re
                            gh_match = re.search(
                                r"github\.com/([a-zA-Z0-9_-]+)", project_url
                            )
                            if gh_match:
                                gh_user = gh_match.group(1)
                                lead.add_profile(
                                    "github",
                                    f"https://github.com/{gh_user}",
                                    gh_user,
                                )
                        else:
                            lead.company_domain = project_url

                    # Signals
                    lead.signals["nuget_package"] = pkg_id
                    lead.signals["nuget_downloads"] = total_downloads
                    lead.signals["nuget_version_count"] = version_count
                    lead.signals["nuget_latest_version"] = latest_version

                    if isinstance(tags, list) and tags:
                        lead.signals["nuget_tags"] = "; ".join(
                            str(t) for t in tags[:10]
                        )

                    # Bio from description/summary
                    bio_text = summary or description
                    if bio_text:
                        lead.bio = bio_text[:500]

                    # Tag prolific maintainers
                    if version_count >= 50:
                        lead.tags.append("prolific-maintainer")
                    elif version_count >= 10:
                        lead.tags.append("active-maintainer")

                    if total_downloads >= 1_000_000:
                        lead.tags.append("popular-package")

                    lead.set_scraped_now()
                    yield lead

        except Exception as e:
            logger.debug(f"NuGet search failed for '{query}': {e}")
