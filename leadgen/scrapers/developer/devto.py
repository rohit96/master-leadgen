"""DEV.to scraper — finds developers from DEV Community articles.

Uses the public DEV.to API (Forem):
  - Article search by tag: https://dev.to/api/articles?tag={tag}
  - Article search by username: https://dev.to/api/articles?username={username}

Extracts author profile data including GitHub, Twitter, and website.
"""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

DEVTO_API = "https://dev.to/api"


class DevToScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "devto"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DEVELOPER

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # DEV.to API: 30 requests per 30 seconds for unauthenticated
        return (25, 30.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        seen_usernames: set[str] = set()

        # Search articles by keyword tags
        for kw in ctx.keywords:
            async for lead in self._search_by_tag(kw, limiter, seen_usernames):
                yield lead

        # Search articles by keyword using the articles endpoint
        for kw in ctx.keywords:
            async for lead in self._search_articles(kw, limiter, seen_usernames):
                yield lead

        # Search for specific usernames derived from company names
        for company in ctx.company_names:
            slug = company.lower().replace(" ", "").replace("-", "")
            async for lead in self._search_by_username(
                slug, limiter, seen_usernames, company
            ):
                yield lead

    async def _search_by_tag(
        self,
        tag: str,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Fetch articles tagged with a keyword."""
        # Normalize tag: DEV.to tags are lowercase, no spaces
        normalized_tag = tag.lower().replace(" ", "").replace("-", "")

        try:
            articles = await fetch_json(
                f"{DEVTO_API}/articles",
                rate_limiter=limiter,
                params={
                    "tag": normalized_tag,
                    "per_page": 25,
                    "top": 30,  # Top articles from the last 30 days
                },
            )

            if not isinstance(articles, list):
                return

            for article in articles:
                user = article.get("user", {})
                username = user.get("username", "")
                if not username or username in seen:
                    continue
                seen.add(username)

                lead = await self._build_lead_from_article(article, user)
                if lead:
                    yield lead

        except Exception as e:
            logger.debug(f"DEV.to tag search failed for '{tag}': {e}")

    async def _search_articles(
        self,
        query: str,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Search articles by keyword via the articles endpoint."""
        try:
            # DEV.to doesn't have a direct search param on /articles,
            # but we can use the /articles/latest with tag queries
            # or the search endpoint via page param
            articles = await fetch_json(
                f"{DEVTO_API}/articles/latest",
                rate_limiter=limiter,
                params={"per_page": 25},
            )

            if not isinstance(articles, list):
                return

            query_lower = query.lower()
            for article in articles:
                # Filter by keyword relevance
                title = (article.get("title", "") or "").lower()
                description = (article.get("description", "") or "").lower()
                tag_list = article.get("tag_list", []) or []
                tags_str = " ".join(tag_list).lower() if isinstance(tag_list, list) else str(tag_list).lower()

                if not (
                    query_lower in title
                    or query_lower in description
                    or query_lower in tags_str
                ):
                    continue

                user = article.get("user", {})
                username = user.get("username", "")
                if not username or username in seen:
                    continue
                seen.add(username)

                lead = await self._build_lead_from_article(article, user)
                if lead:
                    yield lead

        except Exception as e:
            logger.debug(f"DEV.to article search failed for '{query}': {e}")

    async def _search_by_username(
        self,
        username: str,
        limiter: RateLimiter,
        seen: set[str],
        company: str = "",
    ) -> AsyncIterator[Lead]:
        """Fetch articles by a specific username."""
        try:
            articles = await fetch_json(
                f"{DEVTO_API}/articles",
                rate_limiter=limiter,
                params={"username": username, "per_page": 10},
            )

            if not isinstance(articles, list) or not articles:
                return

            # Process articles from this author
            user = articles[0].get("user", {})
            actual_username = user.get("username", "")
            if actual_username in seen:
                return
            seen.add(actual_username)

            lead = await self._build_lead_from_article(articles[0], user)
            if lead:
                lead.company_name = company or lead.company_name
                # Aggregate signals across articles
                total_reactions = sum(
                    a.get("positive_reactions_count", 0) for a in articles
                )
                lead.signals["devto_total_reactions"] = total_reactions
                lead.signals["devto_article_count"] = len(articles)
                yield lead

        except Exception as e:
            logger.debug(f"DEV.to username search failed for '{username}': {e}")

    async def _build_lead_from_article(
        self, article: dict, user: dict
    ) -> Lead | None:
        """Build a Lead from a DEV.to article and user object."""
        username = user.get("username", "")
        name = user.get("name", "") or username
        if not name:
            return None

        lead = Lead(
            full_name=name,
            source_platforms=["devto"],
        )

        # Parse name
        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # DEV.to profile
        profile_url = f"https://dev.to/{username}"
        lead.add_profile("devto", profile_url, username)

        # Fetch full user profile for extra fields
        user_detail = await self._fetch_user_profile(username)
        if user_detail:
            # GitHub
            github_username = user_detail.get("github_username", "") or ""
            if github_username:
                lead.add_profile(
                    "github",
                    f"https://github.com/{github_username}",
                    github_username,
                )

            # Twitter
            twitter_username = user_detail.get("twitter_username", "") or ""
            if twitter_username:
                lead.add_profile(
                    "twitter",
                    f"https://twitter.com/{twitter_username}",
                    twitter_username,
                )

            # Website
            website = user_detail.get("website_url", "") or ""
            if website:
                lead.company_domain = website
                if "linkedin.com/in/" in website:
                    lead.add_profile("linkedin", website)

            # Bio / summary
            summary = user_detail.get("summary", "") or ""
            if summary:
                lead.bio = summary[:500]

            # Location
            location = user_detail.get("location", "") or ""
            if location:
                lead.location = location

            # Joined date for tenure signal
            joined = user_detail.get("joined_at", "")
            if joined:
                lead.signals["devto_joined"] = joined

        # Article signals
        lead.signals["devto_reactions"] = article.get(
            "positive_reactions_count", 0
        )
        lead.signals["devto_comments"] = article.get("comments_count", 0)
        lead.signals["devto_latest_article"] = article.get("title", "")

        # Tags from article
        tag_list = article.get("tag_list", [])
        if isinstance(tag_list, list):
            for tag in tag_list:
                tag_lower = tag.lower() if isinstance(tag, str) else ""
                if tag_lower in [
                    "machinelearning",
                    "ai",
                    "deeplearning",
                    "datascience",
                ]:
                    if "ai-ml" not in lead.tags:
                        lead.tags.append("ai-ml")
                if tag_lower in ["startup", "entrepreneurship"]:
                    if "startup" not in lead.tags:
                        lead.tags.append("startup")

        # Tags from bio
        bio_lower = (lead.bio or "").lower()
        for role_tag in [
            "founder",
            "co-founder",
            "ceo",
            "cto",
            "freelancer",
            "consultant",
        ]:
            if role_tag in bio_lower:
                lead.tags.append(role_tag)
                if not lead.title and role_tag in ["founder", "ceo", "cto"]:
                    lead.title = role_tag.title()

        lead.set_scraped_now()
        return lead

    async def _fetch_user_profile(self, username: str) -> dict | None:
        """Fetch full user profile from DEV.to API."""
        # Use a separate limiter for profile fetches to avoid
        # overwhelming the API when processing many articles
        limiter = RateLimiter(10, 30.0)
        try:
            data = await fetch_json(
                f"{DEVTO_API}/users/by_username",
                rate_limiter=limiter,
                params={"url": username},
            )
            return data if isinstance(data, dict) else None
        except Exception:
            return None
