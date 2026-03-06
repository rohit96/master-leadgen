"""pub.dev scraper — finds Dart/Flutter package publishers.

Uses the public pub.dev API (no auth required):
  - Search: https://pub.dev/api/search?q={query}
  - Package detail: https://pub.dev/api/packages/{name}
  - Publisher info: https://pub.dev/api/packages/{name}/publisher

Extracts publisher info, author data, and package statistics.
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

PUB_DEV_API = "https://pub.dev/api"


class PubDevScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "pub_dev"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.PACKAGE_REGISTRY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # pub.dev: be respectful
        return (20, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        seen_publishers: set[str] = set()

        for kw in ctx.keywords:
            async for lead in self._search_packages(kw, limiter, seen_publishers):
                yield lead

    async def _search_packages(
        self,
        query: str,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Search pub.dev packages and extract publisher/author info."""
        try:
            data = await fetch_json(
                f"{PUB_DEV_API}/search",
                rate_limiter=limiter,
                params={"q": query},
            )

            if not isinstance(data, dict):
                return

            packages = data.get("packages", [])
            if not isinstance(packages, list):
                return

            for pkg_entry in packages[:30]:
                if not isinstance(pkg_entry, dict):
                    continue

                pkg_name = pkg_entry.get("package", "") or ""
                if not pkg_name:
                    continue

                # Fetch full package details
                async for lead in self._fetch_package_detail(
                    pkg_name, limiter, seen
                ):
                    yield lead

        except Exception as e:
            logger.debug(f"pub.dev search failed for '{query}': {e}")

    async def _fetch_package_detail(
        self,
        pkg_name: str,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Fetch package detail and extract author/publisher info."""
        try:
            data = await fetch_json(
                f"{PUB_DEV_API}/packages/{pkg_name}",
                rate_limiter=limiter,
            )

            if not isinstance(data, dict):
                return

            # Latest version pubspec
            latest = data.get("latest", {}) or {}
            pubspec = latest.get("pubspec", {}) or {}
            version = latest.get("version", "") or ""

            pkg_description = pubspec.get("description", "") or ""
            homepage = pubspec.get("homepage", "") or ""
            repository = pubspec.get("repository", "") or ""
            issue_tracker = pubspec.get("issue_tracker", "") or ""
            author_field = pubspec.get("author", "") or ""
            authors_field = pubspec.get("authors", []) or []

            # Publisher info (verified publishers)
            publisher_id = ""
            publisher_data = data.get("publisher", {}) or {}
            if not publisher_data:
                # Try fetching publisher separately
                publisher_data = await self._fetch_publisher(pkg_name, limiter)

            if isinstance(publisher_data, dict):
                publisher_id = publisher_data.get("publisherId", "") or ""

            # Versions count
            versions = data.get("versions", []) or []
            version_count = len(versions)

            # Score from metrics
            score_data = await self._fetch_score(pkg_name, limiter)
            likes = 0
            pub_points = 0
            popularity = 0.0
            if isinstance(score_data, dict):
                likes = score_data.get("likeCount", 0)
                score_card = score_data.get("scoreCard", {}) or {}
                pub_points = score_card.get("grantedPubPoints", 0)
                popularity_score = score_card.get("popularityScore", 0)
                popularity = (
                    popularity_score
                    if isinstance(popularity_score, (int, float))
                    else 0.0
                )

            # Parse authors
            author_entries: list[dict[str, str]] = []

            # Parse "author" field (format: "Name <email>")
            if author_field:
                entry = self._parse_author_string(author_field)
                if entry:
                    author_entries.append(entry)

            # Parse "authors" list
            if isinstance(authors_field, list):
                for a in authors_field:
                    if isinstance(a, str) and a.strip():
                        entry = self._parse_author_string(a.strip())
                        if entry:
                            author_entries.append(entry)

            # If no author data, use publisher ID as the identity
            if not author_entries and publisher_id:
                author_entries.append({"name": publisher_id, "email": ""})

            # If still nothing, try to extract from repository URL
            if not author_entries and repository and "github.com" in repository:
                gh_match = re.search(
                    r"github\.com/([a-zA-Z0-9_-]+)", repository
                )
                if gh_match:
                    author_entries.append({
                        "name": gh_match.group(1),
                        "email": "",
                    })

            for entry in author_entries:
                name = entry.get("name", "")
                email = entry.get("email", "")

                if not name:
                    continue

                dedup_key = (
                    f"{name.lower()}|{email.lower()}"
                    if email
                    else name.lower()
                )
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                lead = Lead(
                    full_name=name,
                    email=email,
                    source_platforms=["pub_dev"],
                    tags=["pub-dev-author", "dart-developer"],
                )

                # Parse name
                parts = name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                # pub.dev package page
                lead.add_profile(
                    "pub_dev",
                    f"https://pub.dev/packages/{pkg_name}",
                    pkg_name,
                )

                # Publisher page
                if publisher_id:
                    lead.add_profile(
                        "pub_dev_publisher",
                        f"https://pub.dev/publishers/{publisher_id}",
                        publisher_id,
                    )
                    lead.tags.append("verified-publisher")

                # Repository / GitHub
                repo_url = repository or homepage
                if repo_url and "github.com" in repo_url:
                    lead.add_profile("github", repo_url)
                    gh_match = re.search(
                        r"github\.com/([a-zA-Z0-9_-]+)", repo_url
                    )
                    if gh_match:
                        gh_user = gh_match.group(1)
                        lead.add_profile(
                            "github",
                            f"https://github.com/{gh_user}",
                            gh_user,
                        )

                # Homepage
                if homepage and "github.com" not in homepage:
                    lead.company_domain = homepage

                # Signals
                lead.signals["pub_dev_package"] = pkg_name
                lead.signals["pub_dev_version"] = version
                lead.signals["pub_dev_version_count"] = version_count
                lead.signals["pub_dev_likes"] = likes
                lead.signals["pub_dev_pub_points"] = pub_points
                lead.signals["pub_dev_popularity"] = popularity

                if publisher_id:
                    lead.signals["pub_dev_publisher"] = publisher_id

                if pkg_description:
                    lead.bio = pkg_description[:500]

                # Flutter tag
                dependencies = pubspec.get("dependencies", {}) or {}
                if "flutter" in dependencies or "flutter" in pkg_name.lower():
                    lead.tags.append("flutter-developer")

                if likes >= 500:
                    lead.tags.append("popular-package")
                if version_count >= 30:
                    lead.tags.append("prolific-maintainer")
                elif version_count >= 10:
                    lead.tags.append("active-maintainer")

                lead.set_scraped_now()
                yield lead

        except Exception as e:
            logger.debug(f"pub.dev package detail failed for '{pkg_name}': {e}")

    async def _fetch_publisher(
        self, pkg_name: str, limiter: RateLimiter
    ) -> dict | None:
        """Fetch publisher info for a package."""
        try:
            data = await fetch_json(
                f"{PUB_DEV_API}/packages/{pkg_name}/publisher",
                rate_limiter=limiter,
            )
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    async def _fetch_score(
        self, pkg_name: str, limiter: RateLimiter
    ) -> dict | None:
        """Fetch package score/metrics."""
        try:
            data = await fetch_json(
                f"{PUB_DEV_API}/packages/{pkg_name}/score",
                rate_limiter=limiter,
            )
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _parse_author_string(self, author_str: str) -> dict[str, str] | None:
        """Parse 'Name <email>' format into a dict."""
        if not author_str:
            return None

        # Try "Name <email>" format
        match = re.match(r"^(.+?)\s*<([^>]+)>$", author_str.strip())
        if match:
            return {
                "name": match.group(1).strip(),
                "email": match.group(2).strip(),
            }

        # Plain email
        if "@" in author_str:
            return {
                "name": author_str.split("@")[0].replace(".", " ").title(),
                "email": author_str.strip(),
            }

        # Just a name
        return {"name": author_str.strip(), "email": ""}
