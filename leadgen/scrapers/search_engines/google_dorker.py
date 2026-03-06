"""Google Search dorking scraper — uses Google Custom Search JSON API (100 free/day).

Supports general search queries and site-specific dorking
(e.g., site:linkedin.com/in/ "John Smith" "Company").
"""
from __future__ import annotations

import logging
import os
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

GOOGLE_CSE_URL = "https://www.googleapis.com/customsearch/v1"


class GoogleDorker(BaseScraper):

    @property
    def name(self) -> str:
        return "google_dorker"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.SEARCH_ENGINE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def required_env_vars(self) -> list[str]:
        return ["GOOGLE_API_KEY", "GOOGLE_CSE_ID"]

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (10, 60.0)  # 100/day = ~10/6min

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        api_key = os.getenv("GOOGLE_API_KEY", "")
        cse_id = os.getenv("GOOGLE_CSE_ID", "")
        limiter = RateLimiter(*self.rate_limit)

        queries = self._build_queries(ctx)

        for query in queries:
            start = 1
            while start <= 30:  # Max 3 pages (30 results)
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
                    logger.warning(f"Google search failed for '{query}': {e}")
                    break

                items = data.get("items", [])
                if not items:
                    break

                for item in items:
                    lead = self._parse_result(item, ctx)
                    if lead:
                        yield lead

                start += 10

    def _build_queries(self, ctx: SearchContext) -> list[str]:
        queries = []

        # If we have company names + target roles, build people-search queries
        if ctx.company_names:
            roles = ctx.target_roles or ["founder", "ceo", "cto"]
            for company in ctx.company_names[:20]:  # Limit queries
                role_str = " OR ".join(f'"{r}"' for r in roles)
                queries.append(f'"{company}" ({role_str})')

        # General keyword queries
        for kw in ctx.keywords:
            queries.append(kw)

        return queries or ["startup founder"]

    def _parse_result(self, item: dict, ctx: SearchContext) -> Lead | None:
        title = item.get("title", "")
        link = item.get("link", "")
        snippet = item.get("snippet", "")

        lead = Lead(
            bio=snippet,
            source_platforms=["google_dorker"],
        )

        # Extract name from title
        name = self._extract_name_from_title(title)
        if name:
            lead.full_name = name
            parts = name.split(None, 1)
            if parts:
                lead.first_name = parts[0]
                lead.last_name = parts[1] if len(parts) > 1 else ""

        # Detect LinkedIn URL
        if "linkedin.com/in/" in link:
            lead.add_profile("linkedin", link)
            # Extract username
            match = re.search(r"linkedin\.com/in/([^/?]+)", link)
            if match:
                lead.profiles[-1].username = match.group(1)

        # Detect other profile URLs
        elif "github.com/" in link:
            lead.add_profile("github", link)
        elif "twitter.com/" in link or "x.com/" in link:
            lead.add_profile("twitter", link)
        elif "crunchbase.com/person/" in link:
            lead.add_profile("crunchbase", link)

        # Try to match company from context
        for company in ctx.company_names:
            if company.lower() in (title + snippet).lower():
                lead.company_name = company
                break

        # Extract title/role from snippet
        for role in ["founder", "co-founder", "ceo", "cto", "coo", "vp", "director"]:
            if role in snippet.lower():
                lead.tags.append(role)
                if not lead.title:
                    lead.title = role.title()

        if not lead.full_name and not lead.get_profile("linkedin"):
            return None

        return lead

    def _extract_name_from_title(self, title: str) -> str:
        """Try to extract a person's name from a search result title."""
        # "John Smith - Founder - Company | LinkedIn"
        title = re.sub(r"\s*[\|–\-]\s*(LinkedIn|Twitter|GitHub|Crunchbase).*$", "", title, flags=re.I)
        title = re.sub(r"\s*[\|–\-]\s*$", "", title)

        # Take first segment before dash
        parts = re.split(r"\s*[\|–\-]\s*", title)
        if parts:
            candidate = parts[0].strip()
            # Basic name validation (2-4 words, alpha)
            words = candidate.split()
            if 1 <= len(words) <= 5 and all(w[0].isupper() for w in words if w):
                return candidate
        return ""
