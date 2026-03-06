"""G2 / Capterra scraper — finds SaaS products and their founders.

Uses Google/Bing dorking for G2.com and Capterra.com product pages.
Useful for finding SaaS companies (dead or alive) and their teams.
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


class G2Scraper(BaseScraper):

    @property
    def name(self) -> str:
        return "g2_capterra"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.REVIEW_SITE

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
        has_google = bool(os.getenv("GOOGLE_API_KEY") and os.getenv("GOOGLE_CSE_ID"))

        for company in ctx.company_names[:15]:
            query = f'site:g2.com OR site:capterra.com "{company}"'
            if has_google:
                async for lead in self._search_google(query, company, limiter):
                    yield lead
            else:
                async for lead in self._search_bing(query, company, limiter):
                    yield lead

    async def _search_google(
        self, query: str, company: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        api_key = os.getenv("GOOGLE_API_KEY", "")
        cse_id = os.getenv("GOOGLE_CSE_ID", "")

        try:
            data = await fetch_json(
                GOOGLE_CSE_URL,
                params={"key": api_key, "cx": cse_id, "q": query, "num": 10},
                rate_limiter=limiter,
            )
        except Exception:
            return

        for item in data.get("items", []):
            lead = self._parse_result(item, company)
            if lead:
                yield lead

    async def _search_bing(
        self, query: str, company: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        api_key = os.getenv("BING_API_KEY", "")

        try:
            data = await fetch_json(
                BING_SEARCH_URL,
                params={"q": query, "count": 10},
                headers={"Ocp-Apim-Subscription-Key": api_key},
                rate_limiter=limiter,
            )
        except Exception:
            return

        for page in data.get("webPages", {}).get("value", []):
            lead = self._parse_result(
                {"title": page.get("name", ""), "link": page.get("url", ""), "snippet": page.get("snippet", "")},
                company,
            )
            if lead:
                yield lead

    def _parse_result(self, item: dict, company: str) -> Lead | None:
        title = item.get("title", "")
        link = item.get("link", "") or item.get("url", "")
        snippet = item.get("snippet", "")

        if not title:
            return None

        lead = Lead(
            company_name=company,
            bio=f"{title}. {snippet}"[:500],
            source_platforms=["g2_capterra"],
        )
        lead.signals["source_url"] = link

        if "g2.com" in link:
            lead.signals["review_platform"] = "g2"
            lead.add_profile("g2", link)
        elif "capterra.com" in link:
            lead.signals["review_platform"] = "capterra"

        # Extract rating
        rating_match = re.search(r"(\d+(?:\.\d+)?)\s*/\s*5|(\d+(?:\.\d+)?)\s*(?:stars?|rating)", snippet, re.I)
        if rating_match:
            rating = rating_match.group(1) or rating_match.group(2)
            lead.signals["product_rating"] = float(rating)

        # Review count
        review_match = re.search(r"(\d+)\s*(?:reviews?|ratings?)", snippet, re.I)
        if review_match:
            lead.signals["review_count"] = int(review_match.group(1))

        # Category
        cat_match = re.search(r"in\s+([\w\s]+?)(?:\s+software|\s+tool|\s+platform)", snippet, re.I)
        if cat_match:
            lead.industry = cat_match.group(1).strip()

        # "No longer available" / deprecated signals
        if any(kw in snippet.lower() for kw in ["no longer available", "discontinued", "deprecated", "sunset"]):
            lead.tags.append("dead-startup")
            lead.signals["company_status"] = "discontinued"

        lead.tags.append("saas")
        return lead
