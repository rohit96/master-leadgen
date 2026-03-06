"""Bing Web Search dorking — 1000 free queries/month via Bing Search API."""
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


class BingDorker(BaseScraper):

    @property
    def name(self) -> str:
        return "bing_dorker"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.SEARCH_ENGINE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def required_env_vars(self) -> list[str]:
        return ["BING_API_KEY"]

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (3, 1.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        api_key = os.getenv("BING_API_KEY", "")
        limiter = RateLimiter(*self.rate_limit)

        queries = self._build_queries(ctx)

        for query in queries:
            offset = 0
            while offset < 30:
                try:
                    data = await fetch_json(
                        BING_SEARCH_URL,
                        params={"q": query, "count": 10, "offset": offset},
                        headers={"Ocp-Apim-Subscription-Key": api_key},
                        rate_limiter=limiter,
                    )
                except Exception as e:
                    logger.warning(f"Bing search failed: {e}")
                    break

                pages = data.get("webPages", {}).get("value", [])
                if not pages:
                    break

                for page in pages:
                    lead = self._parse_result(page, ctx)
                    if lead:
                        yield lead

                offset += 10

    def _build_queries(self, ctx: SearchContext) -> list[str]:
        queries = []
        if ctx.company_names:
            roles = ctx.target_roles or ["founder", "ceo", "cto"]
            for company in ctx.company_names[:15]:
                role_str = " OR ".join(f'"{r}"' for r in roles)
                queries.append(f'"{company}" ({role_str})')
        for kw in ctx.keywords:
            queries.append(kw)
        return queries or ["startup founder"]

    def _parse_result(self, item: dict, ctx: SearchContext) -> Lead | None:
        name = item.get("name", "")
        url = item.get("url", "")
        snippet = item.get("snippet", "")

        lead = Lead(bio=snippet, source_platforms=["bing_dorker"])

        # Clean name
        clean = re.sub(r"\s*[\|–\-]\s*(LinkedIn|Twitter|GitHub).*$", "", name, flags=re.I)
        parts = re.split(r"\s*[\|–\-]\s*", clean)
        if parts:
            candidate = parts[0].strip()
            words = candidate.split()
            if 1 <= len(words) <= 5:
                lead.full_name = candidate

        if "linkedin.com/in/" in url:
            lead.add_profile("linkedin", url)
        elif "github.com/" in url:
            lead.add_profile("github", url)
        elif "crunchbase.com/person/" in url:
            lead.add_profile("crunchbase", url)

        for company in ctx.company_names:
            if company.lower() in (name + snippet).lower():
                lead.company_name = company
                break

        for role in ["founder", "co-founder", "ceo", "cto"]:
            if role in snippet.lower():
                lead.tags.append(role)
                if not lead.title:
                    lead.title = role.title()

        if not lead.full_name and not lead.profiles:
            return None
        return lead
