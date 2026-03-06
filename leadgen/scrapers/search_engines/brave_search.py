"""Brave Search API — 2000 free queries/month."""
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

BRAVE_URL = "https://api.search.brave.com/res/v1/web/search"


class BraveSearchScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "brave_search"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.SEARCH_ENGINE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def required_env_vars(self) -> list[str]:
        return ["BRAVE_API_KEY"]

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (1, 1.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        api_key = os.getenv("BRAVE_API_KEY", "")
        limiter = RateLimiter(*self.rate_limit)

        queries = []
        if ctx.company_names:
            roles = ctx.target_roles or ["founder", "ceo", "cto"]
            for company in ctx.company_names[:15]:
                role_str = " OR ".join(f'"{r}"' for r in roles)
                queries.append(f'"{company}" ({role_str})')
        queries.extend(ctx.keywords)

        for query in queries:
            try:
                data = await fetch_json(
                    BRAVE_URL,
                    params={"q": query, "count": 20},
                    headers={
                        "Accept": "application/json",
                        "Accept-Encoding": "gzip",
                        "X-Subscription-Token": api_key,
                    },
                    rate_limiter=limiter,
                )

                for result in data.get("web", {}).get("results", []):
                    lead = self._parse(result, ctx)
                    if lead:
                        yield lead
            except Exception as e:
                logger.debug(f"Brave search failed: {e}")

    def _parse(self, item: dict, ctx: SearchContext) -> Lead | None:
        title = item.get("title", "")
        url = item.get("url", "")
        desc = item.get("description", "")

        lead = Lead(bio=desc, source_platforms=["brave_search"])

        clean = re.sub(r"\s*[\|–\-]\s*(LinkedIn|Twitter|GitHub).*$", "", title, flags=re.I)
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
            if company.lower() in (title + desc).lower():
                lead.company_name = company
                break

        for role in ["founder", "co-founder", "ceo", "cto"]:
            if role in desc.lower():
                lead.tags.append(role)
                if not lead.title:
                    lead.title = role.title()

        if not lead.full_name and not lead.profiles:
            return None
        return lead
