"""LinkedIn profile discovery via search engine dorking.

Does NOT scrape LinkedIn directly (avoids bans). Instead uses
Google/Bing Custom Search APIs to find LinkedIn profile URLs
matching name + company criteria.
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


class LinkedInDorker(BaseScraper):
    """Find LinkedIn profiles via Google/Bing site:linkedin.com/in/ dorking."""

    @property
    def name(self) -> str:
        return "linkedin_dorker"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.PROFESSIONAL

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def required_env_vars(self) -> list[str]:
        # Works with either Google or Bing
        return []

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
        has_bing = bool(os.getenv("BING_API_KEY"))

        for query in queries:
            if has_google:
                async for lead in self._search_google(query, limiter):
                    yield lead
            elif has_bing:
                async for lead in self._search_bing(query, limiter):
                    yield lead

    def _build_queries(self, ctx: SearchContext) -> list[str]:
        queries = []

        roles = ctx.target_roles or ["founder", "ceo", "cto", "co-founder"]

        for company in ctx.company_names[:20]:
            role_str = " OR ".join(f'"{r}"' for r in roles[:4])
            queries.append(
                f'site:linkedin.com/in/ "{company}" ({role_str})'
            )

        for kw in ctx.keywords:
            queries.append(f'site:linkedin.com/in/ {kw}')

        return queries

    async def _search_google(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        api_key = os.getenv("GOOGLE_API_KEY", "")
        cse_id = os.getenv("GOOGLE_CSE_ID", "")

        start = 1
        while start <= 20:
            try:
                data = await fetch_json(
                    GOOGLE_CSE_URL,
                    params={
                        "key": api_key,
                        "cx": cse_id,
                        "q": query,
                        "start": start,
                        "num": 10,
                    },
                    rate_limiter=limiter,
                )
            except Exception as e:
                logger.debug(f"LinkedIn dorker Google failed: {e}")
                break

            items = data.get("items", [])
            if not items:
                break

            for item in items:
                lead = self._parse_linkedin_result(item)
                if lead:
                    yield lead

            start += 10

    async def _search_bing(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        api_key = os.getenv("BING_API_KEY", "")

        offset = 0
        while offset < 20:
            try:
                data = await fetch_json(
                    BING_SEARCH_URL,
                    params={"q": query, "count": 10, "offset": offset},
                    headers={"Ocp-Apim-Subscription-Key": api_key},
                    rate_limiter=limiter,
                )
            except Exception as e:
                logger.debug(f"LinkedIn dorker Bing failed: {e}")
                break

            pages = data.get("webPages", {}).get("value", [])
            if not pages:
                break

            for page in pages:
                lead = self._parse_linkedin_result({
                    "title": page.get("name", ""),
                    "link": page.get("url", ""),
                    "snippet": page.get("snippet", ""),
                })
                if lead:
                    yield lead

            offset += 10

    def _parse_linkedin_result(self, item: dict) -> Lead | None:
        title = item.get("title", "")
        link = item.get("link", "") or item.get("url", "")
        snippet = item.get("snippet", "")

        # Must be a LinkedIn profile
        if "linkedin.com/in/" not in link:
            return None

        # Extract name from title: "John Smith - Founder - Company | LinkedIn"
        name = self._extract_name(title)
        if not name:
            return None

        lead = Lead(
            full_name=name,
            source_platforms=["linkedin_dorker"],
        )

        # Add LinkedIn profile
        clean_url = link.split("?")[0].rstrip("/")
        lead.add_profile("linkedin", clean_url)

        match = re.search(r"linkedin\.com/in/([^/?#]+)", link)
        if match:
            lead.profiles[-1].username = match.group(1)

        # Parse name
        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Extract role and company from title segments
        segments = re.split(r"\s*[\|–\-]\s*", title)
        if len(segments) >= 2:
            # Second segment is usually the title/role
            role_text = segments[1].strip()
            if role_text and role_text.lower() != "linkedin":
                lead.title = role_text[:100]
        if len(segments) >= 3:
            company_text = segments[2].strip()
            if company_text and company_text.lower() != "linkedin":
                lead.company_name = company_text[:100]

        # Tags from snippet/title
        combined = (title + " " + snippet).lower()
        for tag in ["founder", "co-founder", "ceo", "cto", "coo", "vp", "director"]:
            if tag in combined:
                lead.tags.append(tag)

        return lead

    def _extract_name(self, title: str) -> str:
        # Remove " | LinkedIn" suffix
        title = re.sub(r"\s*[\|]\s*LinkedIn.*$", "", title, flags=re.I)
        # Take first segment
        parts = re.split(r"\s*[\|–\-]\s*", title)
        if parts:
            candidate = parts[0].strip()
            words = candidate.split()
            if 2 <= len(words) <= 4 and all(w[0].isupper() for w in words if w):
                return candidate
        return ""
