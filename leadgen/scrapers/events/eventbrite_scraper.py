"""Eventbrite scraper — finds event organizers (often founders/entrepreneurs).

Uses Google/Bing dorking for Eventbrite pages since the API requires OAuth.
Event organizers in startup/tech space are often founders themselves.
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


class EventbriteScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "eventbrite"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.EVENTS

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

        queries = []
        for company in ctx.company_names[:10]:
            queries.append(f'site:eventbrite.com "{company}"')
        for kw in ctx.keywords[:5]:
            queries.append(f'site:eventbrite.com "{kw}" startup OR founder OR tech')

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
        except Exception:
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
        except Exception:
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

        if not title or "eventbrite.com" not in link:
            return None

        lead = Lead(
            bio=f"{title}. {snippet}"[:500],
            source_platforms=["eventbrite"],
            tags=["event-organizer"],
        )
        lead.signals["source_url"] = link

        # Extract organizer/speaker names
        combined = title + " " + snippet
        name_patterns = [
            r"(?:hosted by|organized by|presented by|speaker:?\s*)([A-Z][a-z]+\s+[A-Z][a-z]+)",
            r"(?:with|featuring)\s+([A-Z][a-z]+\s+[A-Z][a-z]+)",
        ]
        for pattern in name_patterns:
            match = re.search(pattern, combined, re.I)
            if match:
                name = match.group(1)
                if 2 <= len(name.split()) <= 4:
                    lead.full_name = name
                    parts = name.split(None, 1)
                    lead.first_name = parts[0]
                    lead.last_name = parts[1] if len(parts) > 1 else ""
                    break

        # Event title as company signal
        event_name = re.sub(r"\s*[\|–\-]\s*Eventbrite.*$", "", title, flags=re.I).strip()
        if event_name:
            lead.signals["event_name"] = event_name

        if not lead.full_name:
            return None

        return lead
