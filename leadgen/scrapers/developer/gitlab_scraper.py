"""GitLab scraper — finds developers and project owners via GitLab API.

Searches GitLab users and projects by keyword / company name.
Optionally uses GITLAB_TOKEN env var for higher rate limits.
"""
from __future__ import annotations

import logging
import os
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

GL_API = "https://gitlab.com/api/v4"


class GitLabScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "gitlab"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DEVELOPER

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Authenticated: 2000 req/min; unauthenticated: 60 req/min
        token = os.getenv("GITLAB_TOKEN", "")
        return (120, 60.0) if token else (20, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        # GitLab user search API requires authentication — skip if no token
        return bool(os.getenv("GITLAB_TOKEN"))

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        token = os.getenv("GITLAB_TOKEN", "")
        if not token:
            logger.debug("GITLAB_TOKEN not set, skipping GitLab scraper")
            return
        headers: dict[str, str] = {"PRIVATE-TOKEN": token}

        limiter = RateLimiter(20, 60.0)
        seen_usernames: set[str] = set()

        # Search users by keyword
        for kw in ctx.keywords:
            async for lead in self._search_users(kw, headers, limiter, seen_usernames):
                yield lead

        # Search users by company name
        for company in ctx.company_names:
            async for lead in self._search_users(company, headers, limiter, seen_usernames):
                yield lead

        # Search projects by keyword and extract owners
        for kw in ctx.keywords:
            async for lead in self._search_projects(kw, headers, limiter, seen_usernames):
                yield lead

        # Search projects by company name
        for company in ctx.company_names:
            async for lead in self._search_projects(company, headers, limiter, seen_usernames):
                yield lead

    async def _search_users(
        self,
        query: str,
        headers: dict[str, str],
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Search GitLab users by query string."""
        try:
            data = await fetch_json(
                f"{GL_API}/users",
                headers=headers,
                rate_limiter=limiter,
                params={"search": query, "per_page": 20},
            )
            if not isinstance(data, list):
                return

            for user in data:
                username = user.get("username", "")
                if not username or username in seen:
                    continue
                seen.add(username)

                lead = self._parse_user(user)
                if lead:
                    yield lead

        except Exception as e:
            logger.debug(f"GitLab user search failed for '{query}': {e}")

    async def _search_projects(
        self,
        query: str,
        headers: dict[str, str],
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Search GitLab projects and extract their owners/creators."""
        try:
            data = await fetch_json(
                f"{GL_API}/projects",
                headers=headers,
                rate_limiter=limiter,
                params={
                    "search": query,
                    "per_page": 15,
                    "order_by": "stars_count",
                    "sort": "desc",
                },
            )
            if not isinstance(data, list):
                return

            for project in data:
                namespace = project.get("namespace", {})
                owner_username = namespace.get("path", "")
                kind = namespace.get("kind", "")

                # Only process user namespaces (not group) to get individual leads
                if kind != "user" or not owner_username:
                    continue
                if owner_username in seen:
                    continue
                seen.add(owner_username)

                # Fetch full user profile
                lead = await self._fetch_user_detail(
                    owner_username, headers, limiter
                )
                if lead:
                    # Attach project signals
                    lead.signals["gitlab_project"] = project.get("name", "")
                    lead.signals["gitlab_project_stars"] = project.get(
                        "star_count", 0
                    )
                    lead.signals["gitlab_project_forks"] = project.get(
                        "forks_count", 0
                    )
                    yield lead

                # Also look at project members (top contributors)
                project_id = project.get("id")
                if project_id:
                    async for member_lead in self._fetch_project_members(
                        project_id, headers, limiter, seen
                    ):
                        yield member_lead

        except Exception as e:
            logger.debug(f"GitLab project search failed for '{query}': {e}")

    async def _fetch_project_members(
        self,
        project_id: int,
        headers: dict[str, str],
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Fetch members of a GitLab project."""
        try:
            members = await fetch_json(
                f"{GL_API}/projects/{project_id}/members",
                headers=headers,
                rate_limiter=limiter,
                params={"per_page": 10},
            )
            if not isinstance(members, list):
                return

            for member in members[:5]:
                username = member.get("username", "")
                if not username or username in seen:
                    continue
                seen.add(username)

                lead = await self._fetch_user_detail(username, headers, limiter)
                if lead:
                    access_level = member.get("access_level", 0)
                    if access_level >= 40:  # Maintainer+
                        lead.tags.append("maintainer")
                    yield lead

        except Exception as e:
            logger.debug(f"GitLab project members fetch failed: {e}")

    async def _fetch_user_detail(
        self,
        username: str,
        headers: dict[str, str],
        limiter: RateLimiter,
    ) -> Lead | None:
        """Fetch full user profile from the GitLab API."""
        try:
            users = await fetch_json(
                f"{GL_API}/users",
                headers=headers,
                rate_limiter=limiter,
                params={"username": username},
            )
            if not isinstance(users, list) or not users:
                return None

            return self._parse_user(users[0])

        except Exception:
            return None

    def _parse_user(self, user: dict) -> Lead | None:
        """Convert a GitLab user dict into a Lead."""
        username = user.get("username", "")
        name = user.get("name", "") or username
        if not name:
            return None

        lead = Lead(
            full_name=name,
            bio=user.get("bio", "") or "",
            location=user.get("location", "") or "",
            company_name=user.get("organization", "") or "",
            source_platforms=["gitlab"],
        )

        web_url = user.get("web_url", "")
        if web_url:
            lead.add_profile("gitlab", web_url, username)

        # Parse name into first/last
        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Website
        website = user.get("website_url", "") or ""
        if website:
            lead.company_domain = website
            if "linkedin.com/in/" in website:
                lead.add_profile("linkedin", website)
            elif "twitter.com/" in website or "x.com/" in website:
                lead.add_profile("twitter", website)
            elif "github.com/" in website:
                lead.add_profile("github", website)

        # Public email
        email = user.get("public_email", "") or ""
        if email:
            lead.email = email

        # Signals
        lead.signals["gitlab_username"] = username
        if user.get("followers"):
            lead.signals["gitlab_followers"] = user.get("followers", 0)

        # Tags from bio
        bio_lower = (lead.bio or "").lower()
        for tag in ["founder", "co-founder", "ceo", "cto", "freelancer", "consultant"]:
            if tag in bio_lower:
                lead.tags.append(tag)
                if not lead.title and tag in ["founder", "ceo", "cto"]:
                    lead.title = tag.title()

        if any(
            kw in bio_lower
            for kw in ["machine learning", "ai", "llm", "ml", "deep learning"]
        ):
            lead.tags.append("ai-ml")

        lead.set_scraped_now()
        return lead
