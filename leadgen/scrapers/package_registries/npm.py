"""npm registry scraper — finds package maintainers and authors.

Uses the npm public registry API (no authentication required) to search
packages and extract maintainer information including names and emails.
"""
from __future__ import annotations

import logging
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

NPM_SEARCH_API = "https://registry.npmjs.org/-/v1/search"
NPM_PACKAGE_API = "https://registry.npmjs.org"


class NpmScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "npm"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.PACKAGE_REGISTRY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (30, 60.0)  # npm registry is generous with rate limits

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        queries = list(ctx.keywords)
        for company in ctx.company_names:
            if company not in queries:
                queries.append(company)

        for query in queries[:15]:
            async for lead in self._search_packages(query, limiter):
                yield lead

    async def _search_packages(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search npm for packages and extract maintainer info."""
        params = {
            "text": query,
            "size": 50,
        }

        try:
            data = await fetch_json(
                NPM_SEARCH_API,
                params=params,
                rate_limiter=limiter,
            )
        except Exception as e:
            logger.warning(f"npm search failed for '{query}': {e}")
            return

        objects = data.get("objects", [])
        if not objects:
            return

        # Collect unique maintainers from search results, then fetch details
        seen_maintainers: set[str] = set()
        packages_to_fetch: list[tuple[str, dict]] = []

        for obj in objects:
            pkg = obj.get("package", {})
            if not pkg:
                continue

            pkg_name = pkg.get("name", "")
            if not pkg_name:
                continue

            # Quick extraction from search results
            author = pkg.get("author", {}) or {}
            maintainers = pkg.get("maintainers", []) or []
            publisher = pkg.get("publisher", {}) or {}

            # Yield from search results first (lightweight)
            for maintainer in maintainers:
                if not isinstance(maintainer, dict):
                    continue
                username = maintainer.get("username", "") or ""
                email = maintainer.get("email", "") or ""

                dedup_key = (username or email).lower()
                if not dedup_key or dedup_key in seen_maintainers:
                    continue
                seen_maintainers.add(dedup_key)

                # We need the full package data for more info
                packages_to_fetch.append((pkg_name, maintainer))

        # Fetch detailed package data for richer lead info
        for pkg_name, basic_maintainer in packages_to_fetch[:30]:
            try:
                lead = await self._fetch_package_details(
                    pkg_name, basic_maintainer, limiter
                )
                if lead:
                    yield lead
            except Exception as e:
                logger.debug(f"npm package detail fetch failed for {pkg_name}: {e}")

    async def _fetch_package_details(
        self, package_name: str, basic_maintainer: dict, limiter: RateLimiter
    ) -> Lead | None:
        """Fetch detailed package info and build a lead from maintainer data."""
        url = f"{NPM_PACKAGE_API}/{quote_plus(package_name)}"

        try:
            data = await fetch_json(url, rate_limiter=limiter)
        except Exception:
            # Fall back to basic info
            return self._build_lead_from_basic(basic_maintainer, package_name)

        if not isinstance(data, dict):
            return self._build_lead_from_basic(basic_maintainer, package_name)

        # Get the latest version's metadata
        dist_tags = data.get("dist-tags", {})
        latest_version = dist_tags.get("latest", "")
        versions = data.get("versions", {})
        latest_data = versions.get(latest_version, {}) if latest_version else {}

        # Author from package.json
        author = latest_data.get("author", data.get("author", {})) or {}
        if isinstance(author, str):
            author = self._parse_author_string(author)

        # Maintainers from detailed data
        maintainers = data.get("maintainers", []) or []

        # Match our basic_maintainer to the full data
        target_username = basic_maintainer.get("username", "")
        target_email = basic_maintainer.get("email", "")

        # Try to find richer data for this maintainer
        full_name = ""
        email = target_email

        # Check if this maintainer is the author
        author_email = author.get("email", "") if isinstance(author, dict) else ""
        author_name = author.get("name", "") if isinstance(author, dict) else ""
        author_url = author.get("url", "") if isinstance(author, dict) else ""

        if author_email and author_email == target_email:
            full_name = author_name
        elif author_name and not full_name:
            # Check maintainers list for matching username
            for m in maintainers:
                if isinstance(m, dict) and m.get("username") == target_username:
                    email = m.get("email", email)
                    break
            # Use author name if it seems like the same person
            if len(maintainers) <= 2:
                full_name = author_name

        if not full_name:
            full_name = target_username

        # Repository info
        repository = latest_data.get("repository", data.get("repository", {})) or {}
        repo_url = ""
        if isinstance(repository, dict):
            repo_url = repository.get("url", "")
        elif isinstance(repository, str):
            repo_url = repository

        # Clean repo URL
        if repo_url:
            repo_url = repo_url.replace("git+", "").replace("git://", "https://")
            repo_url = re.sub(r"\.git$", "", repo_url)
            if repo_url.startswith("ssh://"):
                repo_url = repo_url.replace("ssh://", "https://")

        # Homepage
        homepage = latest_data.get("homepage", data.get("homepage", "")) or ""

        # Keywords / tags
        keywords = latest_data.get("keywords", data.get("keywords", [])) or []

        # Package stats
        description = data.get("description", "") or ""
        license_info = latest_data.get("license", "") or ""
        if isinstance(license_info, dict):
            license_info = license_info.get("type", "")

        lead = Lead(
            full_name=full_name,
            email=email,
            title="npm Package Maintainer",
            bio=f"Maintains {package_name}: {description}"[:500],
            source_platforms=["npm"],
            tags=["developer", "npm-maintainer", "open-source"],
        )

        # Parse name
        parts = full_name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # npm profile
        if target_username:
            lead.add_profile(
                "npm",
                f"https://www.npmjs.com/~{target_username}",
                target_username,
            )

        # GitHub repo link
        if repo_url and "github.com" in repo_url:
            lead.add_profile("github_repo", repo_url)
            # Extract GitHub username from repo URL
            gh_match = re.search(r"github\.com/([a-zA-Z0-9_-]+)", repo_url)
            if gh_match:
                gh_user = gh_match.group(1)
                lead.add_profile("github", f"https://github.com/{gh_user}", gh_user)

        # Homepage / website
        if homepage:
            if "github.com" not in homepage:
                lead.company_domain = homepage
            lead.add_profile("website", homepage)

        # Author URL
        if author_url:
            if "github.com" in author_url:
                lead.add_profile("github", author_url)
            elif "twitter.com" in author_url or "x.com" in author_url:
                lead.add_profile("twitter", author_url)
            else:
                if not lead.company_domain:
                    lead.company_domain = author_url

        # Signals
        lead.signals["npm_package"] = package_name
        lead.signals["npm_username"] = target_username
        lead.signals["package_description"] = description[:200]

        if license_info:
            lead.signals["license"] = license_info

        if keywords:
            lead.signals["package_keywords"] = "; ".join(keywords[:10])
            for kw in keywords[:5]:
                lead.tags.append(f"tech:{kw.lower()}")

        # Count total versions as a proxy for activity
        version_count = len(versions)
        lead.signals["npm_version_count"] = version_count

        if version_count >= 50:
            lead.tags.append("prolific-maintainer")
        elif version_count >= 10:
            lead.tags.append("active-maintainer")

        lead.set_scraped_now()
        return lead

    def _build_lead_from_basic(self, maintainer: dict, package_name: str) -> Lead | None:
        """Build a minimal lead from search-result maintainer data."""
        username = maintainer.get("username", "")
        email = maintainer.get("email", "")

        if not username and not email:
            return None

        lead = Lead(
            full_name=username or email.split("@")[0],
            email=email,
            title="npm Package Maintainer",
            bio=f"Maintains {package_name}",
            source_platforms=["npm"],
            tags=["developer", "npm-maintainer"],
        )

        if username:
            lead.add_profile(
                "npm",
                f"https://www.npmjs.com/~{username}",
                username,
            )

        lead.signals["npm_package"] = package_name
        lead.signals["npm_username"] = username
        lead.set_scraped_now()
        return lead

    def _parse_author_string(self, author_str: str) -> dict:
        """Parse author string like 'Name <email> (url)' into a dict."""
        result: dict[str, str] = {}

        # Extract email
        email_match = re.search(r"<([^>]+)>", author_str)
        if email_match:
            result["email"] = email_match.group(1)
            author_str = author_str.replace(email_match.group(0), "")

        # Extract URL
        url_match = re.search(r"\(([^)]+)\)", author_str)
        if url_match:
            result["url"] = url_match.group(1)
            author_str = author_str.replace(url_match.group(0), "")

        # Remaining text is the name
        name = author_str.strip()
        if name:
            result["name"] = name

        return result
