"""Semantic Scholar scraper — finds researchers via the Semantic Scholar API.

Uses the free Semantic Scholar Academic Graph API (api.semanticscholar.org)
to search for authors by name or topic and extract profile data including
name, affiliation, citation counts, h-index, and paper counts.

No API key required for basic access (100 requests/5 minutes).
"""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

S2_API = "https://api.semanticscholar.org/graph/v1"


class SemanticScholarScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "semantic_scholar"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.ACADEMIC

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (15, 60.0)  # Free tier: 100 req / 5 min

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        queries = list(ctx.keywords)
        for company in ctx.company_names:
            if company not in queries:
                queries.append(company)

        for query in queries[:15]:
            try:
                async for lead in self._search_authors(query, limiter):
                    yield lead
            except Exception as e:
                logger.warning(f"Semantic Scholar search failed for '{query}': {e}")

    async def _search_authors(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search for authors matching the query."""
        url = f"{S2_API}/author/search"
        params = {
            "query": query,
            "limit": 50,
            "fields": "name,affiliations,homepage,paperCount,citationCount,hIndex,externalIds",
        }

        try:
            data = await fetch_json(url, params=params, rate_limiter=limiter)
        except Exception as e:
            logger.debug(f"Semantic Scholar author search request failed: {e}")
            return

        results = data.get("data", [])
        if not results:
            return

        for author in results:
            try:
                lead = self._parse_author(author)
                if lead:
                    yield lead
            except Exception as e:
                logger.debug(f"Failed to parse Semantic Scholar author: {e}")

    def _parse_author(self, author: dict) -> Lead | None:
        """Parse a single author record from the API response."""
        author_id = author.get("authorId", "")
        name = (author.get("name", "") or "").strip()
        if not name:
            return None

        affiliations = author.get("affiliations", []) or []
        current_affiliation = affiliations[0] if affiliations else ""
        homepage = author.get("homepage", "") or ""
        paper_count = author.get("paperCount", 0) or 0
        citation_count = author.get("citationCount", 0) or 0
        h_index = author.get("hIndex", 0) or 0
        external_ids = author.get("externalIds", {}) or {}

        lead = Lead(
            full_name=name,
            company_name=current_affiliation,
            title="Researcher",
            source_platforms=["semantic_scholar"],
            tags=["academic", "researcher"],
        )

        # Parse name parts
        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Profile link
        if author_id:
            lead.add_profile(
                "semantic_scholar",
                f"https://www.semanticscholar.org/author/{author_id}",
                str(author_id),
            )

        # Homepage
        if homepage:
            lead.add_profile("website", homepage)
            if not lead.company_domain:
                lead.company_domain = homepage

        # External IDs (DBLP, ORCID, etc.)
        dblp_id = external_ids.get("DBLP", "")
        if dblp_id:
            lead.signals["dblp_id"] = dblp_id
            lead.add_profile("dblp", f"https://dblp.org/pid/{dblp_id}")

        orcid_id = external_ids.get("ORCID", "")
        if orcid_id:
            lead.signals["orcid_id"] = orcid_id
            lead.add_profile("orcid", f"https://orcid.org/{orcid_id}", orcid_id)

        # Signals
        lead.signals["s2_author_id"] = author_id
        lead.signals["paper_count"] = paper_count
        lead.signals["citation_count"] = citation_count
        lead.signals["h_index"] = h_index

        if affiliations:
            lead.signals["affiliations"] = "; ".join(affiliations[:5])

        # Tags based on metrics
        if h_index >= 50:
            lead.tags.append("highly-cited")
        elif h_index >= 20:
            lead.tags.append("well-cited")

        if paper_count >= 100:
            lead.tags.append("prolific-author")

        # Tags from affiliation keywords
        for aff in affiliations:
            aff_lower = aff.lower()
            if any(kw in aff_lower for kw in ["university", "college", "institute"]):
                if "university" not in lead.tags:
                    lead.tags.append("university")
            if any(kw in aff_lower for kw in ["hospital", "medical", "clinic"]):
                if "medical" not in lead.tags:
                    lead.tags.append("medical")
            if any(kw in aff_lower for kw in ["google", "microsoft", "meta", "amazon", "apple"]):
                if "industry-research" not in lead.tags:
                    lead.tags.append("industry-research")

        lead.set_scraped_now()
        return lead
