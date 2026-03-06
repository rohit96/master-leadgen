"""WeWorkRemotely scraper — remote job listings with company data.

Scrapes weworkremotely.com job listings via Playwright to extract
company names, job titles, and hiring manager information.
Uses browser rendering for reliable page access and JS-rendered content.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.browser import get_page
from leadgen.net.captcha_detector import detect_captcha
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

WWR_BASE = "https://weworkremotely.com"


class WeWorkRemotelyScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "weworkremotely"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.JOB_BOARD

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names or ctx.target_roles)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        # Build search queries from context
        queries: list[str] = []
        if ctx.keywords:
            queries.extend(ctx.keywords[:10])
        if ctx.target_roles:
            queries.extend(ctx.target_roles[:5])
        if ctx.company_names:
            queries.extend(ctx.company_names[:10])
        if not queries:
            queries = ["engineering", "developer"]

        yielded = 0
        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break
            async for lead in self._search_jobs(query, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    async def _search_jobs(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search WeWorkRemotely for job listings."""
        search_url = f"{WWR_BASE}/remote-jobs/search?term={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(
                    search_url,
                    wait_until="domcontentloaded",
                    timeout=15000,
                )
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("WWR CAPTCHA detected")
                    return

                # Extract job listings
                job_items = await page.query_selector_all(
                    "li.feature, li.new, section.jobs article li, "
                    "[class*='job-listing'], .jobs-container li"
                )

                if not job_items:
                    # Try broader selectors
                    job_items = await page.query_selector_all(
                        "article li a, .content li"
                    )

                seen_companies: set[str] = set()

                for item in job_items:
                    try:
                        # Extract company name
                        company_el = await item.query_selector(
                            ".company, [class*='company'], span.company"
                        )
                        company_name = ""
                        if company_el:
                            company_name = (await company_el.inner_text()).strip()

                        # Extract job title
                        title_el = await item.query_selector(
                            ".title, [class*='title'], h3, h4"
                        )
                        job_title = ""
                        if title_el:
                            job_title = (await title_el.inner_text()).strip()

                        # Extract region/location
                        region_el = await item.query_selector(
                            ".region, [class*='region'], [class*='location']"
                        )
                        region = ""
                        if region_el:
                            region = (await region_el.inner_text()).strip()

                        # Extract link to job detail
                        link_el = await item.query_selector("a[href]")
                        job_url = ""
                        if link_el:
                            href = await link_el.get_attribute("href") or ""
                            if href:
                                job_url = (
                                    f"{WWR_BASE}{href}"
                                    if href.startswith("/")
                                    else href
                                )

                        # Fallback: extract from inner text
                        if not company_name and not job_title:
                            full_text = (await item.inner_text()).strip()
                            parts = full_text.split("\n")
                            if len(parts) >= 2:
                                company_name = parts[0].strip()
                                job_title = parts[1].strip()

                        if not company_name:
                            continue

                        # Yield company lead (deduped)
                        company_key = company_name.lower()
                        if company_key not in seen_companies:
                            seen_companies.add(company_key)

                            company_lead = Lead(
                                full_name=company_name,
                                company_name=company_name,
                                location=region if region else "Remote",
                                lead_type=LeadType.COMPANY,
                                source_platforms=["weworkremotely"],
                                tags=["hiring", "remote-company"],
                            )

                            if job_url:
                                company_lead.add_profile("weworkremotely", job_url)

                            company_lead.signals["job_title_posted"] = job_title
                            company_lead.signals["search_query"] = query

                            if region:
                                company_lead.signals["region"] = region

                            # Add industry tags from context
                            for industry in ctx.target_industries:
                                if industry.lower() in (job_title + company_name).lower():
                                    company_lead.tags.append(industry.lower())

                            # Tag based on job title keywords
                            title_lower = job_title.lower()
                            if any(kw in title_lower for kw in [
                                "senior", "lead", "staff", "principal",
                            ]):
                                company_lead.tags.append("hiring-senior")
                            if any(kw in title_lower for kw in [
                                "engineer", "developer", "dev",
                            ]):
                                company_lead.tags.append("hiring-engineering")
                            if any(kw in title_lower for kw in [
                                "designer", "ux", "ui",
                            ]):
                                company_lead.tags.append("hiring-design")
                            if any(kw in title_lower for kw in [
                                "manager", "director", "vp", "head of",
                            ]):
                                company_lead.tags.append("hiring-leadership")

                            company_lead.set_scraped_now()
                            yield company_lead

                        # Try to scrape the job detail page for hiring manager info
                        if job_url:
                            async for detail_lead in self._scrape_job_detail(
                                job_url, company_name
                            ):
                                yield detail_lead

                    except Exception as e:
                        logger.debug(f"WWR job parse error: {e}")
                        continue

        except Exception as e:
            logger.warning(f"WWR scrape failed for '{query}': {e}")

    async def _scrape_job_detail(
        self, job_url: str, company_name: str
    ) -> AsyncIterator[Lead]:
        """Scrape a job detail page for hiring manager and company info."""
        try:
            async with get_page() as page:
                await page.goto(
                    job_url,
                    wait_until="domcontentloaded",
                    timeout=12000,
                )
                await asyncio.sleep(1.5)

                html = await page.content()

                # Look for company website
                company_url_el = await page.query_selector(
                    "a[href*='apply'], a[class*='company-url'], "
                    "[class*='company'] a[href]"
                )
                company_website = ""
                if company_url_el:
                    company_website = await company_url_el.get_attribute("href") or ""

                # Look for hiring manager / contact info in the listing body
                content_el = await page.query_selector(
                    ".listing-container, .job-listing-show, article, .content"
                )
                if not content_el:
                    return

                content_text = await content_el.inner_text()

                # Try to find "Contact:" or "Apply to:" patterns
                contact_patterns = [
                    r"(?:contact|apply to|reach out to|email)\s*:?\s*([A-Z][a-z]+\s+[A-Z][a-z]+)",
                    r"(?:hiring manager|recruiter)\s*:?\s*([A-Z][a-z]+\s+[A-Z][a-z]+)",
                ]

                for pattern in contact_patterns:
                    match = re.search(pattern, content_text, re.IGNORECASE)
                    if match:
                        person_name = match.group(1).strip()
                        if len(person_name) > 3:
                            lead = Lead(
                                full_name=person_name,
                                company_name=company_name,
                                title="Hiring Manager",
                                lead_type=LeadType.PERSON,
                                source_platforms=["weworkremotely"],
                                tags=["hiring-manager", "recruiter"],
                            )

                            parts = person_name.split(None, 1)
                            lead.first_name = parts[0] if parts else ""
                            lead.last_name = parts[1] if len(parts) > 1 else ""

                            if company_website:
                                lead.company_domain = self._extract_domain(
                                    company_website
                                )

                            lead.add_profile("weworkremotely", job_url)
                            lead.set_scraped_now()
                            yield lead
                            return  # Only yield one contact per listing

        except Exception as e:
            logger.debug(f"WWR detail scrape failed: {e}")

    @staticmethod
    def _extract_domain(url: str) -> str:
        """Extract domain from a URL."""
        match = re.search(r"(?:https?://)?(?:www\.)?([^/]+)", url)
        return match.group(1) if match else ""
