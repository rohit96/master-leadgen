"""Keybase scraper — finds users and their verified identities across platforms.

Uses the Keybase public API to search for users and extract their
verified proofs (GitHub, Twitter, Reddit, personal websites) and PGP keys.
"""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

KEYBASE_API = "https://keybase.io/_/api/1.0"


class KeybaseScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "keybase"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.AGGREGATOR

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (20, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        queries = list(ctx.keywords)
        for company in ctx.company_names:
            if company not in queries:
                queries.append(company)

        for query in queries[:15]:
            async for lead in self._autocomplete_search(query, limiter):
                yield lead

    async def _autocomplete_search(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search Keybase via the autocomplete API."""
        url = f"{KEYBASE_API}/user/autocomplete.json"
        params = {"q": query}

        try:
            data = await fetch_json(
                url,
                params=params,
                rate_limiter=limiter,
            )
        except Exception as e:
            logger.warning(f"Keybase autocomplete failed for '{query}': {e}")
            return

        completions = data.get("completions", [])
        if not completions:
            return

        seen_usernames: set[str] = set()

        for completion in completions:
            components = completion.get("components", {})
            username_comp = components.get("username", {})
            username = username_comp.get("val", "").strip() if isinstance(username_comp, dict) else ""

            if not username or username in seen_usernames:
                continue
            seen_usernames.add(username)

            # Fetch full profile for each discovered user
            try:
                lead = await self._fetch_user_profile(username, limiter)
                if lead:
                    yield lead
            except Exception as e:
                logger.debug(f"Keybase profile fetch failed for {username}: {e}")

    async def _fetch_user_profile(
        self, username: str, limiter: RateLimiter
    ) -> Lead | None:
        """Fetch a full Keybase user profile by username."""
        url = f"{KEYBASE_API}/user/lookup.json"
        params = {"usernames": username, "fields": "profile,proofs_summary,cryptocurrency_addresses"}

        try:
            data = await fetch_json(
                url,
                params=params,
                rate_limiter=limiter,
            )
        except Exception:
            return None

        them = data.get("them", [])
        if not them:
            return None

        user = them[0] if isinstance(them, list) else them
        if not isinstance(user, dict):
            return None

        # Basic profile
        profile = user.get("profile", {}) or {}
        full_name = (profile.get("full_name", "") or "").strip()
        bio = (profile.get("bio", "") or "").strip()
        location = (profile.get("location", "") or "").strip()

        # If no full name, use the username
        display_name = full_name or username

        lead = Lead(
            full_name=display_name,
            bio=bio[:500] if bio else "",
            location=location,
            source_platforms=["keybase"],
            tags=["identity-verified"],
        )

        parts = display_name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Keybase profile
        lead.add_profile(
            "keybase",
            f"https://keybase.io/{username}",
            username,
        )

        # Extract verified proofs
        proofs_summary = user.get("proofs_summary", {}) or {}
        all_proofs = proofs_summary.get("all", []) or []

        proof_platforms: list[str] = []

        for proof in all_proofs:
            if not isinstance(proof, dict):
                continue

            proof_type = proof.get("proof_type", "")
            nametag = proof.get("nametag", "")
            service_url = proof.get("service_url", "") or ""
            state = proof.get("state", 0)

            # state=1 means verified
            is_verified = state == 1

            if proof_type == "github" or "github" in str(proof.get("proof_type", "")):
                if nametag:
                    lead.add_profile(
                        "github",
                        f"https://github.com/{nametag}",
                        nametag,
                    )
                    if is_verified:
                        gh_profile = lead.get_profile("github")
                        if gh_profile:
                            gh_profile.verified = True
                    proof_platforms.append("github")

            elif proof_type == "twitter" or "twitter" in str(proof.get("proof_type", "")):
                if nametag:
                    lead.add_profile(
                        "twitter",
                        f"https://twitter.com/{nametag}",
                        nametag,
                    )
                    if is_verified:
                        tw_profile = lead.get_profile("twitter")
                        if tw_profile:
                            tw_profile.verified = True
                    proof_platforms.append("twitter")

            elif proof_type == "reddit" or "reddit" in str(proof.get("proof_type", "")):
                if nametag:
                    lead.add_profile(
                        "reddit",
                        f"https://www.reddit.com/user/{nametag}",
                        nametag,
                    )
                    proof_platforms.append("reddit")

            elif proof_type == "hackernews" or "hackernews" in str(proof.get("proof_type", "")):
                if nametag:
                    lead.add_profile(
                        "hackernews",
                        f"https://news.ycombinator.com/user?id={nametag}",
                        nametag,
                    )
                    proof_platforms.append("hackernews")

            elif proof_type == "dns" or "dns" in str(proof.get("proof_type", "")):
                # Domain ownership proof
                if nametag:
                    domain = nametag
                    lead.add_profile("website", f"https://{domain}")
                    if not lead.company_domain:
                        lead.company_domain = domain
                    proof_platforms.append("dns")

            elif proof_type == "generic_web_site" or "web_site" in str(proof.get("proof_type", "")):
                if service_url:
                    lead.add_profile("website", service_url)
                    if not lead.company_domain:
                        lead.company_domain = service_url
                    proof_platforms.append("website")

            elif proof_type == "mastodon" or "mastodon" in str(proof.get("proof_type", "")):
                if service_url:
                    lead.add_profile("mastodon", service_url, nametag)
                    proof_platforms.append("mastodon")

        # PGP keys
        public_keys = user.get("public_keys", {}) or {}
        pgp_keys = public_keys.get("pgp_public_keys", []) or []
        primary_key = public_keys.get("primary", {}) or {}

        has_pgp = bool(pgp_keys) or bool(primary_key.get("key_fingerprint"))

        if has_pgp:
            lead.tags.append("has-pgp-key")
            fingerprint = primary_key.get("key_fingerprint", "")
            if fingerprint:
                lead.signals["pgp_fingerprint"] = fingerprint

        lead.signals["pgp_key_count"] = len(pgp_keys)

        # Cryptocurrency addresses
        crypto_addresses = user.get("cryptocurrency_addresses", {}) or {}
        crypto_types = []
        for crypto_type, addresses in crypto_addresses.items():
            if addresses:
                crypto_types.append(crypto_type)
                lead.tags.append(f"crypto:{crypto_type}")

        if crypto_types:
            lead.signals["crypto_types"] = "; ".join(crypto_types)

        # Signals summary
        lead.signals["keybase_username"] = username
        lead.signals["verified_proof_count"] = len(all_proofs)
        lead.signals["verified_platforms"] = "; ".join(proof_platforms)

        if len(proof_platforms) >= 3:
            lead.tags.append("multi-platform-verified")

        # Tags from bio
        if bio:
            bio_lower = bio.lower()
            for tag_kw in [
                "developer", "engineer", "designer", "founder",
                "security", "crypto", "open source",
            ]:
                if tag_kw in bio_lower:
                    lead.tags.append(tag_kw.replace(" ", "-"))

        lead.set_scraped_now()
        return lead
