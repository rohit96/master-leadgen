"""TechCrunch scraper — finds startup news, shutdowns, and founder mentions.

Uses DuckDuckGo instant-answer API for TechCrunch-specific searches
(no API key needed) and parses results for people/company data.
Also falls back to Google/Bing if available.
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


class TechCrunchScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "techcrunch"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.NEWS_MEDIA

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
            queries = [
                f'site:techcrunch.com "{company}" shutdown OR "shutting down" OR closing',
                f'site:techcrunch.com "{company}" founder OR CEO',
                f'site:techcrunch.com "{company}" raises OR funding OR seed OR series',
            ]
            for query in queries:
                if has_google:
                    async for lead in self._search_google(query, company, limiter):
                        yield lead
                else:
                    async for lead in self._search_bing(query, company, limiter):
                        yield lead

        for kw in ctx.keywords:
            query = f'site:techcrunch.com {kw}'
            if has_google:
                async for lead in self._search_google(query, "", limiter):
                    yield lead
            else:
                async for lead in self._search_bing(query, "", limiter):
                    yield lead

    async def _search_google(
        self, query: str, company: str, limiter: RateLimiter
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
            logger.debug(f"TechCrunch Google search failed: {e}")
            return

        for item in data.get("items", []):
            lead = self._parse_article(
                item.get("title", ""),
                item.get("link", ""),
                item.get("snippet", ""),
                company,
            )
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
        except Exception as e:
            logger.debug(f"TechCrunch Bing search failed: {e}")
            return

        for page in data.get("webPages", {}).get("value", []):
            lead = self._parse_article(
                page.get("name", ""),
                page.get("url", ""),
                page.get("snippet", ""),
                company,
            )
            if lead:
                yield lead

    def _parse_article(
        self, title: str, url: str, snippet: str, company: str
    ) -> Lead | None:
        if not title:
            return None

        lead = Lead(
            company_name=company,
            bio=f"{title}. {snippet}"[:500],
            source_platforms=["techcrunch"],
        )
        lead.signals["source_url"] = url

        # Detect shutdown/closure
        combined = (title + " " + snippet).lower()
        if any(kw in combined for kw in ["shut down", "shutting down", "closing", "winds down", "ceased"]):
            lead.tags.append("dead-startup")
            lead.signals["company_status"] = "shut_down"

        # Detect funding (useful signal even for dead startups)
        funding_match = re.search(r"\$(\d+(?:\.\d+)?)\s*(M|million|B|billion)", combined, re.I)
        if funding_match:
            amount = float(funding_match.group(1))
            unit = funding_match.group(2).upper()
            if unit in ("M", "MILLION"):
                amount *= 1_000_000
            elif unit in ("B", "BILLION"):
                amount *= 1_000_000_000
            lead.signals["funding_raised_usd"] = int(amount)

        # Extract founder names
        name_patterns = [
            r"(?:founded by|co-founded by|founder)\s+([A-Z][a-z]+\s+[A-Z][a-z]+)",
            r"(?:CEO|CTO)\s+([A-Z][a-z]+\s+[A-Z][a-z]+)",
            r"([A-Z][a-z]+\s+[A-Z][a-z]+),?\s+(?:the\s+)?(?:founder|CEO|CTO|co-founder)",
        ]
        for pattern in name_patterns:
            match = re.search(pattern, title + " " + snippet)
            if match:
                name = match.group(1).strip()
                if 2 <= len(name.split()) <= 4:
                    lead.full_name = name
                    parts = name.split(None, 1)
                    lead.first_name = parts[0]
                    lead.last_name = parts[1] if len(parts) > 1 else ""

                    # Determine title from the match context
                    context = match.group(0).lower()
                    for role in ["founder", "co-founder", "ceo", "cto"]:
                        if role in context:
                            lead.title = role.title()
                            lead.tags.append(role)
                            break
                    break

        # Extract company name if not provided
        if not lead.company_name:
            # "CompanyName raises $X" or "CompanyName shuts down"
            company_match = re.match(
                r"^([A-Z][\w]+(?:\s+[A-Z][\w]+)*)\s+(?:raises|shuts|is|closes|winds)",
                title,
            )
            if company_match:
                lead.company_name = company_match.group(1)

        if not (lead.full_name or lead.company_name):
            return None

        return lead
