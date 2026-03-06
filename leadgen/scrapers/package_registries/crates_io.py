"""crates.io scraper — finds Rust crate authors and owners.

Uses the public crates.io API (no auth required):
  - Search: https://crates.io/api/v1/crates?q={query}
  - Crate owners: https://crates.io/api/v1/crates/{name}/owners

Extracts owner/author GitHub profiles and crate statistics.
"""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

CRATES_API = "https://crates.io/api/v1"


class CratesIOScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "crates_io"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.PACKAGE_REGISTRY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # crates.io asks for max 1 request per second
        return (1, 1.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        seen_owners: set[str] = set()

        for kw in ctx.keywords:
            async for lead in self._search_crates(kw, limiter, seen_owners):
                yield lead

    async def _search_crates(
        self,
        query: str,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Search crates and extract owner info."""
        try:
            data = await fetch_json(
                f"{CRATES_API}/crates",
                rate_limiter=limiter,
                params={
                    "q": query,
                    "per_page": 30,
                    "sort": "downloads",
                },
                headers={"User-Agent": "leadgen-bot (contact: admin@example.com)"},
            )

            if not isinstance(data, dict):
                return

            crates = data.get("crates", [])
            if not isinstance(crates, list):
                return

            for crate in crates:
                if not isinstance(crate, dict):
                    continue

                crate_name = crate.get("id", "") or crate.get("name", "")
                if not crate_name:
                    continue

                downloads = crate.get("downloads", 0)
                recent_downloads = crate.get("recent_downloads", 0)
                description = crate.get("description", "") or ""
                homepage = crate.get("homepage", "") or ""
                repository = crate.get("repository", "") or ""
                max_version = crate.get("max_version", "") or ""

                # Fetch owners for this crate
                async for lead in self._fetch_crate_owners(
                    crate_name=crate_name,
                    downloads=downloads,
                    recent_downloads=recent_downloads,
                    description=description,
                    homepage=homepage,
                    repository=repository,
                    max_version=max_version,
                    limiter=limiter,
                    seen=seen,
                ):
                    yield lead

        except Exception as e:
            logger.debug(f"crates.io search failed for '{query}': {e}")

    async def _fetch_crate_owners(
        self,
        crate_name: str,
        downloads: int,
        recent_downloads: int,
        description: str,
        homepage: str,
        repository: str,
        max_version: str,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Fetch owners for a specific crate."""
        try:
            data = await fetch_json(
                f"{CRATES_API}/crates/{crate_name}/owners",
                rate_limiter=limiter,
                headers={"User-Agent": "leadgen-bot (contact: admin@example.com)"},
            )

            if not isinstance(data, dict):
                return

            users = data.get("users", [])
            if not isinstance(users, list):
                return

            for user in users:
                if not isinstance(user, dict):
                    continue

                login = user.get("login", "") or ""
                user_name = user.get("name", "") or login
                user_url = user.get("url", "") or ""
                avatar = user.get("avatar", "") or ""
                kind = user.get("kind", "") or ""  # "user" or "team"

                # Skip teams
                if kind == "team":
                    continue

                dedup_key = login.lower() if login else user_name.lower()
                if not dedup_key or dedup_key in seen:
                    continue
                seen.add(dedup_key)

                lead = Lead(
                    full_name=user_name,
                    source_platforms=["crates_io"],
                    tags=["crates-io-owner", "rust-developer"],
                )

                # Parse name
                parts = user_name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                # crates.io profile
                if login:
                    lead.add_profile(
                        "crates_io",
                        f"https://crates.io/users/{login}",
                        login,
                    )

                # GitHub profile (crates.io owners are almost always GitHub users)
                if user_url and "github.com" in user_url:
                    lead.add_profile("github", user_url, login)
                elif login:
                    lead.add_profile(
                        "github",
                        f"https://github.com/{login}",
                        login,
                    )

                # Repository link
                if repository and "github.com" in repository:
                    lead.add_profile("github", repository)

                # Homepage
                if homepage:
                    lead.company_domain = homepage

                # Signals
                lead.signals["crates_io_crate"] = crate_name
                lead.signals["crates_io_downloads"] = downloads
                lead.signals["crates_io_recent_downloads"] = recent_downloads
                lead.signals["crates_io_latest_version"] = max_version

                if description:
                    lead.bio = description[:500]

                lead.set_scraped_now()
                yield lead

        except Exception as e:
            logger.debug(f"crates.io owners fetch failed for '{crate_name}': {e}")
