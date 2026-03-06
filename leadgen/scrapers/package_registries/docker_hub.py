"""Docker Hub scraper — finds Docker image publishers and maintainers.

Uses the Docker Hub API (no auth required for public data):
  - Search: https://hub.docker.com/v2/search/repositories/?query={query}
  - User detail: https://hub.docker.com/v2/users/{username}/

Extracts publisher info, organization data, and image statistics.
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

DOCKER_HUB_API = "https://hub.docker.com/v2"


class DockerHubScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "docker_hub"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.PACKAGE_REGISTRY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Docker Hub: moderate rate limits for unauthenticated
        return (15, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        seen_publishers: set[str] = set()

        for kw in ctx.keywords:
            async for lead in self._search_images(kw, limiter, seen_publishers):
                yield lead

    async def _search_images(
        self,
        query: str,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Search Docker Hub images and extract publisher info."""
        try:
            data = await fetch_json(
                f"{DOCKER_HUB_API}/search/repositories/",
                rate_limiter=limiter,
                params={
                    "query": query,
                    "page_size": 50,
                    "page": 1,
                },
            )

            if not isinstance(data, dict):
                return

            results = data.get("results", [])
            if not isinstance(results, list):
                return

            for result in results:
                if not isinstance(result, dict):
                    continue

                repo_name = result.get("repo_name", "") or ""
                if not repo_name:
                    continue

                # Parse namespace (publisher) from repo_name
                # Format: "namespace/image" or "library/image" for official
                parts = repo_name.split("/", 1)
                if len(parts) == 2:
                    namespace = parts[0]
                    image_name = parts[1]
                else:
                    namespace = "library"
                    image_name = parts[0]

                # Skip official "library" images (not individual publishers)
                if namespace == "library":
                    continue

                if namespace.lower() in seen:
                    continue
                seen.add(namespace.lower())

                short_description = result.get("short_description", "") or ""
                star_count = result.get("star_count", 0)
                pull_count = result.get("pull_count", 0)
                is_automated = result.get("is_automated", False)
                is_official = result.get("is_official", False)

                # Fetch user/org detail for richer info
                user_data = await self._fetch_user_detail(namespace, limiter)

                lead = Lead(
                    full_name=namespace,
                    source_platforms=["docker_hub"],
                    tags=["docker-hub-publisher"],
                )

                if user_data:
                    full_name = user_data.get("full_name", "") or namespace
                    company = user_data.get("company", "") or ""
                    location = user_data.get("location", "") or ""
                    date_joined = user_data.get("date_joined", "") or ""
                    user_type = user_data.get("type", "") or ""
                    profile_url = user_data.get("profile_url", "") or ""

                    lead.full_name = full_name if full_name != namespace else namespace

                    # Parse name
                    name_parts = lead.full_name.split(None, 1)
                    lead.first_name = name_parts[0] if name_parts else ""
                    lead.last_name = (
                        name_parts[1] if len(name_parts) > 1 else ""
                    )

                    if company:
                        lead.company_name = company
                    if location:
                        lead.location = location

                    # Tag organization vs individual
                    if user_type == "organization":
                        lead.tags.append("docker-org")
                    else:
                        lead.tags.append("docker-user")

                    if date_joined:
                        lead.signals["docker_hub_joined"] = date_joined

                # Docker Hub profile
                lead.add_profile(
                    "docker_hub",
                    f"https://hub.docker.com/u/{namespace}",
                    namespace,
                )

                # Docker Hub repo page
                lead.add_profile(
                    "docker_hub_repo",
                    f"https://hub.docker.com/r/{repo_name}",
                    repo_name,
                )

                # Try to find GitHub link from the image description or user data
                if user_data:
                    # Some users link GitHub in their profile
                    github_link = user_data.get("github_link", "") or ""
                    if github_link:
                        lead.add_profile("github", github_link)
                    elif namespace:
                        # Common pattern: Docker Hub username = GitHub username
                        lead.add_profile(
                            "github",
                            f"https://github.com/{namespace}",
                            namespace,
                        )

                # Signals
                lead.signals["docker_hub_image"] = repo_name
                lead.signals["docker_hub_stars"] = star_count
                lead.signals["docker_hub_pulls"] = pull_count
                lead.signals["docker_hub_automated"] = is_automated
                lead.signals["docker_hub_official"] = is_official

                if short_description:
                    lead.bio = short_description[:500]

                if pull_count >= 10_000_000:
                    lead.tags.append("very-popular-image")
                elif pull_count >= 1_000_000:
                    lead.tags.append("popular-image")
                elif pull_count >= 100_000:
                    lead.tags.append("notable-image")

                lead.set_scraped_now()
                yield lead

        except Exception as e:
            logger.debug(f"Docker Hub search failed for '{query}': {e}")

    async def _fetch_user_detail(
        self, username: str, limiter: RateLimiter
    ) -> dict | None:
        """Fetch Docker Hub user/org profile."""
        try:
            data = await fetch_json(
                f"{DOCKER_HUB_API}/users/{username}/",
                rate_limiter=limiter,
            )
            return data if isinstance(data, dict) else None
        except Exception:
            return None
