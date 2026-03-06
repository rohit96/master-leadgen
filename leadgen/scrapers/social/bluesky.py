"""Bluesky scraper — discovers leads via the public AT Protocol API.

Bluesky exposes a public search endpoint that requires no authentication:
``https://public.api.bsky.app/xrpc/app.bsky.actor.searchActors?q={query}``

This scraper searches for target companies, founders, and keywords,
then enriches each discovered profile with follower counts and bio tags.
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

BSKY_PUBLIC_API = "https://public.api.bsky.app/xrpc"
SEARCH_ACTORS = f"{BSKY_PUBLIC_API}/app.bsky.actor.searchActors"
GET_PROFILE = f"{BSKY_PUBLIC_API}/app.bsky.actor.getProfile"

# Pattern for likely person names
NAME_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3}$")

# Role keywords to detect in bios
ROLE_KEYWORDS = [
    "founder", "co-founder", "cofounder", "ceo", "cto", "coo",
    "vp", "director", "head of", "chief", "president",
    "entrepreneur", "investor", "advisor",
]


class BlueskyScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "bluesky"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.SOCIAL

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Bluesky public API is generous but let's be respectful
        return (30, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        seen_dids: set[str] = set()
        queries = self._build_queries(ctx)

        for query in queries:
            async for lead in self._search_actors(query, ctx, limiter, seen_dids):
                yield lead

    # ------------------------------------------------------------------
    # Actor search
    # ------------------------------------------------------------------

    async def _search_actors(
        self,
        query: str,
        ctx: SearchContext,
        limiter: RateLimiter,
        seen_dids: set[str],
    ) -> AsyncIterator[Lead]:
        """Search Bluesky for actors matching the query."""
        cursor: str | None = None
        pages_fetched = 0
        max_pages = 3  # Cap pagination

        while pages_fetched < max_pages:
            params: dict[str, str | int] = {
                "q": query,
                "limit": 25,
            }
            if cursor:
                params["cursor"] = cursor

            try:
                data = await fetch_json(
                    SEARCH_ACTORS,
                    params=params,
                    rate_limiter=limiter,
                )
            except Exception as e:
                logger.warning(f"Bluesky search failed for '{query}': {e}")
                break

            if not isinstance(data, dict):
                break

            actors = data.get("actors", [])
            if not actors:
                break

            for actor in actors:
                did = actor.get("did", "")
                if not did or did in seen_dids:
                    continue
                seen_dids.add(did)

                lead = self._actor_to_lead(actor, ctx)
                if lead:
                    yield lead

            # Pagination
            cursor = data.get("cursor")
            if not cursor:
                break
            pages_fetched += 1

    # ------------------------------------------------------------------
    # Profile enrichment (optional, for high-value handles)
    # ------------------------------------------------------------------

    async def _get_full_profile(
        self, handle: str, limiter: RateLimiter
    ) -> dict | None:
        """Fetch a full Bluesky profile for additional data."""
        try:
            data = await fetch_json(
                GET_PROFILE,
                params={"actor": handle},
                rate_limiter=limiter,
            )
            return data if isinstance(data, dict) else None
        except Exception as e:
            logger.debug(f"Bluesky profile fetch failed for {handle}: {e}")
            return None

    # ------------------------------------------------------------------
    # Data extraction
    # ------------------------------------------------------------------

    def _actor_to_lead(self, actor: dict, ctx: SearchContext) -> Lead | None:
        """Convert a Bluesky actor object into a Lead."""
        handle = actor.get("handle", "")
        display_name = actor.get("displayName", "").strip()
        description = actor.get("description", "").strip()
        avatar = actor.get("avatar", "")
        did = actor.get("did", "")

        # Followers / following (present in search results)
        followers_count = actor.get("followersCount", 0)
        follows_count = actor.get("followsCount", 0)
        posts_count = actor.get("postsCount", 0)

        # Labels (content labels, optional)
        labels = actor.get("labels", [])

        if not handle:
            return None

        # Check relevance — display name or bio should mention context terms
        combined = f"{display_name} {description}".lower()
        relevant = False

        matched_company = ""
        for company in ctx.company_names:
            if company.lower() in combined:
                relevant = True
                matched_company = company
                break

        if not relevant:
            for kw in ctx.keywords:
                if kw.lower() in combined:
                    relevant = True
                    break

        if not relevant:
            for role in ctx.target_roles:
                if role.lower() in combined:
                    relevant = True
                    break

        # If we have no context to filter by, accept all results
        if not relevant and (ctx.company_names or ctx.keywords or ctx.target_roles):
            return None

        lead = Lead(source_platforms=["bluesky"])

        # Profile URL
        profile_url = f"https://bsky.app/profile/{handle}"
        lead.add_profile("bluesky", profile_url, handle)

        # Name
        if display_name and NAME_RE.match(display_name):
            lead.full_name = display_name
        elif display_name:
            # Use it even if it doesn't look like a person name —
            # the user might have a stylised display name
            lead.full_name = display_name
        else:
            lead.full_name = handle.split(".")[0]

        # Parse first/last name
        if lead.full_name:
            parts = lead.full_name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

        # Bio
        lead.bio = description[:500] if description else ""

        # Company
        if matched_company:
            lead.company_name = matched_company

        # Signals
        lead.signals["bluesky_followers"] = followers_count
        lead.signals["bluesky_following"] = follows_count
        lead.signals["bluesky_posts"] = posts_count
        lead.signals["bluesky_did"] = did

        if avatar:
            lead.signals["bluesky_avatar"] = avatar

        # Tags from bio
        bio_lower = description.lower()
        for role in ROLE_KEYWORDS:
            if role in bio_lower:
                tag = role.replace(" ", "-")
                if tag not in lead.tags:
                    lead.tags.append(tag)
                if not lead.title:
                    lead.title = role.replace("-", " ").title()

        # AI/ML tag
        if any(kw in bio_lower for kw in [
            "ai", "machine learning", "ml", "llm", "deep learning",
            "artificial intelligence",
        ]):
            lead.tags.append("ai-ml")

        # Detect linked external profiles in bio
        self._extract_links_from_bio(description, lead)

        return lead

    @staticmethod
    def _extract_links_from_bio(bio: str, lead: Lead) -> None:
        """Extract social/professional profile URLs from a Bluesky bio."""
        if not bio:
            return

        # LinkedIn
        li_match = re.search(
            r"(?:https?://)?(?:www\.)?linkedin\.com/in/([a-zA-Z0-9_-]+)",
            bio,
        )
        if li_match:
            li_url = f"https://linkedin.com/in/{li_match.group(1)}"
            lead.add_profile("linkedin", li_url, li_match.group(1))

        # GitHub
        gh_match = re.search(
            r"(?:https?://)?(?:www\.)?github\.com/([a-zA-Z0-9_-]+)",
            bio,
        )
        if gh_match:
            gh_url = f"https://github.com/{gh_match.group(1)}"
            lead.add_profile("github", gh_url, gh_match.group(1))

        # Twitter/X
        tw_match = re.search(
            r"(?:https?://)?(?:www\.)?(?:twitter\.com|x\.com)/([a-zA-Z0-9_]+)",
            bio,
        )
        if tw_match:
            tw_url = f"https://x.com/{tw_match.group(1)}"
            lead.add_profile("twitter", tw_url, tw_match.group(1))

        # Generic website
        url_match = re.search(
            r"https?://(?!(?:bsky|twitter|x|linkedin|github)\.)[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}",
            bio,
        )
        if url_match and not lead.company_domain:
            lead.company_domain = url_match.group(0)

    # ------------------------------------------------------------------
    # Query construction
    # ------------------------------------------------------------------

    def _build_queries(self, ctx: SearchContext) -> list[str]:
        """Build search queries for Bluesky actor search."""
        queries: list[str] = []

        # Company names
        for company in ctx.company_names[:10]:
            queries.append(company)

        # Company + role combinations
        roles = ctx.target_roles or ["founder", "ceo", "cto"]
        for company in ctx.company_names[:5]:
            for role in roles[:2]:
                queries.append(f"{company} {role}")

        # Keywords
        for kw in ctx.keywords[:5]:
            queries.append(kw)

        # Deduplicate while preserving order
        seen: set[str] = set()
        unique: list[str] = []
        for q in queries:
            q_lower = q.lower()
            if q_lower not in seen:
                seen.add(q_lower)
                unique.append(q)

        return unique
