"""Google Scholar scraper — finds academics who are also startup founders.

Uses Google/Bing dorking for site:scholar.google.com results.
Academic founders often have strong technical credentials.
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

BING_SEARCH_URL = "https://api.bing.microsoft.com/v7.0/search"
GOOGLE_CSE_URL = "https://www.googleapis.com/customsearch/v1"


class GoogleScholarScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "google_scholar"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.ACADEMIC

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
        for kw in ctx.keywords[:5]:
            queries.append(f'site:scholar.google.com/citations {kw}')
        for company in ctx.company_names[:5]:
            queries.append(f'site:scholar.google.com/citations "{company}"')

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
                params={"key": api_key, "cx": cse_id, "q": query, "num": 10},
                rate_limiter=limiter,
            )
        except Exception as e:
            logger.debug(f"Scholar Google search failed: {e}")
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
            logger.debug(f"Scholar Bing search failed: {e}")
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

        # Extract name: "John Smith - Google Scholar"
        name = re.sub(r"\s*[-–|]\s*Google Scholar.*$", "", title, flags=re.I).strip()
        words = name.split()
        if len(words) < 2 or len(words) > 5:
            return None

        lead = Lead(
            full_name=name,
            bio=snippet[:500],
            source_platforms=["google_scholar"],
            tags=["academic"],
        )

        if "scholar.google.com" in link:
            lead.add_profile("google_scholar", link)

        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Extract signals from snippet
        cite_match = re.search(r"Cited by (\d+)", snippet)
        if cite_match:
            lead.signals["citation_count"] = int(cite_match.group(1))

        # Affiliation
        affiliation_match = re.search(
            r"(?:Professor|Researcher|Scientist|PhD|Postdoc)\s+(?:at|of)\s+(.+?)(?:\s*[-–]|\s*$)",
            snippet, re.I,
        )
        if affiliation_match:
            lead.company_name = affiliation_match.group(1).strip()
            lead.title = "Researcher"

        # AI/ML tags
        combined = (snippet + " " + title).lower()
        for tag_kw, tag in [
            ("machine learning", "ai-ml"),
            ("deep learning", "ai-ml"),
            ("artificial intelligence", "ai-ml"),
            ("natural language", "nlp"),
            ("computer vision", "cv"),
        ]:
            if tag_kw in combined and tag not in lead.tags:
                lead.tags.append(tag)

        return lead
