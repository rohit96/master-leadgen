"""Codewars — coding challenge platform profiles."""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)


class CodewarsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "codewars"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DEVELOPER

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (10, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        # Codewars API: look up users by username (from keywords)
        for kw in ctx.keywords[:15]:
            username = kw.strip().replace(" ", "")
            try:
                data = await fetch_json(
                    f"https://www.codewars.com/api/v1/users/{username}",
                    rate_limiter=limiter,
                )
                if not data or "username" not in data:
                    continue

                name = data.get("name", "") or data.get("username", "")
                lead = Lead(
                    full_name=name,
                    source_platforms=["codewars"],
                    tags=["developer", "competitive-programmer"],
                )
                lead.add_profile("codewars", f"https://www.codewars.com/users/{data['username']}")
                lead.signals["codewars_honor"] = data.get("honor", 0)
                lead.signals["codewars_rank"] = data.get("ranks", {}).get("overall", {}).get("name", "")
                lead.signals["codewars_completed"] = data.get("codeChallenges", {}).get("totalCompleted", 0)

                if data.get("clan"):
                    lead.company_name = data["clan"]

                yield lead
            except Exception as e:
                logger.debug(f"Codewars lookup failed for {username}: {e}")
