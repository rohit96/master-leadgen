"""DeFi Llama scraper — finds DeFi protocol teams and founders.

Uses the free DeFi Llama API (llama.fi) to search for protocols,
extract team/founder information, TVL data, chain deployments, and
social links.

No API key required. Completely free and open.
"""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

DEFI_LLAMA_API = "https://api.llama.fi"


class DefiLlamaScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "defi_llama"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.CRYPTO_WEB3

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (15, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        # Fetch the full protocol list once, then filter locally
        try:
            protocols = await fetch_json(
                f"{DEFI_LLAMA_API}/protocols",
                rate_limiter=limiter,
            )
        except Exception as e:
            logger.warning(f"DeFi Llama protocols fetch failed: {e}")
            return

        if not isinstance(protocols, list):
            return

        queries = list(ctx.keywords) + list(ctx.company_names)
        query_lower = [q.lower() for q in queries]

        seen_slugs: set[str] = set()

        for protocol in protocols:
            if not isinstance(protocol, dict):
                continue

            proto_name = (protocol.get("name", "") or "").strip()
            proto_slug = (protocol.get("slug", "") or "").strip()
            proto_symbol = (protocol.get("symbol", "") or "").strip()

            if not proto_name:
                continue

            # Check if protocol matches any query
            name_lower = proto_name.lower()
            slug_lower = proto_slug.lower()
            symbol_lower = proto_symbol.lower()

            matched = any(
                q in name_lower or q in slug_lower or q in symbol_lower
                or name_lower in q or slug_lower in q
                for q in query_lower
            )

            if not matched:
                continue

            if proto_slug in seen_slugs:
                continue
            seen_slugs.add(proto_slug)

            try:
                lead = self._parse_protocol(protocol)
                if lead:
                    yield lead
            except Exception as e:
                logger.debug(f"Failed to parse DeFi Llama protocol '{proto_name}': {e}")

            # Cap matched protocols
            if len(seen_slugs) >= 30:
                break

    def _parse_protocol(self, protocol: dict) -> Lead | None:
        """Parse a single DeFi Llama protocol record."""
        name = (protocol.get("name", "") or "").strip()
        slug = (protocol.get("slug", "") or "").strip()
        symbol = (protocol.get("symbol", "") or "").strip()
        category = (protocol.get("category", "") or "").strip()
        description = (protocol.get("description", "") or "").strip()
        url = (protocol.get("url", "") or "").strip()
        logo = (protocol.get("logo", "") or "").strip()
        tvl = protocol.get("tvl", 0) or 0
        chain = (protocol.get("chain", "") or "").strip()
        chains = protocol.get("chains", []) or []

        # Social links
        twitter = (protocol.get("twitter", "") or "").strip()
        gecko_id = (protocol.get("gecko_id", "") or "").strip()
        github_repos = protocol.get("github", []) or []
        audit_links = protocol.get("audit_links", []) or []

        # DeFi Llama tracks protocols, not individuals — create a company-type lead
        lead = Lead(
            full_name=name,
            company_name=name,
            bio=description[:500] if description else "",
            source_platforms=["defi_llama"],
            tags=["crypto", "web3", "defi"],
        )

        if url:
            lead.company_domain = url
            lead.add_profile("website", url)

        # DeFi Llama profile
        if slug:
            lead.add_profile(
                "defi_llama",
                f"https://defillama.com/protocol/{slug}",
                slug,
            )

        # Twitter
        if twitter:
            lead.add_profile("twitter", f"https://twitter.com/{twitter}", twitter)

        # GitHub
        for gh_url in github_repos[:3]:
            if isinstance(gh_url, str) and gh_url:
                lead.add_profile("github", gh_url)

        # CoinGecko
        if gecko_id:
            lead.add_profile("coingecko", f"https://www.coingecko.com/en/coins/{gecko_id}")

        # Signals
        lead.signals["tvl_usd"] = round(tvl, 2) if isinstance(tvl, (int, float)) else 0
        if symbol:
            lead.signals["token_symbol"] = symbol
        if category:
            lead.signals["defi_category"] = category
            lead.industry = f"DeFi - {category}"
            lead.tags.append(f"defi:{category.lower().replace(' ', '-')}")
        if chain:
            lead.signals["primary_chain"] = chain
        if chains:
            lead.signals["chains"] = "; ".join(str(c) for c in chains[:10])
            for c in chains[:3]:
                lead.tags.append(f"chain:{str(c).lower()}")
        if audit_links:
            lead.signals["audit_count"] = len(audit_links)
            lead.tags.append("audited")

        # TVL-based tags
        if isinstance(tvl, (int, float)):
            if tvl >= 1_000_000_000:
                lead.tags.append("tvl-billion")
            elif tvl >= 100_000_000:
                lead.tags.append("tvl-100m+")
            elif tvl >= 10_000_000:
                lead.tags.append("tvl-10m+")
            elif tvl >= 1_000_000:
                lead.tags.append("tvl-1m+")

        lead.set_scraped_now()
        return lead
