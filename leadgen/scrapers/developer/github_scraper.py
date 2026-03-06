"""GitHub scraper — finds developers and project owners via GitHub API.

Ported from the existing engine with improvements:
- Universal Lead model instead of developer-only
- Async instead of sync
- SearchContext instead of Language enum
"""
from __future__ import annotations

import logging
import os
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

GH_API = "https://api.github.com"


class GitHubScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "github"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DEVELOPER

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def required_env_vars(self) -> list[str]:
        return ["GITHUB_TOKEN"]

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (4500, 3600.0)  # 5000/hr with token, keep margin

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        token = os.getenv("GITHUB_TOKEN", "")
        headers = {"Authorization": f"token {token}"} if token else {}
        limiter = RateLimiter(30, 60.0)  # ~30 req/min to stay safe

        # Search by company names (org repos)
        for company in ctx.company_names:
            async for lead in self._search_org(company, headers, limiter):
                yield lead

        # Search by keywords
        for kw in ctx.keywords:
            async for lead in self._search_users(kw, headers, limiter):
                yield lead

    async def _search_org(
        self, company: str, headers: dict, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search for an organization and find its members/contributors."""
        slug = company.lower().replace(" ", "-")
        slug = re.sub(r"[^a-z0-9-]", "", slug)

        # Try org members
        try:
            data = await fetch_json(
                f"{GH_API}/orgs/{slug}/members",
                headers=headers,
                rate_limiter=limiter,
                params={"per_page": 30},
            )
            if isinstance(data, list):
                for user in data:
                    lead = await self._fetch_user_profile(
                        user["login"], headers, limiter, company
                    )
                    if lead:
                        yield lead
        except Exception:
            pass

        # Try repos and their contributors
        try:
            repos = await fetch_json(
                f"{GH_API}/orgs/{slug}/repos",
                headers=headers,
                rate_limiter=limiter,
                params={"per_page": 5, "sort": "stars"},
            )
            if isinstance(repos, list):
                for repo in repos[:3]:
                    contributors = await fetch_json(
                        repo["contributors_url"],
                        headers=headers,
                        rate_limiter=limiter,
                        params={"per_page": 10},
                    )
                    if isinstance(contributors, list):
                        for user in contributors[:5]:
                            lead = await self._fetch_user_profile(
                                user["login"], headers, limiter, company
                            )
                            if lead:
                                yield lead
        except Exception:
            pass

    async def _search_users(
        self, query: str, headers: dict, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search GitHub users by keyword."""
        try:
            data = await fetch_json(
                f"{GH_API}/search/users",
                headers=headers,
                rate_limiter=limiter,
                params={"q": query, "per_page": 20},
            )
            for user in data.get("items", [])[:20]:
                lead = await self._fetch_user_profile(
                    user["login"], headers, limiter
                )
                if lead:
                    yield lead
        except Exception as e:
            logger.debug(f"GitHub user search failed: {e}")

    async def _fetch_user_profile(
        self, username: str, headers: dict, limiter: RateLimiter,
        company: str = "",
    ) -> Lead | None:
        """Fetch full profile for a GitHub user."""
        try:
            data = await fetch_json(
                f"{GH_API}/users/{username}",
                headers=headers,
                rate_limiter=limiter,
            )
        except Exception:
            return None

        name = data.get("name", "") or username
        email = data.get("email", "") or ""
        bio = data.get("bio", "") or ""
        location = data.get("location", "") or ""

        lead = Lead(
            full_name=name,
            email=email,
            bio=bio,
            location=location,
            company_name=company or (data.get("company", "") or ""),
            source_platforms=["github"],
        )

        lead.add_profile("github", data.get("html_url", ""), username)

        # Parse name
        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Blog/website
        blog = data.get("blog", "")
        if blog:
            lead.company_domain = blog

            # Check if blog is LinkedIn
            if "linkedin.com/in/" in blog:
                lead.add_profile("linkedin", blog)
            elif "twitter.com/" in blog or "x.com/" in blog:
                lead.add_profile("twitter", blog)

        # Twitter
        twitter = data.get("twitter_username", "")
        if twitter:
            lead.add_profile("twitter", f"https://twitter.com/{twitter}", twitter)

        # Signals
        lead.signals["github_followers"] = data.get("followers", 0)
        lead.signals["github_public_repos"] = data.get("public_repos", 0)

        # Tags from bio
        bio_lower = bio.lower()
        for tag in ["founder", "co-founder", "ceo", "cto", "freelancer", "consultant"]:
            if tag in bio_lower:
                lead.tags.append(tag)
                if not lead.title and tag in ["founder", "ceo", "cto"]:
                    lead.title = tag.title()

        if any(kw in bio_lower for kw in ["machine learning", "ai", "llm", "ml", "deep learning"]):
            lead.tags.append("ai-ml")

        return lead
