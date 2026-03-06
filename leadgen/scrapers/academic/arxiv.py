"""arXiv scraper — finds researchers via the arXiv API.

Uses the free arXiv API (export.arxiv.org) to search for papers and extract
author information including name, affiliation, and publication details.

No API key required. Rate limit: 1 request per 3 seconds recommended.
"""
from __future__ import annotations

import logging
import re
import xml.etree.ElementTree as ET
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

ARXIV_API = "https://export.arxiv.org/api/query"

# Atom namespace used in arXiv API responses
ATOM_NS = "http://www.w3.org/2005/Atom"
ARXIV_NS = "http://arxiv.org/schemas/atom"


class ArxivScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "arxiv"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.ACADEMIC

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (20, 60.0)  # ~1 req per 3 sec recommended

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        queries = list(ctx.keywords)
        for company in ctx.company_names:
            if company not in queries:
                queries.append(company)

        seen_names: set[str] = set()

        for query in queries[:10]:
            try:
                async for lead in self._search_papers(query, limiter, seen_names):
                    yield lead
            except Exception as e:
                logger.warning(f"arXiv search failed for '{query}': {e}")

    async def _search_papers(
        self, query: str, limiter: RateLimiter, seen_names: set[str]
    ) -> AsyncIterator[Lead]:
        """Search arXiv for papers and extract author information."""
        # arXiv API uses Atom XML format
        params = {
            "search_query": f"all:{query}",
            "start": 0,
            "max_results": 50,
            "sortBy": "relevance",
            "sortOrder": "descending",
        }

        try:
            resp = await fetch(ARXIV_API, params=params, rate_limiter=limiter)
            xml_text = resp.text
        except Exception as e:
            logger.debug(f"arXiv API request failed: {e}")
            return

        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError as e:
            logger.debug(f"arXiv XML parse error: {e}")
            return

        entries = root.findall(f"{{{ATOM_NS}}}entry")
        if not entries:
            return

        for entry in entries:
            try:
                async for lead in self._parse_entry(entry, seen_names):
                    yield lead
            except Exception as e:
                logger.debug(f"Failed to parse arXiv entry: {e}")

    async def _parse_entry(
        self, entry: ET.Element, seen_names: set[str]
    ) -> AsyncIterator[Lead]:
        """Parse a single arXiv entry and yield leads for each author."""
        # Paper title
        title_el = entry.find(f"{{{ATOM_NS}}}title")
        paper_title = ""
        if title_el is not None and title_el.text:
            paper_title = re.sub(r"\s+", " ", title_el.text).strip()

        # Paper abstract
        summary_el = entry.find(f"{{{ATOM_NS}}}summary")
        abstract = ""
        if summary_el is not None and summary_el.text:
            abstract = re.sub(r"\s+", " ", summary_el.text).strip()

        # Paper ID / link
        paper_id = ""
        paper_url = ""
        id_el = entry.find(f"{{{ATOM_NS}}}id")
        if id_el is not None and id_el.text:
            paper_url = id_el.text.strip()
            # Extract arXiv ID: http://arxiv.org/abs/2301.12345v1 -> 2301.12345
            id_match = re.search(r"abs/(.+?)(?:v\d+)?$", paper_url)
            if id_match:
                paper_id = id_match.group(1)

        # Published date
        published_el = entry.find(f"{{{ATOM_NS}}}published")
        published = ""
        if published_el is not None and published_el.text:
            published = published_el.text.strip()[:10]  # YYYY-MM-DD

        # Categories
        categories = []
        for cat_el in entry.findall(f"{{{ATOM_NS}}}category"):
            term = cat_el.get("term", "")
            if term:
                categories.append(term)

        primary_category_el = entry.find(f"{{{ARXIV_NS}}}primary_category")
        primary_category = ""
        if primary_category_el is not None:
            primary_category = primary_category_el.get("term", "")

        # Authors
        authors = entry.findall(f"{{{ATOM_NS}}}author")
        for author_el in authors[:5]:  # Limit to first 5 authors per paper
            name_el = author_el.find(f"{{{ATOM_NS}}}name")
            if name_el is None or not name_el.text:
                continue

            author_name = name_el.text.strip()
            if not author_name or len(author_name) < 2:
                continue

            # Deduplicate across queries
            name_key = author_name.lower()
            if name_key in seen_names:
                continue
            seen_names.add(name_key)

            # Author affiliation
            affiliation_el = author_el.find(f"{{{ARXIV_NS}}}affiliation")
            affiliation = ""
            if affiliation_el is not None and affiliation_el.text:
                affiliation = affiliation_el.text.strip()

            lead = Lead(
                full_name=author_name,
                company_name=affiliation,
                title="Researcher",
                source_platforms=["arxiv"],
                tags=["academic", "researcher"],
            )

            # Parse name parts
            parts = author_name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

            # Signals
            if paper_title:
                lead.signals["recent_paper"] = paper_title
            if paper_id:
                lead.signals["arxiv_paper_id"] = paper_id
            if published:
                lead.signals["paper_published_date"] = published
            if abstract:
                lead.bio = abstract[:500]

            # Categories as tags
            if primary_category:
                lead.signals["primary_category"] = primary_category
                lead.tags.append(f"field:{primary_category}")

            for cat in categories[:5]:
                cat_lower = cat.lower()
                if "cs." in cat_lower:
                    if "computer-science" not in lead.tags:
                        lead.tags.append("computer-science")
                if "stat." in cat_lower or "math." in cat_lower:
                    if "quantitative" not in lead.tags:
                        lead.tags.append("quantitative")
                if "physics" in cat_lower or "astro" in cat_lower:
                    if "physics" not in lead.tags:
                        lead.tags.append("physics")
                if "bio" in cat_lower or "q-bio" in cat_lower:
                    if "biology" not in lead.tags:
                        lead.tags.append("biology")

            # Paper link
            if paper_url:
                lead.add_profile("arxiv", paper_url)

            lead.set_scraped_now()
            yield lead
