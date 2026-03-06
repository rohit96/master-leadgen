"""Twitter/X profile discovery via search engine dorking + bio parsing.

Does NOT use the Twitter API (expensive). Instead uses Google/Bing
to find Twitter profiles, then parses bio data from result snippets.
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

GOOGLE_CSE_URL = "https://www.googleapis.com/customsearch/v1"
BING_SEARCH_URL = "https://api.bing.microsoft.com/v7.0/search"


class TwitterDorker(BaseScraper):
    """Find Twitter/X profiles of target people via search engine dorking."""

    @property
    def name(self) -> str:
        return "twitter_dorker"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.SOCIAL

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    def is_available(self) -> bool:
        has_google = bool(os.getenv("GOOGLE_API_KEY") and os.getenv("GOOGLE_CSE_ID"))
        has_bing = bool(os.getenv("BING_API_KEY"))
        return has_google or has_bing

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        queries = self._build_queries(ctx)

        has_google = bool(os.getenv("GOOGLE_API_KEY") and os.getenv("GOOGLE_CSE_ID"))

        for query in queries:
            if has_google:
                async for lead in self._search_google(query, limiter):
                    yield lead
            else:
                async for lead in self._search_bing(query, limiter):
                    yield lead

    def _build_queries(self, ctx: SearchContext) -> list[str]:
        queries = []
        roles = ctx.target_roles or ["founder", "ceo", "cto"]

        for company in ctx.company_names[:15]:
            role_str = " OR ".join(f'"{r}"' for r in roles[:3])
            queries.append(
                f'site:twitter.com OR site:x.com "{company}" ({role_str})'
            )

        for kw in ctx.keywords:
            queries.append(f'site:twitter.com OR site:x.com {kw}')

        return queries

    async def _search_google(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        api_key = os.getenv("GOOGLE_API_KEY", "")
        cse_id = os.getenv("GOOGLE_CSE_ID", "")

        try:
            data = await fetch_json(
                GOOGLE_CSE_URL,
                params={
                    "key": api_key,
                    "cx": cse_id,
                    "q": query,
                    "num": 10,
                },
                rate_limiter=limiter,
            )
        except Exception as e:
            logger.debug(f"Twitter dorker Google failed: {e}")
            return

        for item in data.get("items", []):
            lead = self._parse_twitter_result(item)
            if lead:
                yield lead

    async def _search_bing(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        api_key = os.getenv("BING_API_KEY", "")

        try:
            data = await fetch_json(
                BING_SEARCH_URL,
                params={"q": query, "count": 10},
                headers={"Ocp-Apim-Subscription-Key": api_key},
                rate_limiter=limiter,
            )
        except Exception as e:
            logger.debug(f"Twitter dorker Bing failed: {e}")
            return

        for page in data.get("webPages", {}).get("value", []):
            lead = self._parse_twitter_result({
                "title": page.get("name", ""),
                "link": page.get("url", ""),
                "snippet": page.get("snippet", ""),
            })
            if lead:
                yield lead

    def _parse_twitter_result(self, item: dict) -> Lead | None:
        title = item.get("title", "")
        link = item.get("link", "") or item.get("url", "")
        snippet = item.get("snippet", "")

        # Must be a Twitter/X profile
        is_twitter = re.search(r"(twitter\.com|x\.com)/(\w+)", link)
        if not is_twitter:
            return None

        username = is_twitter.group(2)
        # Skip non-profile pages
        if username.lower() in ("search", "explore", "home", "i", "settings", "hashtag"):
            return None

        # Extract name from title
        # "John Smith (@jsmith) / X"
        name = ""
        name_match = re.match(r"^(.+?)\s*\(@\w+\)", title)
        if name_match:
            name = name_match.group(1).strip()
        else:
            # "John Smith on X"
            name_match = re.match(r"^(.+?)\s+(?:on\s+)?[/|]\s*(?:X|Twitter)", title, re.I)
            if name_match:
                name = name_match.group(1).strip()

        if not name or len(name.split()) < 2:
            return None

        # Validate looks like a real name
        words = name.split()
        if not all(w[0].isupper() for w in words if w and w[0].isalpha()):
            return None

        lead = Lead(
            full_name=name,
            bio=snippet[:500] if snippet else "",
            source_platforms=["twitter_dorker"],
        )

        # Normalize to twitter.com
        twitter_url = f"https://twitter.com/{username}"
        lead.add_profile("twitter", twitter_url, username)

        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Parse bio/snippet for signals
        combined = (snippet + " " + title).lower()
        for tag in ["founder", "co-founder", "ceo", "cto", "coo", "investor"]:
            if tag in combined:
                lead.tags.append(tag)
                if not lead.title:
                    lead.title = tag.title()

        if any(kw in combined for kw in ["machine learning", "ai ", "llm", "ml "]):
            lead.tags.append("ai-ml")

        return lead
