"""Web3/Crypto project scraper — finds dead crypto projects and their founders.

Uses CoinGecko free API + DeFi Llama for dead/low-TVL projects.
No API key needed for basic usage.
"""
from __future__ import annotations

import logging
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

COINGECKO_API = "https://api.coingecko.com/api/v3"
DEFILLAMA_API = "https://api.llama.fi"


class Web3Scraper(BaseScraper):

    @property
    def name(self) -> str:
        return "web3_crypto"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.CRYPTO_WEB3

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (10, 60.0)  # CoinGecko free: 10-30 req/min

    def supports_context(self, ctx: SearchContext) -> bool:
        has_crypto_keywords = any(
            kw in " ".join(ctx.keywords + ctx.target_industries).lower()
            for kw in ["crypto", "web3", "defi", "blockchain", "nft", "token"]
        )
        return bool(ctx.company_names) or has_crypto_keywords

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        # Search CoinGecko for matching projects
        for company in ctx.company_names:
            async for lead in self._search_coingecko(company, limiter):
                yield lead

        for kw in ctx.keywords:
            async for lead in self._search_coingecko(kw, limiter):
                yield lead

    async def _search_coingecko(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search CoinGecko for a project and extract team info."""
        try:
            data = await fetch_json(
                f"{COINGECKO_API}/search",
                params={"query": query},
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.debug(f"CoinGecko search failed for '{query}': {e}")
            return

        coins = data.get("coins", [])[:5]

        for coin in coins:
            coin_id = coin.get("id", "")
            if not coin_id:
                continue

            # Fetch detailed info
            try:
                detail = await fetch_json(
                    f"{COINGECKO_API}/coins/{coin_id}",
                    params={
                        "localization": "false",
                        "tickers": "false",
                        "market_data": "true",
                        "community_data": "true",
                        "developer_data": "false",
                        "sparkline": "false",
                    },
                    rate_limiter=limiter,
                    rotate_ua=False,
                )
            except Exception:
                continue

            project_name = detail.get("name", coin_id)

            # Check market status
            market = detail.get("market_data", {}) or {}
            current_price = market.get("current_price", {}).get("usd", 0) or 0
            ath = market.get("ath", {}).get("usd", 0) or 0
            market_cap = market.get("market_cap", {}).get("usd", 0) or 0

            # Detect dead/dying projects
            is_dead = False
            if ath and current_price:
                decline_pct = ((ath - current_price) / ath) * 100
                if decline_pct > 95:
                    is_dead = True

            if market_cap and market_cap < 10000:
                is_dead = True

            # Links
            links = detail.get("links", {}) or {}
            homepage = (links.get("homepage", []) or [""])[0]
            twitter = links.get("twitter_screen_name", "") or ""
            telegram = links.get("telegram_channel_identifier", "") or ""
            github_repos = links.get("repos_url", {}).get("github", []) or []

            # Description
            description = detail.get("description", {}).get("en", "") or ""

            # Create project-level lead
            lead = Lead(
                company_name=project_name,
                company_domain=homepage,
                bio=description[:500],
                industry="crypto",
                source_platforms=["web3_crypto"],
            )

            if is_dead:
                lead.tags.append("dead-startup")
                lead.signals["company_status"] = "likely_dead"

            lead.signals["crypto_price_usd"] = current_price
            lead.signals["crypto_ath_usd"] = ath
            lead.signals["crypto_market_cap"] = market_cap
            if ath and current_price:
                lead.signals["crypto_decline_pct"] = round(
                    ((ath - current_price) / ath) * 100, 1
                )

            lead.add_profile("coingecko", f"https://www.coingecko.com/en/coins/{coin_id}")

            if twitter:
                lead.add_profile("twitter", f"https://twitter.com/{twitter}", twitter)
            if github_repos:
                lead.add_profile("github", github_repos[0])

            # Try to extract founder names from description
            if description:
                founder_patterns = [
                    r"[Ff]ounded by ([A-Z][a-z]+ [A-Z][a-z]+)",
                    r"[Cc]reated by ([A-Z][a-z]+ [A-Z][a-z]+)",
                    r"[Cc]o-?founder[s]?\s+([A-Z][a-z]+ [A-Z][a-z]+)",
                ]
                for pattern in founder_patterns:
                    match = re.search(pattern, description)
                    if match:
                        lead.full_name = match.group(1)
                        lead.title = "Founder"
                        lead.tags.append("founder")
                        parts = lead.full_name.split(None, 1)
                        lead.first_name = parts[0]
                        lead.last_name = parts[1] if len(parts) > 1 else ""
                        break

            yield lead
