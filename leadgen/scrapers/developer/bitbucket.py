"""Bitbucket — Atlassian code hosting, public user/workspace profiles."""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

BB_API = "https://api.bitbucket.org/2.0"


class BitbucketScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "bitbucket"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DEVELOPER

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (10, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        # Search public repositories and extract owners
        queries = list(ctx.keywords[:5])
        for company in ctx.company_names[:10]:
            queries.append(company)

        seen = set()
        for query in queries:
            try:
                data = await fetch_json(
                    f"{BB_API}/repositories",
                    params={"q": f'name ~ "{query}"', "pagelen": 20},
                    rate_limiter=limiter,
                )

                for repo in data.get("values", []):
                    owner = repo.get("owner", {})
                    username = owner.get("username", "") or owner.get("nickname", "")
                    display_name = owner.get("display_name", "")

                    if username in seen or not username:
                        continue
                    seen.add(username)

                    lead = Lead(
                        full_name=display_name or username,
                        source_platforms=["bitbucket"],
                        tags=["developer"],
                    )
                    lead.add_profile(
                        "bitbucket",
                        f"https://bitbucket.org/{username}",
                    )

                    # Try to get more user info
                    try:
                        user_data = await fetch_json(
                            f"{BB_API}/users/{username}",
                            rate_limiter=limiter,
                        )
                        if user_data.get("website"):
                            lead.signals["website"] = user_data["website"]
                        if user_data.get("location"):
                            lead.location = user_data["location"]
                    except Exception:
                        pass

                    for company in ctx.company_names:
                        if company.lower() in (display_name + username).lower():
                            lead.company_name = company

                    yield lead
            except Exception as e:
                logger.debug(f"Bitbucket search failed: {e}")
