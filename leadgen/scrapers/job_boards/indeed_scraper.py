"""Indeed/job board signal scraper — detects companies that stopped hiring.

A company that used to post jobs but stopped = possible shutdown/wind-down signal.
Uses Google/Bing dorking to find cached Indeed/Glassdoor/Lever/Greenhouse pages.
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

BING_SEARCH_URL = "https://api.bing.microsoft.com/v7.0/search"
GOOGLE_CSE_URL = "https://www.googleapis.com/customsearch/v1"


class JobBoardSignalScraper(BaseScraper):
    """Finds people from job board listings (Indeed, Lever, Greenhouse, etc.)."""

    @property
    def name(self) -> str:
        return "job_board_signals"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.JOB_BOARD

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    def is_available(self) -> bool:
        has_google = bool(os.getenv("GOOGLE_API_KEY") and os.getenv("GOOGLE_CSE_ID"))
        has_bing = bool(os.getenv("BING_API_KEY"))
        return has_google or has_bing

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        has_google = bool(os.getenv("GOOGLE_API_KEY") and os.getenv("GOOGLE_CSE_ID"))

        for company in ctx.company_names[:15]:
            # Search for company's job-related pages
            job_sites = [
                "site:lever.co OR site:greenhouse.io OR site:boards.greenhouse.io",
                "site:indeed.com OR site:glassdoor.com",
            ]

            for site_filter in job_sites:
                query = f'{site_filter} "{company}"'
                if has_google:
                    async for lead in self._search_google(query, company, limiter):
                        yield lead
                else:
                    async for lead in self._search_bing(query, company, limiter):
                        yield lead

    async def _search_google(
        self, query: str, company: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        api_key = os.getenv("GOOGLE_API_KEY", "")
        cse_id = os.getenv("GOOGLE_CSE_ID", "")

        try:
            data = await fetch_json(
                GOOGLE_CSE_URL,
                params={
                    "key": api_key,
                    "cx": cse_id,
                    "q": query,
                    "num": 10,
                },
                rate_limiter=limiter,
            )
        except Exception as e:
            logger.debug(f"Job board Google search failed: {e}")
            return

        for item in data.get("items", []):
            lead = self._parse_job_result(item, company)
            if lead:
                yield lead

    async def _search_bing(
        self, query: str, company: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        api_key = os.getenv("BING_API_KEY", "")

        try:
            data = await fetch_json(
                BING_SEARCH_URL,
                params={"q": query, "count": 10},
                headers={"Ocp-Apim-Subscription-Key": api_key},
                rate_limiter=limiter,
            )
        except Exception as e:
            logger.debug(f"Job board Bing search failed: {e}")
            return

        for page in data.get("webPages", {}).get("value", []):
            lead = self._parse_job_result(
                {
                    "title": page.get("name", ""),
                    "link": page.get("url", ""),
                    "snippet": page.get("snippet", ""),
                },
                company,
            )
            if lead:
                yield lead

    def _parse_job_result(self, item: dict, company: str) -> Lead | None:
        title = item.get("title", "")
        link = item.get("link", "") or item.get("url", "")
        snippet = item.get("snippet", "")

        if not title:
            return None

        lead = Lead(
            company_name=company,
            bio=f"{title}. {snippet}"[:500],
            source_platforms=["job_board_signals"],
        )
        lead.signals["source_url"] = link

        # Detect which job board
        if "lever.co" in link:
            lead.signals["job_board"] = "lever"
            # Lever URLs: jobs.lever.co/company-name
            match = re.search(r"jobs\.lever\.co/([^/]+)", link)
            if match:
                lead.signals["lever_slug"] = match.group(1)
        elif "greenhouse.io" in link:
            lead.signals["job_board"] = "greenhouse"
        elif "indeed.com" in link:
            lead.signals["job_board"] = "indeed"
        elif "glassdoor.com" in link:
            lead.signals["job_board"] = "glassdoor"
            # Glassdoor sometimes has reviews mentioning founders
            combined = (title + " " + snippet).lower()
            if "reviews" in combined:
                lead.signals["has_glassdoor_reviews"] = True

        # Extract hiring manager / team lead names from job posts
        combined = (title + " " + snippet)
        name_patterns = [
            r"[Rr]eport(?:s|ing)\s+to\s+([A-Z][a-z]+\s+[A-Z][a-z]+)",
            r"[Hh]iring\s+[Mm]anager:\s*([A-Z][a-z]+\s+[A-Z][a-z]+)",
            r"[Cc]ontact:\s*([A-Z][a-z]+\s+[A-Z][a-z]+)",
        ]
        for pattern in name_patterns:
            match = re.search(pattern, combined)
            if match:
                name = match.group(1)
                if 2 <= len(name.split()) <= 4:
                    lead.full_name = name
                    parts = name.split(None, 1)
                    lead.first_name = parts[0]
                    lead.last_name = parts[1] if len(parts) > 1 else ""
                    break

        # Extract job titles from posting — signals what the company does
        job_roles = re.findall(
            r"(Senior|Lead|Staff|Principal|Head of|VP|Director of)\s+\w+(?:\s+\w+)?",
            title,
        )
        if job_roles:
            lead.signals["hiring_roles"] = job_roles[:5]

        # Check for "no longer accepting" signals
        if any(kw in snippet.lower() for kw in ["no longer accepting", "position filled", "closed"]):
            lead.signals["job_status"] = "closed"

        lead.tags.append("job-signal")
        return lead
