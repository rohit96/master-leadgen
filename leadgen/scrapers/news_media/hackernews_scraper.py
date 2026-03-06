"""Hacker News scraper — finds startup shutdown announcements.

Uses the Algolia-powered HN Search API (free, no key needed).
Searches for "Show HN", shutdown posts, and company mentions.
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

HN_SEARCH_API = "https://hn.algolia.com/api/v1"


class HackerNewsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "hackernews"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.NEWS_MEDIA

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

        # Search for company shutdown news
        for company in ctx.company_names:
            async for lead in self._search_company(company, limiter):
                yield lead

        # Search for general keywords
        for kw in ctx.keywords:
            async for lead in self._search_keyword(kw, limiter):
                yield lead

    async def _search_company(
        self, company: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search HN for mentions of a company (especially shutdown announcements)."""
        queries = [
            f'"{company}" shutdown',
            f'"{company}" closing',
            f'"{company}" acquired',
            f'"{company}" founder',
        ]

        for query in queries:
            try:
                data = await fetch_json(
                    f"{HN_SEARCH_API}/search",
                    params={
                        "query": query,
                        "tags": "story",
                        "hitsPerPage": 10,
                    },
                    rate_limiter=limiter,
                    rotate_ua=False,
                )
            except Exception as e:
                logger.debug(f"HN search failed for '{query}': {e}")
                continue

            for hit in data.get("hits", []):
                lead = self._parse_hn_hit(hit, company)
                if lead:
                    yield lead

    async def _search_keyword(
        self, keyword: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search HN for keyword-related stories."""
        try:
            data = await fetch_json(
                f"{HN_SEARCH_API}/search",
                params={
                    "query": keyword,
                    "tags": "story",
                    "hitsPerPage": 20,
                },
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.debug(f"HN search failed for '{keyword}': {e}")
            return

        for hit in data.get("hits", []):
            lead = self._parse_hn_hit(hit, "")
            if lead:
                yield lead

    def _parse_hn_hit(self, hit: dict, company: str) -> Lead | None:
        title = hit.get("title", "") or ""
        author = hit.get("author", "") or ""
        url = hit.get("url", "") or ""
        story_text = hit.get("story_text", "") or ""
        object_id = hit.get("objectID", "")
        points = hit.get("points", 0) or 0

        if not title:
            return None

        lead = Lead(
            company_name=company,
            bio=title[:500],
            source_platforms=["hackernews"],
        )

        # HN username as signal
        if author:
            lead.signals["hn_username"] = author
            lead.add_profile("hackernews", f"https://news.ycombinator.com/user?id={author}", author)

        # Story URL
        if url:
            lead.signals["source_url"] = url
        if object_id:
            lead.signals["hn_story_url"] = f"https://news.ycombinator.com/item?id={object_id}"

        lead.signals["hn_points"] = points

        # Try to extract founder name from title
        # "Show HN: Product – description" → author is likely the founder
        if title.lower().startswith("show hn"):
            lead.tags.append("maker")
            if author:
                lead.full_name = author  # HN username, not ideal but a signal

        # "Startup X is shutting down" patterns
        shutdown_match = re.search(
            r"(?:shutting down|closing|shut down|winding down|pivoting|acquired)",
            title, re.I,
        )
        if shutdown_match:
            lead.tags.append("dead-startup")
            lead.signals["company_status"] = "shut_down"

        # Extract name patterns from story text
        if story_text:
            founder_match = re.search(
                r"(?:I(?:'m| am)\s+)([A-Z][a-z]+(?:\s+[A-Z][a-z]+)+)",
                story_text,
            )
            if founder_match:
                name = founder_match.group(1)
                if 2 <= len(name.split()) <= 4:
                    lead.full_name = name
                    parts = name.split(None, 1)
                    lead.first_name = parts[0] if parts else ""
                    lead.last_name = parts[1] if len(parts) > 1 else ""
                    lead.title = "Founder"
                    lead.tags.append("founder")

        # If we got a company link, parse domain
        if url:
            domain_match = re.search(r"https?://(?:www\.)?([^/]+)", url)
            if domain_match:
                domain = domain_match.group(1)
                if domain not in ("github.com", "medium.com", "techcrunch.com"):
                    lead.company_domain = domain

        # Only return if we have something useful
        if not (lead.full_name or lead.company_name or lead.profiles):
            return None

        return lead
