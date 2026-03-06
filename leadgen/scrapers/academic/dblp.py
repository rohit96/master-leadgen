"""DBLP scraper — finds computer science researchers via the DBLP API.

Uses the free DBLP API (dblp.org) to search for authors in the computer
science bibliography and extract profile data including name, affiliation,
publication count, and links to publications.

No API key required. DBLP is a comprehensive CS bibliography.
"""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

DBLP_API = "https://dblp.org/search/author/api"
DBLP_PERSON_API = "https://dblp.org/pid"


class DblpScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "dblp"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.ACADEMIC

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

        seen_urls: set[str] = set()

        for query in queries[:15]:
            try:
                async for lead in self._search_authors(query, limiter, seen_urls):
                    yield lead
            except Exception as e:
                logger.warning(f"DBLP search failed for '{query}': {e}")

    async def _search_authors(
        self, query: str, limiter: RateLimiter, seen_urls: set[str]
    ) -> AsyncIterator[Lead]:
        """Search DBLP for authors matching the query."""
        params = {
            "q": query,
            "format": "json",
            "h": 50,  # max hits
            "c": 0,   # completions (0 = author search only)
        }

        try:
            data = await fetch_json(DBLP_API, params=params, rate_limiter=limiter)
        except Exception as e:
            logger.debug(f"DBLP author search request failed: {e}")
            return

        result = data.get("result", {})
        hits = result.get("hits", {})
        hit_list = hits.get("hit", [])

        if not hit_list:
            return

        for hit in hit_list:
            info = hit.get("info", {})
            if not info:
                continue

            try:
                lead = self._parse_author(info, seen_urls)
                if lead:
                    yield lead
            except Exception as e:
                logger.debug(f"Failed to parse DBLP author: {e}")

    def _parse_author(self, info: dict, seen_urls: set[str]) -> Lead | None:
        """Parse a single DBLP author record."""
        name = (info.get("author", "") or "").strip()
        if not name or len(name) < 2:
            return None

        author_url = (info.get("url", "") or "").strip()
        if author_url in seen_urls:
            return None
        if author_url:
            seen_urls.add(author_url)

        # Notes field may contain affiliation
        notes = info.get("notes", {}) or {}
        note_data = notes.get("note", {}) or {}

        affiliation = ""
        if isinstance(note_data, dict):
            note_text = note_data.get("text", "") or ""
            note_type = note_data.get("@type", "") or ""
            if note_type == "affiliation" or "affiliation" in note_type.lower():
                affiliation = note_text
            elif note_text:
                affiliation = note_text
        elif isinstance(note_data, list):
            # Multiple notes — look for affiliation type
            for note in note_data:
                if isinstance(note, dict):
                    note_type = note.get("@type", "") or ""
                    if "affiliation" in note_type.lower():
                        affiliation = note.get("text", "") or ""
                        break
            # Fallback: use first note text
            if not affiliation and note_data:
                first = note_data[0]
                if isinstance(first, dict):
                    affiliation = first.get("text", "") or ""

        # Aliases
        aliases_data = info.get("aliases", {}) or {}
        alias_list = aliases_data.get("alias", []) or []
        if isinstance(alias_list, str):
            alias_list = [alias_list]

        lead = Lead(
            full_name=name,
            company_name=affiliation,
            title="Researcher",
            industry="computer science",
            source_platforms=["dblp"],
            tags=["academic", "researcher", "computer-science"],
        )

        # Parse name parts
        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Profile link
        if author_url:
            lead.add_profile("dblp", author_url)

        # Signals
        if author_url:
            lead.signals["dblp_url"] = author_url

        if alias_list:
            lead.signals["aliases"] = "; ".join(str(a) for a in alias_list[:5])

        # Tags from affiliation
        if affiliation:
            aff_lower = affiliation.lower()
            if any(kw in aff_lower for kw in ["university", "college", "institute", "universit"]):
                lead.tags.append("university")
            if any(kw in aff_lower for kw in ["hospital", "medical", "clinic"]):
                lead.tags.append("medical")
            if any(kw in aff_lower for kw in [
                "google", "microsoft", "meta", "amazon", "apple",
                "ibm", "intel", "nvidia", "deepmind",
            ]):
                lead.tags.append("industry-research")

        lead.set_scraped_now()
        return lead
