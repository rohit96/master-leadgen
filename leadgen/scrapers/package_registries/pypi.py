"""PyPI scraper — finds Python package authors and maintainers.

Uses the PyPI JSON API for package details (no auth required) and falls
back to browser scraping for search results since PyPI has no search API.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

PYPI_JSON_API = "https://pypi.org/pypi"
PYPI_SEARCH = "https://pypi.org/search/"


class PypiScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "pypi"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.PACKAGE_REGISTRY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (20, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        queries = list(ctx.keywords)
        for company in ctx.company_names:
            if company not in queries:
                queries.append(company)

        for query in queries[:10]:
            # First, search PyPI to find package names
            package_names = await self._search_packages(query, limiter)

            # Then fetch detailed metadata for each package
            seen_authors: set[str] = set()
            for pkg_name in package_names[:20]:
                async for lead in self._fetch_package_author(
                    pkg_name, limiter, seen_authors
                ):
                    yield lead

    async def _search_packages(
        self, query: str, limiter: RateLimiter
    ) -> list[str]:
        """Search PyPI for packages matching the query.

        PyPI does not have a JSON search API, so we scrape the HTML search page.
        """
        search_url = f"{PYPI_SEARCH}?q={quote_plus(query)}"
        package_names: list[str] = []

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(2)

                # Package result links: a[class*="package-snippet"]
                result_links = await page.query_selector_all(
                    'a[class*="package-snippet"], '
                    'a[href*="/project/"]'
                )

                seen: set[str] = set()

                for link in result_links[:30]:
                    href = await link.get_attribute("href") or ""
                    # Extract package name from /project/{name}/
                    match = re.search(r"/project/([^/]+)/?", href)
                    if match:
                        pkg_name = match.group(1)
                        if pkg_name not in seen:
                            seen.add(pkg_name)
                            package_names.append(pkg_name)

        except Exception as e:
            logger.warning(f"PyPI search failed for '{query}': {e}")

            # Fallback: try the query as a direct package name
            package_names.append(query.replace(" ", "-").lower())

        return package_names

    async def _fetch_package_author(
        self, package_name: str, limiter: RateLimiter, seen_authors: set[str]
    ) -> AsyncIterator[Lead]:
        """Fetch package metadata from PyPI JSON API and extract author info."""
        url = f"{PYPI_JSON_API}/{quote_plus(package_name)}/json"

        try:
            data = await fetch_json(url, rate_limiter=limiter)
        except Exception as e:
            logger.debug(f"PyPI package fetch failed for {package_name}: {e}")
            return

        if not isinstance(data, dict):
            return

        info = data.get("info", {})
        if not info:
            return

        # Author info
        author_name = (info.get("author", "") or "").strip()
        author_email = (info.get("author_email", "") or "").strip()
        maintainer = (info.get("maintainer", "") or "").strip()
        maintainer_email = (info.get("maintainer_email", "") or "").strip()

        # Package metadata
        package_display = info.get("name", package_name)
        summary = info.get("summary", "") or ""
        home_page = info.get("home_page", "") or ""
        project_url = info.get("package_url", "") or ""
        license_name = info.get("license", "") or ""
        version = info.get("version", "") or ""
        requires_python = info.get("requires_python", "") or ""

        # Project URLs (GitHub, docs, etc.)
        project_urls = info.get("project_urls", {}) or {}

        # Classifiers for tags
        classifiers = info.get("classifiers", []) or []
        keywords_str = info.get("keywords", "") or ""
        keywords = (
            [k.strip() for k in keywords_str.split(",") if k.strip()]
            if keywords_str
            else []
        )

        # Release history for activity signals
        releases = data.get("releases", {})
        release_count = len(releases)

        # Parse author_email field -- may contain multiple entries
        # Format can be: "Name <email>" or "email" or "Name <email>, Name2 <email2>"
        author_entries = self._parse_email_field(author_email, author_name)
        maintainer_entries = self._parse_email_field(maintainer_email, maintainer)

        # Combine and deduplicate
        all_entries: list[dict[str, str]] = []
        seen_keys: set[str] = set()

        for entry in author_entries + maintainer_entries:
            key = (entry.get("email", "") or entry.get("name", "")).lower()
            if key and key not in seen_keys:
                seen_keys.add(key)
                all_entries.append(entry)

        # If we still have no entries but have a name, create one
        if not all_entries and author_name:
            all_entries.append({"name": author_name, "email": ""})

        for entry in all_entries:
            name = entry.get("name", "")
            email = entry.get("email", "")

            if not name and not email:
                continue

            if not name and email:
                # Use email local part as fallback name
                name = (
                    email.split("@")[0]
                    .replace(".", " ")
                    .replace("_", " ")
                    .title()
                )

            # Skip generic/org entries
            if name.lower() in ("unknown", "none", "", "n/a"):
                continue

            dedup_key = f"{name.lower()}|{email.lower()}" if email else name.lower()
            if dedup_key in seen_authors:
                continue
            seen_authors.add(dedup_key)

            lead = Lead(
                full_name=name,
                email=email,
                title="Python Package Author",
                bio=f"Author of {package_display}: {summary}"[:500],
                source_platforms=["pypi"],
                tags=["developer", "python", "pypi-author", "open-source"],
            )

            # Parse name
            parts = name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

            # PyPI package page
            if project_url:
                lead.add_profile("pypi_package", project_url)
            else:
                lead.add_profile(
                    "pypi_package",
                    f"https://pypi.org/project/{package_display}/",
                )

            # Project URLs -- extract social/repo links
            for url_name, url_value in project_urls.items():
                if not url_value:
                    continue
                url_lower = (url_name or "").lower()
                val_lower = url_value.lower()

                if "github" in url_lower or "github.com" in val_lower:
                    lead.add_profile("github_repo", url_value)
                    gh_match = re.search(
                        r"github\.com/([a-zA-Z0-9_-]+)", url_value
                    )
                    if gh_match:
                        gh_user = gh_match.group(1)
                        lead.add_profile(
                            "github",
                            f"https://github.com/{gh_user}",
                            gh_user,
                        )
                elif "twitter" in url_lower or "twitter.com" in val_lower or "x.com" in val_lower:
                    lead.add_profile("twitter", url_value)
                elif "linkedin" in url_lower or "linkedin.com" in val_lower:
                    lead.add_profile("linkedin", url_value)
                elif "documentation" in url_lower or "docs" in url_lower:
                    lead.signals["docs_url"] = url_value
                elif "homepage" in url_lower or "home" in url_lower:
                    if not lead.company_domain:
                        lead.company_domain = url_value
                    lead.add_profile("website", url_value)

            # Homepage
            if home_page:
                if "github.com" in home_page:
                    lead.add_profile("github_repo", home_page)
                    gh_match = re.search(
                        r"github\.com/([a-zA-Z0-9_-]+)", home_page
                    )
                    if gh_match:
                        gh_user = gh_match.group(1)
                        lead.add_profile(
                            "github",
                            f"https://github.com/{gh_user}",
                            gh_user,
                        )
                elif not lead.company_domain:
                    lead.company_domain = home_page

            # Signals
            lead.signals["pypi_package"] = package_display
            lead.signals["pypi_version"] = version
            lead.signals["package_summary"] = summary[:200]
            lead.signals["release_count"] = release_count

            if license_name:
                lead.signals["license"] = license_name[:100]
            if requires_python:
                lead.signals["requires_python"] = requires_python

            if keywords:
                lead.signals["package_keywords"] = "; ".join(keywords[:10])
                for kw in keywords[:5]:
                    lead.tags.append(f"tech:{kw.lower()}")

            # Tags from classifiers
            for classifier in classifiers:
                cl = classifier.lower()
                if "machine learning" in cl or "artificial intelligence" in cl:
                    if "ai-ml" not in lead.tags:
                        lead.tags.append("ai-ml")
                elif "web" in cl and "framework" in cl:
                    if "web-framework" not in lead.tags:
                        lead.tags.append("web-framework")
                elif "scientific" in cl or "science" in cl:
                    if "scientific" not in lead.tags:
                        lead.tags.append("scientific")
                elif "data" in cl and ("analysis" in cl or "processing" in cl):
                    if "data-engineering" not in lead.tags:
                        lead.tags.append("data-engineering")

            # Activity level
            if release_count >= 100:
                lead.tags.append("prolific-author")
            elif release_count >= 20:
                lead.tags.append("active-author")

            lead.set_scraped_now()
            yield lead

    def _parse_email_field(
        self, email_field: str, name_fallback: str = ""
    ) -> list[dict[str, str]]:
        """Parse PyPI author_email / maintainer_email fields.

        These can be in several formats:
        - "user@example.com"
        - "Name <user@example.com>"
        - "Name1 <a@b.com>, Name2 <c@d.com>"
        - "" (empty)
        """
        entries: list[dict[str, str]] = []

        if not email_field:
            if name_fallback:
                entries.append({"name": name_fallback, "email": ""})
            return entries

        # Split by comma for multiple entries
        parts = re.split(r",\s*(?=[^<]*(?:<|$))", email_field)

        for part in parts:
            part = part.strip()
            if not part:
                continue

            # Try "Name <email>" format
            match = re.match(r"^(.+?)\s*<([^>]+)>$", part)
            if match:
                name = match.group(1).strip().strip('"').strip("'")
                email = match.group(2).strip()
                entries.append({"name": name, "email": email})
            elif "@" in part:
                # Plain email
                entries.append({
                    "name": (
                        name_fallback
                        or part.split("@")[0].replace(".", " ").title()
                    ),
                    "email": part.strip(),
                })
            else:
                # Just a name
                entries.append({"name": part, "email": ""})

        return entries
