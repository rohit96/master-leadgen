"""OnlineJobs.ph scraper — finds Filipino virtual assistants and professionals.

Scrapes candidate profiles from onlinejobs.ph skill search pages.
Supports pagination to collect large result sets.
Uses HTTP strategy (no API key needed, public search pages).
"""
from __future__ import annotations

import logging
import re
from typing import AsyncIterator
from urllib.parse import urljoin

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_text
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

BASE_URL = "https://www.onlinejobs.ph"


class OnlineJobsPHScraper(BaseScraper):
    """Scrapes Filipino professional profiles from onlinejobs.ph."""

    @property
    def name(self) -> str:
        return "onlinejobs_ph"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.JOB_BOARD

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.HTTP

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (10, 60.0)  # 10 requests per minute — respectful

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        max_pages = self.get_override(ctx, "max_pages", 10)
        results_per_page = 30

        for keyword in ctx.keywords[:5]:
            for page_num in range(max_pages):
                offset = page_num * results_per_page
                url = f"{BASE_URL}/employers/skillsearch/{keyword}/{offset}"

                try:
                    html = await fetch_text(url, rate_limiter=limiter)
                except Exception as e:
                    logger.debug(f"OnlineJobs.ph page {page_num} failed: {e}")
                    break

                if not html:
                    break

                leads_found = 0
                async for lead in self._parse_page(html, keyword):
                    leads_found += 1
                    yield lead

                if leads_found < results_per_page:
                    break  # No more pages

    async def _parse_page(self, html: str, keyword: str) -> AsyncIterator[Lead]:
        """Parse candidate cards from the search results page."""
        # Extract candidate blocks — each profile card
        # Pattern: /jobseekers/info/NNNNNN
        profile_pattern = re.compile(
            r'/jobseekers/info/(\d+)', re.IGNORECASE
        )
        # Name pattern from profile links
        name_pattern = re.compile(
            r'<a[^>]*href="[^"]*jobseekers/info/\d+"[^>]*>\s*([^<]+?)\s*</a>',
            re.IGNORECASE,
        )
        # Rate pattern: $X.XX/hr or $X,XXX/mo
        rate_pattern = re.compile(
            r'\$(\d+(?:\.\d+)?)/(?:hr|hour)',
            re.IGNORECASE,
        )
        monthly_pattern = re.compile(
            r'\$(\d+(?:,\d{3})*(?:\.\d+)?)/(?:mo|month)',
            re.IGNORECASE,
        )

        # Split by profile IDs for rough card boundaries
        profile_ids = profile_pattern.findall(html)
        seen_ids = set()

        for profile_id in profile_ids:
            if profile_id in seen_ids:
                continue
            seen_ids.add(profile_id)

            profile_url = f"{BASE_URL}/jobseekers/info/{profile_id}"

            # Try to extract surrounding context
            idx = html.find(f"/jobseekers/info/{profile_id}")
            if idx == -1:
                continue

            # Grab a chunk around this profile reference
            start = max(0, idx - 500)
            end = min(len(html), idx + 2000)
            chunk = html[start:end]

            # Extract name
            name_match = re.search(
                rf'<a[^>]*href="[^"]*jobseekers/info/{profile_id}"[^>]*>\s*([^<]+?)\s*</a>',
                chunk, re.IGNORECASE,
            )
            full_name = name_match.group(1).strip() if name_match else ""

            # Extract headline/title
            title = ""
            title_patterns = [
                rf'jobseekers/info/{profile_id}[^>]*>.*?</a>\s*<[^>]*>\s*([^<]+)',
                r'class="[^"]*headline[^"]*"[^>]*>\s*([^<]+)',
                r'class="[^"]*title[^"]*"[^>]*>\s*([^<]+)',
            ]
            for tp in title_patterns:
                tm = re.search(tp, chunk, re.IGNORECASE | re.DOTALL)
                if tm:
                    title = tm.group(1).strip()
                    if len(title) > 10:
                        break

            # Extract rate
            hourly_rate = 0.0
            monthly_salary = 0.0
            rate_match = rate_pattern.search(chunk)
            if rate_match:
                hourly_rate = float(rate_match.group(1))
            monthly_match = monthly_pattern.search(chunk)
            if monthly_match:
                monthly_salary = float(monthly_match.group(1).replace(",", ""))

            lead = Lead(
                full_name=full_name,
                title=title,
                country="Philippines",
                source_platforms=["onlinejobs_ph"],
                tags=["freelancer", keyword.lower()],
            )

            if full_name:
                parts = full_name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

            lead.add_profile("onlinejobs_ph", profile_url, username=profile_id)

            if hourly_rate:
                lead.signals["hourly_rate_usd"] = hourly_rate
            if monthly_salary:
                lead.signals["monthly_salary_usd"] = monthly_salary

            lead.signals["platform_profile_id"] = profile_id
            lead.set_scraped_now()

            yield lead
