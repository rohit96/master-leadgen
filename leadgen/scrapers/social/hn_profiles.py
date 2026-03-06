"""HackerNews user profile scraper — discovers people via Algolia HN Search API.

Uses the public ``hn.algolia.com`` API to search for users by keyword,
then fetches individual user profiles from the HN API
(``hacker-news.firebaseio.com``) to extract about/bio and linked URLs.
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

# Algolia-powered HN search API
HN_ALGOLIA_SEARCH = "https://hn.algolia.com/api/v1/search"
# Official HN Firebase API for user profiles
HN_USER_API = "https://hacker-news.firebaseio.com/v0/user"

# Role keywords for bio tagging
ROLE_KEYWORDS = [
    "founder", "co-founder", "cofounder", "ceo", "cto", "coo",
    "vp", "director", "head of", "chief", "president",
    "entrepreneur", "investor", "advisor", "engineer",
    "developer", "architect",
]

# Person-name pattern
NAME_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3}$")


class HNProfilesScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "hn_profiles"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.SOCIAL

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
        queries = self._build_queries(ctx)
        seen_users: set[str] = set()

        for query in queries:
            async for lead in self._search_stories(query, ctx, limiter, seen_users):
                yield lead

    # ------------------------------------------------------------------
    # Story search to discover authors
    # ------------------------------------------------------------------

    async def _search_stories(
        self,
        query: str,
        ctx: SearchContext,
        limiter: RateLimiter,
        seen_users: set[str],
    ) -> AsyncIterator[Lead]:
        """Search HN stories via Algolia and extract unique authors."""
        params = {
            "query": query,
            "tags": "story",
            "hitsPerPage": 50,
        }

        try:
            data = await fetch_json(
                HN_ALGOLIA_SEARCH, params=params, rate_limiter=limiter
            )
        except Exception as e:
            logger.debug(f"HN Algolia search failed for '{query}': {e}")
            return

        if not isinstance(data, dict):
            return

        hits = data.get("hits", [])
        for hit in hits:
            author = hit.get("author", "")
            if not author or author in seen_users:
                continue
            seen_users.add(author)

            # Fetch the full user profile
            lead = await self._fetch_user_profile(author, ctx, limiter)
            if lead:
                yield lead

    # ------------------------------------------------------------------
    # Comment search for additional author discovery
    # ------------------------------------------------------------------

    async def _search_comments(
        self,
        query: str,
        ctx: SearchContext,
        limiter: RateLimiter,
        seen_users: set[str],
    ) -> AsyncIterator[Lead]:
        """Search HN comments via Algolia for additional user discovery."""
        params = {
            "query": query,
            "tags": "comment",
            "hitsPerPage": 30,
        }

        try:
            data = await fetch_json(
                HN_ALGOLIA_SEARCH, params=params, rate_limiter=limiter
            )
        except Exception as e:
            logger.debug(f"HN Algolia comment search failed for '{query}': {e}")
            return

        if not isinstance(data, dict):
            return

        hits = data.get("hits", [])
        for hit in hits:
            author = hit.get("author", "")
            if not author or author in seen_users:
                continue
            seen_users.add(author)

            lead = await self._fetch_user_profile(author, ctx, limiter)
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
        """Fetch a HackerNews user profile from the Firebase API."""
        url = f"{HN_USER_API}/{username}.json"

        try:
            data = await fetch_json(url, rate_limiter=limiter)
        except Exception as e:
            logger.debug(f"HN user fetch failed for {username}: {e}")
            return None

        if not isinstance(data, dict):
            return None

        user_id = data.get("id", username)
        about = data.get("about", "")
        karma = data.get("karma", 0)
        created = data.get("created", 0)
        submitted_count = len(data.get("submitted", []))

        # Strip HTML from about
        about_text = self._strip_html(about)

        # Skip users with no useful about text and low karma
        if not about_text and karma < 100:
            return None

        lead = Lead(source_platforms=["hackernews"])

        # Profile URL
        profile_url = f"https://news.ycombinator.com/user?id={user_id}"
        lead.add_profile("hackernews", profile_url, user_id)

        # Try to extract full name from about
        full_name = self._extract_name(about_text, user_id)
        lead.full_name = full_name

        if full_name:
            parts = full_name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

        # Bio
        lead.bio = about_text[:500] if about_text else ""

        # Signals
        lead.signals["hn_karma"] = karma
        lead.signals["hn_created"] = created
        lead.signals["hn_submissions"] = submitted_count

        # Extract linked profiles from about
        self._extract_links(about_text, lead)
        # Also check raw HTML for links
        self._extract_links(about, lead)

        # Tags from about
        about_lower = about_text.lower()
        for role in ROLE_KEYWORDS:
            if role in about_lower:
                tag = role.replace(" ", "-")
                if tag not in lead.tags:
                    lead.tags.append(tag)
                if not lead.title:
                    lead.title = role.replace("-", " ").title()

        if any(kw in about_lower for kw in [
            "ai", "machine learning", "ml", "llm", "deep learning",
            "artificial intelligence",
        ]):
            if "ai-ml" not in lead.tags:
                lead.tags.append("ai-ml")

        # High karma tag
        if karma >= 10000:
            lead.tags.append("high-karma")
        elif karma >= 1000:
            lead.tags.append("active-contributor")

        # Match company from context
        combined = f"{full_name} {about_text}".lower()
        for company in ctx.company_names:
            if company.lower() in combined:
                lead.company_name = company
                break

        lead.set_scraped_now()
        return lead

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _strip_html(html: str) -> str:
        """Remove HTML tags from HN about text."""
        if not html:
            return ""
        text = re.sub(r"<br\s*/?>", "\n", html)
        text = re.sub(r"<p>", "\n", text)
        text = re.sub(r"<[^>]+>", "", text)
        text = re.sub(r"&amp;", "&", text)
        text = re.sub(r"&lt;", "<", text)
        text = re.sub(r"&gt;", ">", text)
        text = re.sub(r"&#x27;", "'", text)
        text = re.sub(r"&quot;", '"', text)
        text = re.sub(r"&#x2F;", "/", text)
        return text.strip()

    @staticmethod
    def _extract_name(about: str, username: str) -> str:
        """Try to extract a real name from the about text."""
        if not about:
            return username

        patterns = [
            re.compile(r"(?:I'?m|I am|Hi,?\s*I'?m|My name is)\s+([A-Z][a-z]+ [A-Z][a-z]+)"),
            re.compile(r"^([A-Z][a-z]+ [A-Z][a-z]+)(?:\.|,|\s+-|\s+\||$)"),
            re.compile(r"(?:name'?s?)\s+([A-Z][a-z]+ [A-Z][a-z]+)"),
        ]

        for pattern in patterns:
            match = pattern.search(about)
            if match:
                candidate = match.group(1).strip()
                if len(candidate.split()) >= 2:
                    return candidate

        return username

    @staticmethod
    def _extract_links(text: str, lead: Lead) -> None:
        """Extract social profile URLs from about text."""
        if not text:
            return

        # LinkedIn
        li_match = re.search(
            r"(?:https?://)?(?:www\.)?linkedin\.com/in/([a-zA-Z0-9_-]+)", text
        )
        if li_match:
            lead.add_profile(
                "linkedin",
                f"https://linkedin.com/in/{li_match.group(1)}",
                li_match.group(1),
            )

        # GitHub
        gh_match = re.search(
            r"(?:https?://)?(?:www\.)?github\.com/([a-zA-Z0-9_-]+)", text
        )
        if gh_match:
            lead.add_profile(
                "github",
                f"https://github.com/{gh_match.group(1)}",
                gh_match.group(1),
            )

        # Twitter/X
        tw_match = re.search(
            r"(?:https?://)?(?:www\.)?(?:twitter\.com|x\.com)/([a-zA-Z0-9_]+)", text
        )
        if tw_match:
            lead.add_profile(
                "twitter",
                f"https://x.com/{tw_match.group(1)}",
                tw_match.group(1),
            )

        # Personal website
        url_match = re.search(
            r"https?://(?!(?:news\.ycombinator|twitter|x|linkedin|github)\.)"
            r"[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}",
            text,
        )
        if url_match and not lead.company_domain:
            lead.company_domain = url_match.group(0)

    # ------------------------------------------------------------------
    # Query construction
    # ------------------------------------------------------------------

    def _build_queries(self, ctx: SearchContext) -> list[str]:
        """Build search queries for HN Algolia search."""
        queries: list[str] = []

        for company in ctx.company_names[:10]:
            queries.append(company)

        roles = ctx.target_roles or ["founder", "ceo", "cto"]
        for company in ctx.company_names[:5]:
            for role in roles[:2]:
                queries.append(f"{company} {role}")

        for kw in ctx.keywords[:5]:
            queries.append(kw)

        # Deduplicate
        seen: set[str] = set()
        unique: list[str] = []
        for q in queries:
            q_lower = q.lower()
            if q_lower not in seen:
                seen.add(q_lower)
                unique.append(q)

        return unique
