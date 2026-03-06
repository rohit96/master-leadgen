"""USPTO PatentsView scraper — finds inventors and patent assignees.

Uses the PatentsView API (free, no key required) to search patents
and extract inventor names, assignee organizations, and patent details.
"""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

PATENTSVIEW_API = "https://api.patentsview.org/patents/query"


class UsptoPatentsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "uspto_patents"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.GOVERNMENT

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (30, 60.0)  # PatentsView is fairly generous

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        # Search by keywords
        for kw in ctx.keywords[:10]:
            async for lead in self._search_patents(kw, limiter):
                yield lead

        # Search by company/assignee names
        for company in ctx.company_names[:10]:
            async for lead in self._search_by_assignee(company, limiter):
                yield lead

    async def _search_patents(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search patents by title keyword."""
        payload = {
            "q": {"_text_any": {"patent_title": query}},
            "f": [
                "patent_number",
                "patent_title",
                "patent_date",
                "patent_abstract",
                "patent_num_cited_by_us_patents",
                "inventor_first_name",
                "inventor_last_name",
                "inventor_city",
                "inventor_state",
                "inventor_country",
                "inventor_id",
                "assignee_organization",
                "assignee_first_name",
                "assignee_last_name",
                "assignee_type",
            ],
            "o": {
                "per_page": 50,
                "page": 1,
            },
            "s": [{"patent_date": "desc"}],
        }

        try:
            resp = await fetch(
                PATENTSVIEW_API,
                method="POST",
                json_body=payload,
                headers={"Content-Type": "application/json"},
                rate_limiter=limiter,
            )
            data = resp.json()
        except Exception as e:
            logger.warning(f"PatentsView search failed for '{query}': {e}")
            return

        patents = data.get("patents", [])
        if not patents:
            return

        seen_inventors: set[str] = set()

        for patent in patents:
            patent_number = patent.get("patent_number", "")
            patent_title = patent.get("patent_title", "") or ""
            patent_date = patent.get("patent_date", "") or ""
            patent_abstract = patent.get("patent_abstract", "") or ""
            cited_by = patent.get("patent_num_cited_by_us_patents", 0) or 0

            # Extract assignee info
            assignees = patent.get("assignees", []) or []
            assignee_org = ""
            for assignee in assignees:
                if isinstance(assignee, dict):
                    org = assignee.get("assignee_organization", "")
                    if org:
                        assignee_org = org
                        break

            # Extract inventors
            inventors = patent.get("inventors", []) or []
            for inventor in inventors:
                if not isinstance(inventor, dict):
                    continue

                first_name = (inventor.get("inventor_first_name", "") or "").strip()
                last_name = (inventor.get("inventor_last_name", "") or "").strip()

                if not first_name and not last_name:
                    continue

                full_name = f"{first_name} {last_name}".strip()

                # Dedup key: name + assignee
                dedup_key = f"{full_name.lower()}|{assignee_org.lower()}"
                if dedup_key in seen_inventors:
                    continue
                seen_inventors.add(dedup_key)

                city = (inventor.get("inventor_city", "") or "").strip()
                state = (inventor.get("inventor_state", "") or "").strip()
                country = (inventor.get("inventor_country", "") or "").strip()

                location_parts = [p for p in [city, state, country] if p]
                location = ", ".join(location_parts)

                inventor_id = inventor.get("inventor_id", "") or ""

                lead = Lead(
                    full_name=full_name,
                    first_name=first_name,
                    last_name=last_name,
                    company_name=assignee_org,
                    location=location,
                    city=city,
                    state=state,
                    country=country,
                    title="Patent Inventor",
                    bio=f"Inventor on patent: {patent_title}"[:500],
                    source_platforms=["uspto_patents"],
                    tags=["inventor", "patent-holder"],
                )

                # Patent URL
                patent_url = (
                    f"https://patents.google.com/patent/US{patent_number}"
                    if patent_number
                    else ""
                )
                if patent_url:
                    lead.add_profile("google_patents", patent_url)

                # PatentsView inventor page
                if inventor_id:
                    lead.add_profile(
                        "patentsview",
                        f"https://patentsview.org/inventor/{inventor_id}",
                        inventor_id,
                    )

                # Signals
                lead.signals["patent_number"] = patent_number
                lead.signals["patent_title"] = patent_title
                lead.signals["patent_date"] = patent_date
                lead.signals["cited_by_count"] = cited_by

                if patent_abstract:
                    lead.signals["patent_abstract"] = patent_abstract[:300]

                if assignee_org:
                    lead.signals["assignee"] = assignee_org

                # Tag based on citation count
                try:
                    if int(cited_by) >= 50:
                        lead.tags.append("highly-cited")
                    elif int(cited_by) >= 10:
                        lead.tags.append("cited")
                except (ValueError, TypeError):
                    pass

                lead.set_scraped_now()
                yield lead

    async def _search_by_assignee(
        self, company: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search patents by assignee organization name."""
        payload = {
            "q": {"_text_any": {"assignee_organization": company}},
            "f": [
                "patent_number",
                "patent_title",
                "patent_date",
                "patent_num_cited_by_us_patents",
                "inventor_first_name",
                "inventor_last_name",
                "inventor_city",
                "inventor_state",
                "inventor_country",
                "inventor_id",
                "assignee_organization",
            ],
            "o": {
                "per_page": 25,
                "page": 1,
            },
            "s": [{"patent_date": "desc"}],
        }

        try:
            resp = await fetch(
                PATENTSVIEW_API,
                method="POST",
                json_body=payload,
                headers={"Content-Type": "application/json"},
                rate_limiter=limiter,
            )
            data = resp.json()
        except Exception as e:
            logger.warning(f"PatentsView assignee search failed for '{company}': {e}")
            return

        patents = data.get("patents", [])
        if not patents:
            return

        seen_inventors: set[str] = set()

        for patent in patents:
            patent_number = patent.get("patent_number", "")
            patent_title = patent.get("patent_title", "") or ""
            patent_date = patent.get("patent_date", "") or ""
            cited_by = patent.get("patent_num_cited_by_us_patents", 0) or 0

            inventors = patent.get("inventors", []) or []
            for inventor in inventors:
                if not isinstance(inventor, dict):
                    continue

                first_name = (inventor.get("inventor_first_name", "") or "").strip()
                last_name = (inventor.get("inventor_last_name", "") or "").strip()

                if not first_name and not last_name:
                    continue

                full_name = f"{first_name} {last_name}".strip()
                dedup_key = full_name.lower()
                if dedup_key in seen_inventors:
                    continue
                seen_inventors.add(dedup_key)

                city = (inventor.get("inventor_city", "") or "").strip()
                state = (inventor.get("inventor_state", "") or "").strip()
                country = (inventor.get("inventor_country", "") or "").strip()

                location_parts = [p for p in [city, state, country] if p]
                location = ", ".join(location_parts)

                inventor_id = inventor.get("inventor_id", "") or ""

                lead = Lead(
                    full_name=full_name,
                    first_name=first_name,
                    last_name=last_name,
                    company_name=company,
                    location=location,
                    city=city,
                    state=state,
                    country=country,
                    title="Patent Inventor",
                    bio=f"Inventor at {company}, patent: {patent_title}"[:500],
                    source_platforms=["uspto_patents"],
                    tags=["inventor", "patent-holder"],
                )

                patent_url = (
                    f"https://patents.google.com/patent/US{patent_number}"
                    if patent_number
                    else ""
                )
                if patent_url:
                    lead.add_profile("google_patents", patent_url)

                if inventor_id:
                    lead.add_profile(
                        "patentsview",
                        f"https://patentsview.org/inventor/{inventor_id}",
                        inventor_id,
                    )

                lead.signals["patent_number"] = patent_number
                lead.signals["patent_title"] = patent_title
                lead.signals["patent_date"] = patent_date
                lead.signals["cited_by_count"] = cited_by
                lead.signals["assignee"] = company

                lead.set_scraped_now()
                yield lead
