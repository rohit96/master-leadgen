"""CoinGecko scraper — finds crypto/Web3 projects and their teams."""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

CG_API = "https://api.coingecko.com/api/v3"


class CoinGeckoScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "coingecko"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.CRYPTO_WEB3

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (10, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        queries = ctx.company_names + ctx.keywords

        for query in queries[:10]:
            try:
                data = await fetch_json(
                    f"{CG_API}/search",
                    params={"query": query},
                    rate_limiter=limiter,
                )
                for coin in data.get("coins", [])[:5]:
                    coin_id = coin.get("id")
                    if not coin_id:
                        continue

                    detail = await fetch_json(
                        f"{CG_API}/coins/{coin_id}",
                        params={"localization": "false", "tickers": "false", "market_data": "false"},
                        rate_limiter=limiter,
                    )

                    links = detail.get("links", {})
                    lead = Lead(
                        company_name=detail.get("name", coin.get("name", "")),
                        bio=detail.get("description", {}).get("en", "")[:500],
                        source_platforms=["coingecko"],
                        tags=["crypto", "web3"],
                    )
                    lead.add_profile("coingecko", f"https://www.coingecko.com/en/coins/{coin_id}")

                    if links.get("homepage"):
                        lead.company_domain = links["homepage"][0] if links["homepage"] else ""
                    if links.get("twitter_screen_name"):
                        lead.add_profile("twitter", f"https://twitter.com/{links['twitter_screen_name']}")
                    if links.get("repos_url", {}).get("github"):
                        for gh in links["repos_url"]["github"][:1]:
                            lead.add_profile("github", gh)

                    yield lead
            except Exception as e:
                logger.debug(f"CoinGecko search failed: {e}")
