"""Stack Overflow scraper — finds developers via the StackExchange API.

Searches users by reputation and name, extracting profile data
including location, bio/about, website, and reputation signals.

API docs: https://api.stackexchange.com/docs
"""
from __future__ import annotations

import logging
import os
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

SO_API = "https://api.stackexchange.com/2.3"


class StackOverflowScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "stackoverflow"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DEVELOPER

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # SE API: 300 requests per day without key, 10000 with key
        return (25, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        api_key = os.getenv("STACKEXCHANGE_KEY", "")
        seen_ids: set[int] = set()

        # Search by keyword
        for kw in ctx.keywords:
            async for lead in self._search_users(kw, limiter, api_key, seen_ids):
                yield lead

        # Search by company name (people who work there often mention it)
        for company in ctx.company_names:
            async for lead in self._search_users(company, limiter, api_key, seen_ids):
                yield lead

        # Search by target roles as tags (e.g. "python", "machine-learning")
        for role in ctx.target_roles:
            async for lead in self._search_top_answerers(
                role, limiter, api_key, seen_ids
            ):
                yield lead

    async def _search_users(
        self,
        query: str,
        limiter: RateLimiter,
        api_key: str,
        seen: set[int],
    ) -> AsyncIterator[Lead]:
        """Search SO users by name/keyword."""
        params: dict[str, str | int] = {
            "order": "desc",
            "sort": "reputation",
            "inname": query,
            "site": "stackoverflow",
            "pagesize": 25,
            "filter": "!BTeL*Mba6CVIwS",  # Include about_me, website_url
        }
        if api_key:
            params["key"] = api_key

        try:
            data = await fetch_json(
                f"{SO_API}/users",
                rate_limiter=limiter,
                params=params,
            )

            items = data.get("items", []) if isinstance(data, dict) else []
            for user in items:
                user_id = user.get("user_id", 0)
                if user_id in seen:
                    continue
                seen.add(user_id)

                lead = self._parse_user(user)
                if lead:
                    yield lead

            # Log quota info
            quota_remaining = data.get("quota_remaining", "?")
            logger.debug(f"SO API quota remaining: {quota_remaining}")

        except Exception as e:
            logger.debug(f"SO user search failed for '{query}': {e}")

    async def _search_top_answerers(
        self,
        tag: str,
        limiter: RateLimiter,
        api_key: str,
        seen: set[int],
    ) -> AsyncIterator[Lead]:
        """Find top answerers for a tag (technology area)."""
        encoded_tag = quote_plus(tag)
        params: dict[str, str | int] = {
            "site": "stackoverflow",
            "pagesize": 20,
        }
        if api_key:
            params["key"] = api_key

        try:
            data = await fetch_json(
                f"{SO_API}/tags/{encoded_tag}/top-answerers/all_time",
                rate_limiter=limiter,
                params=params,
            )

            items = data.get("items", []) if isinstance(data, dict) else []
            for item in items:
                user = item.get("user", {})
                user_id = user.get("user_id", 0)
                if user_id in seen:
                    continue
                seen.add(user_id)

                # Fetch full profile for this user
                lead = await self._fetch_user_detail(
                    user_id, limiter, api_key
                )
                if lead:
                    lead.tags.append(f"top-answerer-{tag}")
                    lead.signals["so_tag_score"] = item.get("score", 0)
                    lead.signals["so_post_count"] = item.get("post_count", 0)
                    yield lead

        except Exception as e:
            logger.debug(f"SO top answerers failed for tag '{tag}': {e}")

    async def _fetch_user_detail(
        self,
        user_id: int,
        limiter: RateLimiter,
        api_key: str,
    ) -> Lead | None:
        """Fetch full user profile by ID."""
        params: dict[str, str | int] = {
            "site": "stackoverflow",
            "filter": "!BTeL*Mba6CVIwS",
        }
        if api_key:
            params["key"] = api_key

        try:
            data = await fetch_json(
                f"{SO_API}/users/{user_id}",
                rate_limiter=limiter,
                params=params,
            )
            items = data.get("items", []) if isinstance(data, dict) else []
            if items:
                return self._parse_user(items[0])
        except Exception:
            pass
        return None

    def _parse_user(self, user: dict) -> Lead | None:
        """Convert an SO user dict into a Lead."""
        name = user.get("display_name", "").strip()
        if not name:
            return None

        # SO returns HTML entities in about_me
        about = user.get("about_me", "") or ""
        # Strip basic HTML tags for a cleaner bio
        import re

        about_clean = re.sub(r"<[^>]+>", " ", about).strip()
        about_clean = re.sub(r"\s+", " ", about_clean)[:500]

        location = user.get("location", "") or ""
        website = user.get("website_url", "") or ""

        lead = Lead(
            full_name=name,
            bio=about_clean,
            location=location,
            source_platforms=["stackoverflow"],
        )

        # Profile link
        profile_url = user.get("link", "")
        user_id = user.get("user_id", 0)
        if profile_url:
            lead.add_profile(
                "stackoverflow",
                profile_url,
                str(user_id),
            )

        # Parse name
        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Website
        if website:
            lead.company_domain = website
            if "linkedin.com/in/" in website:
                lead.add_profile("linkedin", website)
            elif "twitter.com/" in website or "x.com/" in website:
                lead.add_profile("twitter", website)
            elif "github.com/" in website:
                lead.add_profile("github", website)

        # Signals
        lead.signals["so_reputation"] = user.get("reputation", 0)
        lead.signals["so_gold_badges"] = (
            user.get("badge_counts", {}).get("gold", 0)
        )
        lead.signals["so_silver_badges"] = (
            user.get("badge_counts", {}).get("silver", 0)
        )
        lead.signals["so_bronze_badges"] = (
            user.get("badge_counts", {}).get("bronze", 0)
        )
        lead.signals["so_answer_count"] = user.get("answer_count", 0)
        lead.signals["so_question_count"] = user.get("question_count", 0)

        # Tags from bio
        bio_lower = about_clean.lower()
        for tag in ["founder", "co-founder", "ceo", "cto", "freelancer", "consultant"]:
            if tag in bio_lower:
                lead.tags.append(tag)
                if not lead.title and tag in ["founder", "ceo", "cto"]:
                    lead.title = tag.title()

        # High-rep users are valuable
        rep = user.get("reputation", 0)
        if rep >= 100000:
            lead.tags.append("high-reputation")
        elif rep >= 10000:
            lead.tags.append("established-contributor")

        lead.set_scraped_now()
        return lead
