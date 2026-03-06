"""Lobste.rs scraper — discovers active tech users and their profiles.

Lobste.rs is a technology-focused link aggregation community.
It exposes a public JSON API:
- ``/newest.json`` — recent stories with submitter info
- ``/u/{username}.json`` — individual user profiles

This scraper searches for keywords in recent submissions and extracts
user profiles including about text and linked accounts.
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

LOBSTERS_BASE = "https://lobste.rs"

# Role keywords for bio tagging
ROLE_KEYWORDS = [
    "founder", "co-founder", "cofounder", "ceo", "cto", "coo",
    "vp", "director", "head of", "chief", "president",
    "entrepreneur", "investor", "advisor", "engineer",
    "developer", "architect",
]


class LobstersScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "lobsters"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.SOCIAL

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Lobste.rs is a small community; be very gentle
        return (10, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        seen_usernames: set[str] = set()

        # Strategy 1: Fetch recent/hottest stories and filter by keyword
        async for lead in self._search_stories(ctx, limiter, seen_usernames):
            yield lead

        # Strategy 2: Fetch tag-based pages for relevant tags
        async for lead in self._search_by_tags(ctx, limiter, seen_usernames):
            yield lead

    # ------------------------------------------------------------------
    # Story-based discovery
    # ------------------------------------------------------------------

    async def _search_stories(
        self,
        ctx: SearchContext,
        limiter: RateLimiter,
        seen_usernames: set[str],
    ) -> AsyncIterator[Lead]:
        """Fetch recent stories and extract submitters matching context."""
        pages = ["hottest", "newest"]
        keywords_lower = [kw.lower() for kw in ctx.keywords]
        companies_lower = [co.lower() for co in ctx.company_names]

        for page_type in pages:
            url = f"{LOBSTERS_BASE}/{page_type}.json"
            try:
                data = await fetch_json(url, rate_limiter=limiter)
            except Exception as e:
                logger.debug(f"Lobsters {page_type} fetch failed: {e}")
                continue

            if not isinstance(data, list):
                continue

            for story in data:
                title = story.get("title", "").lower()
                description = story.get("description", "").lower()
                combined = f"{title} {description}"
                submitter = story.get("submitter_user", "") or story.get(
                    "short_id_url", ""
                )

                # Extract username
                username = ""
                if isinstance(submitter, dict):
                    username = submitter.get("username", "")
                elif isinstance(submitter, str):
                    username = submitter

                if not username or username in seen_usernames:
                    continue

                # Check relevance
                relevant = False
                for kw in keywords_lower:
                    if kw in combined:
                        relevant = True
                        break
                if not relevant:
                    for co in companies_lower:
                        if co in combined:
                            relevant = True
                            break

                if not relevant and (keywords_lower or companies_lower):
                    continue

                seen_usernames.add(username)

                # Fetch full profile
                lead = await self._fetch_user_profile(
                    username, ctx, limiter
                )
                if lead:
                    yield lead

    # ------------------------------------------------------------------
    # Tag-based discovery
    # ------------------------------------------------------------------

    async def _search_by_tags(
        self,
        ctx: SearchContext,
        limiter: RateLimiter,
        seen_usernames: set[str],
    ) -> AsyncIterator[Lead]:
        """Fetch stories by relevant tags."""
        # Map common keywords to Lobsters tags
        tag_map = {
            "ai": "ai", "ml": "ml", "python": "python", "rust": "rust",
            "go": "go", "java": "java", "javascript": "javascript",
            "security": "security", "devops": "devops", "linux": "linux",
            "web": "web", "databases": "databases", "crypto": "crypto",
        }

        tags_to_fetch: list[str] = []
        for kw in ctx.keywords:
            mapped = tag_map.get(kw.lower())
            if mapped and mapped not in tags_to_fetch:
                tags_to_fetch.append(mapped)

        for tag in tags_to_fetch[:5]:
            url = f"{LOBSTERS_BASE}/t/{tag}.json"
            try:
                data = await fetch_json(url, rate_limiter=limiter)
            except Exception as e:
                logger.debug(f"Lobsters tag '{tag}' fetch failed: {e}")
                continue

            if not isinstance(data, list):
                continue

            for story in data[:15]:
                submitter = story.get("submitter_user", "")
                username = ""
                if isinstance(submitter, dict):
                    username = submitter.get("username", "")
                elif isinstance(submitter, str):
                    username = submitter

                if not username or username in seen_usernames:
                    continue
                seen_usernames.add(username)

                lead = await self._fetch_user_profile(username, ctx, limiter)
                if lead:
                    yield lead

    # ------------------------------------------------------------------
    # User profile fetch
    # ------------------------------------------------------------------

    async def _fetch_user_profile(
        self,
        username: str,
        ctx: SearchContext,
        limiter: RateLimiter,
    ) -> Lead | None:
        """Fetch a Lobste.rs user profile and convert to Lead."""
        url = f"{LOBSTERS_BASE}/u/{username}.json"

        try:
            data = await fetch_json(url, rate_limiter=limiter)
        except Exception as e:
            logger.debug(f"Lobsters user fetch failed for {username}: {e}")
            return None

        if not isinstance(data, dict):
            return None

        username = data.get("username", username)
        about = data.get("about", "").strip()
        karma = data.get("karma", 0)
        created_at = data.get("created_at", "")
        is_admin = data.get("is_admin", False)
        is_moderator = data.get("is_moderator", False)
        github_username = data.get("github_username", "")
        twitter_username = data.get("twitter_username", "")
        homepage_url = data.get("homepage_url", "")

        lead = Lead(source_platforms=["lobsters"])

        # Profile URL
        profile_url = f"{LOBSTERS_BASE}/u/{username}"
        lead.add_profile("lobsters", profile_url, username)

        # Attempt to extract a full name from about text
        # Many Lobsters users put their name at the start of the about section
        full_name = self._extract_name_from_about(about, username)
        lead.full_name = full_name

        if full_name:
            parts = full_name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

        # Bio
        lead.bio = about[:500] if about else ""

        # Linked profiles
        if github_username:
            gh_url = f"https://github.com/{github_username}"
            lead.add_profile("github", gh_url, github_username)

        if twitter_username:
            tw_url = f"https://x.com/{twitter_username}"
            lead.add_profile("twitter", tw_url, twitter_username)

        if homepage_url:
            lead.company_domain = homepage_url
            # Check for LinkedIn
            if "linkedin.com/in/" in homepage_url:
                li_match = re.search(
                    r"linkedin\.com/in/([a-zA-Z0-9_-]+)", homepage_url
                )
                if li_match:
                    lead.add_profile(
                        "linkedin",
                        f"https://linkedin.com/in/{li_match.group(1)}",
                        li_match.group(1),
                    )

        # Signals
        lead.signals["lobsters_karma"] = karma
        lead.signals["lobsters_created_at"] = created_at
        if is_admin:
            lead.signals["lobsters_admin"] = True
            lead.tags.append("community-admin")
        if is_moderator:
            lead.signals["lobsters_moderator"] = True
            lead.tags.append("community-moderator")

        # Tags from bio
        about_lower = about.lower()
        for role in ROLE_KEYWORDS:
            if role in about_lower:
                tag = role.replace(" ", "-")
                if tag not in lead.tags:
                    lead.tags.append(tag)
                if not lead.title:
                    lead.title = role.replace("-", " ").title()

        if any(kw in about_lower for kw in [
            "ai", "machine learning", "ml", "llm", "deep learning",
        ]):
            lead.tags.append("ai-ml")

        # Match company from context
        combined = f"{full_name} {about}".lower()
        for company in ctx.company_names:
            if company.lower() in combined:
                lead.company_name = company
                break

        lead.set_scraped_now()
        return lead

    @staticmethod
    def _extract_name_from_about(about: str, username: str) -> str:
        """Try to extract a real name from the about text."""
        if not about:
            return username

        # Many people start with "I'm Firstname Lastname" or just "Firstname Lastname"
        # or "Hi, I'm Firstname Lastname"
        patterns = [
            re.compile(r"(?:I'?m|I am|Hi,?\s*I'?m)\s+([A-Z][a-z]+ [A-Z][a-z]+)"),
            re.compile(r"^([A-Z][a-z]+ [A-Z][a-z]+)(?:\.|,|\s|$)"),
            re.compile(r"(?:name is|name's)\s+([A-Z][a-z]+ [A-Z][a-z]+)"),
        ]

        for pattern in patterns:
            match = pattern.search(about)
            if match:
                candidate = match.group(1).strip()
                if len(candidate.split()) >= 2:
                    return candidate

        return username
