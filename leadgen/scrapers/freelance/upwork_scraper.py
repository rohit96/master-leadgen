"""Upwork scraper — finds freelancers and agencies.

Uses Google/Bing dorking to find Upwork profiles
(direct Upwork scraping is blocked). Good for finding
technical talent and dev shop owners.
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


class UpworkScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "upwork"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.FREELANCE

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
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        has_google = bool(os.getenv("GOOGLE_API_KEY") and os.getenv("GOOGLE_CSE_ID"))

        queries = []
        for kw in ctx.keywords[:10]:
            queries.append(f'site:upwork.com/freelancers/ {kw}')
        for company in ctx.company_names[:5]:
            queries.append(f'site:upwork.com/agencies/ "{company}"')

        if not queries:
            queries = ['site:upwork.com/freelancers/ "founder" OR "CTO"']

        for query in queries:
            if has_google:
                async for lead in self._search_google(query, limiter):
                    yield lead
            else:
                async for lead in self._search_bing(query, limiter):
                    yield lead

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
            logger.debug(f"Upwork Google search failed: {e}")
            return

        for item in data.get("items", []):
            lead = self._parse_result(item)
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
            logger.debug(f"Upwork Bing search failed: {e}")
            return

        for page in data.get("webPages", {}).get("value", []):
            lead = self._parse_result({
                "title": page.get("name", ""),
                "link": page.get("url", ""),
                "snippet": page.get("snippet", ""),
            })
            if lead:
                yield lead

    def _parse_result(self, item: dict) -> Lead | None:
        title = item.get("title", "")
        link = item.get("link", "") or item.get("url", "")
        snippet = item.get("snippet", "")

        if "upwork.com" not in link:
            return None

        # Determine if freelancer or agency
        is_agency = "/agencies/" in link
        is_freelancer = "/freelancers/" in link or "/fl/" in link

        if not (is_agency or is_freelancer):
            return None

        # Extract name from title
        # "John Smith - Freelance Developer | Upwork"
        name = re.sub(r"\s*[\|–\-]\s*(?:Upwork|Freelance).*$", "", title, flags=re.I)
        name = name.strip()

        # For agencies, use the company name
        if is_agency:
            lead = Lead(
                company_name=name,
                bio=snippet[:500],
                source_platforms=["upwork"],
                tags=["dev-shop", "agency"],
            )
            lead.add_profile("upwork", link)
            return lead

        # For freelancers
        words = name.split()
        if len(words) < 2 or len(words) > 5:
            return None

        lead = Lead(
            full_name=name,
            bio=snippet[:500],
            source_platforms=["upwork"],
            tags=["freelancer"],
        )

        lead.add_profile("upwork", link)
        lead.first_name = words[0] if words else ""
        lead.last_name = words[-1] if len(words) > 1 else ""

        # Extract skills/role from snippet
        snippet_lower = snippet.lower()
        for tag in ["developer", "designer", "engineer", "architect", "consultant"]:
            if tag in snippet_lower:
                lead.tags.append(tag)
                if not lead.title:
                    lead.title = tag.title()

        # Rate/earnings signals
        rate_match = re.search(r"\$(\d+(?:\.\d+)?)/hr", snippet)
        if rate_match:
            lead.signals["hourly_rate_usd"] = float(rate_match.group(1))

        earnings_match = re.search(r"\$(\d+(?:K|k|\.\d+)?)\+?\s*(?:earned|total)", snippet)
        if earnings_match:
            lead.signals["total_earnings"] = earnings_match.group(1)

        return lead
