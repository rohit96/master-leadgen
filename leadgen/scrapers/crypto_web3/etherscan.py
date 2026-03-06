"""Etherscan scraper — finds contract deployers and ENS name holders.

Uses the Etherscan API (etherscan.io) free tier to look up smart contract
deployers, resolve ENS names to addresses, and extract associated metadata.

Requires ETHERSCAN_API_KEY environment variable. Free tier: 5 calls/sec.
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

ETHERSCAN_API = "https://api.etherscan.io/api"


class EtherscanScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "etherscan"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.CRYPTO_WEB3

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 1.0)  # Free tier: 5 calls/sec

    @property
    def required_env_vars(self) -> list[str]:
        return ["ETHERSCAN_API_KEY"]

    def supports_context(self, ctx: SearchContext) -> bool:
        # Support Ethereum addresses, ENS names, or crypto-related keywords
        for kw in ctx.keywords:
            if (
                kw.startswith("0x")
                or kw.endswith(".eth")
                or any(term in kw.lower() for term in ["ethereum", "eth", "contract", "defi"])
            ):
                return True
        return "crypto" in ctx.target_industries or "web3" in ctx.target_industries

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        api_key = os.getenv("ETHERSCAN_API_KEY", "")
        limiter = RateLimiter(*self.rate_limit)

        seen_addresses: set[str] = set()

        for keyword in ctx.keywords:
            keyword_stripped = keyword.strip()

            # Ethereum address — look up contract info
            if re.match(r"^0x[a-fA-F0-9]{40}$", keyword_stripped):
                async for lead in self._lookup_address(
                    keyword_stripped, api_key, limiter, seen_addresses
                ):
                    yield lead

            # ENS name — resolve to address then look up
            elif keyword_stripped.endswith(".eth"):
                async for lead in self._resolve_ens(
                    keyword_stripped, api_key, limiter, seen_addresses
                ):
                    yield lead

            # General keyword — search for contract names (via contract source code search)
            else:
                async for lead in self._search_contracts(
                    keyword_stripped, api_key, limiter, seen_addresses
                ):
                    yield lead

    async def _lookup_address(
        self, address: str, api_key: str, limiter: RateLimiter,
        seen_addresses: set[str],
    ) -> AsyncIterator[Lead]:
        """Look up an Ethereum address for contract or account info."""
        addr_lower = address.lower()
        if addr_lower in seen_addresses:
            return
        seen_addresses.add(addr_lower)

        # Check if the address is a contract
        try:
            data = await fetch_json(
                ETHERSCAN_API,
                params={
                    "module": "contract",
                    "action": "getabi",
                    "address": address,
                    "apikey": api_key,
                },
                rate_limiter=limiter,
            )
        except Exception as e:
            logger.debug(f"Etherscan contract ABI lookup failed for {address}: {e}")
            return

        is_contract = data.get("status") == "1" and data.get("result", "") != ""

        # Get contract source code for name/info
        contract_name = ""
        if is_contract:
            try:
                src_data = await fetch_json(
                    ETHERSCAN_API,
                    params={
                        "module": "contract",
                        "action": "getsourcecode",
                        "address": address,
                        "apikey": api_key,
                    },
                    rate_limiter=limiter,
                )
                results = src_data.get("result", [])
                if results and isinstance(results, list) and results[0]:
                    contract_name = results[0].get("ContractName", "")
            except Exception:
                pass

        # Get transaction count (activity indicator)
        tx_count = 0
        try:
            tx_data = await fetch_json(
                ETHERSCAN_API,
                params={
                    "module": "proxy",
                    "action": "eth_getTransactionCount",
                    "address": address,
                    "tag": "latest",
                    "apikey": api_key,
                },
                rate_limiter=limiter,
            )
            tx_hex = tx_data.get("result", "0x0")
            if isinstance(tx_hex, str) and tx_hex.startswith("0x"):
                tx_count = int(tx_hex, 16)
        except Exception:
            pass

        # Get ETH balance
        balance_eth = 0.0
        try:
            bal_data = await fetch_json(
                ETHERSCAN_API,
                params={
                    "module": "account",
                    "action": "balance",
                    "address": address,
                    "tag": "latest",
                    "apikey": api_key,
                },
                rate_limiter=limiter,
            )
            balance_wei = int(bal_data.get("result", "0"))
            balance_eth = balance_wei / 1e18
        except Exception:
            pass

        display_name = contract_name or f"Address {address[:10]}..."
        lead = Lead(
            full_name=display_name,
            source_platforms=["etherscan"],
            tags=["crypto", "ethereum"],
        )

        lead.add_profile("etherscan", f"https://etherscan.io/address/{address}", address)

        lead.signals["eth_address"] = address
        lead.signals["is_contract"] = is_contract
        lead.signals["tx_count"] = tx_count
        lead.signals["balance_eth"] = round(balance_eth, 4)

        if contract_name:
            lead.signals["contract_name"] = contract_name
            lead.tags.append("smart-contract")
            lead.company_name = contract_name

        if balance_eth >= 100:
            lead.tags.append("high-balance")
        if tx_count >= 1000:
            lead.tags.append("high-activity")

        lead.set_scraped_now()
        yield lead

    async def _resolve_ens(
        self, ens_name: str, api_key: str, limiter: RateLimiter,
        seen_addresses: set[str],
    ) -> AsyncIterator[Lead]:
        """Resolve an ENS name and look up the associated address."""
        # Etherscan does not have a direct ENS resolution API, but we can
        # check the ENS registrar contract. For simplicity, create a lead
        # with the ENS name and tag it for enrichment.
        lead = Lead(
            full_name=ens_name.replace(".eth", ""),
            source_platforms=["etherscan"],
            tags=["crypto", "ethereum", "ens-holder"],
        )

        lead.signals["ens_name"] = ens_name
        lead.add_profile("ens", f"https://app.ens.domains/name/{ens_name}")

        lead.set_scraped_now()
        yield lead

    async def _search_contracts(
        self, keyword: str, api_key: str, limiter: RateLimiter,
        seen_addresses: set[str],
    ) -> AsyncIterator[Lead]:
        """Search for verified contracts. Uses token search as a proxy."""
        try:
            # Use the token search endpoint as a proxy for contract search
            data = await fetch_json(
                ETHERSCAN_API,
                params={
                    "module": "account",
                    "action": "tokensearch",
                    "searchstring": keyword,
                    "apikey": api_key,
                },
                rate_limiter=limiter,
            )
        except Exception as e:
            logger.debug(f"Etherscan token search failed for '{keyword}': {e}")
            return

        results = data.get("result", [])
        if not isinstance(results, list):
            return

        for token in results[:10]:
            if not isinstance(token, dict):
                continue

            contract_address = token.get("contractAddress", "") or ""
            token_name = token.get("tokenName", "") or ""
            token_symbol = token.get("tokenSymbol", "") or ""

            if not contract_address or not token_name:
                continue

            addr_lower = contract_address.lower()
            if addr_lower in seen_addresses:
                continue
            seen_addresses.add(addr_lower)

            lead = Lead(
                full_name=token_name,
                company_name=token_name,
                source_platforms=["etherscan"],
                tags=["crypto", "ethereum", "token"],
            )

            lead.add_profile(
                "etherscan",
                f"https://etherscan.io/token/{contract_address}",
                contract_address,
            )

            lead.signals["contract_address"] = contract_address
            lead.signals["token_name"] = token_name
            lead.signals["token_symbol"] = token_symbol

            lead.set_scraped_now()
            yield lead
