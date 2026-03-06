"""Y Combinator Jobs scraper — YC company hiring board.

Uses Playwright to scrape workatastartup.com, Y Combinator's official
job board for YC-backed companies. Extracts company info, job listings,
and team details.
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

YC_JOBS_BASE = "https://www.workatastartup.com"


class YcJobsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "yc_jobs"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.JOB_BOARD

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Be respectful to YC's servers
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names or ctx.target_roles)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        # Build search queries
        queries: list[str] = []
        if ctx.keywords:
            queries.extend(ctx.keywords[:10])
        if ctx.target_roles:
            queries.extend(ctx.target_roles[:5])
        if ctx.company_names:
            queries.extend(ctx.company_names[:10])
        if not queries:
            queries = ["software engineer"]

        yielded = 0
        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break
            async for lead in self._search_yc_jobs(query, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    async def _search_yc_jobs(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search YC job board for companies and positions."""
        search_url = (
            f"{YC_JOBS_BASE}/companies"
            f"?q={quote_plus(query)}"
            f"&demographic=any&industry=any&hasJobs=true"
        )

        try:
            async with get_page() as page:
                await page.goto(
                    search_url,
                    wait_until="domcontentloaded",
                    timeout=20000,
                )
                await asyncio.sleep(3)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("YC Jobs CAPTCHA detected")
                    return

                # Scroll to load more results
                for _ in range(3):
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    await asyncio.sleep(1.5)

                # Find company cards
                company_cards = await page.query_selector_all(
                    "[class*='company-card'], [class*='CompanyCard'], "
                    "[class*='company-row'], [data-testid*='company'], "
                    ".company-list > div, [class*='startup-card']"
                )

                if not company_cards:
                    # Try broader selector
                    company_cards = await page.query_selector_all(
                        "a[href*='/companies/']"
                    )

                seen_companies: set[str] = set()

                for card in company_cards:
                    try:
                        lead = await self._parse_company_card(card, ctx)
                        if lead:
                            company_key = lead.company_name.lower()
                            if company_key not in seen_companies:
                                seen_companies.add(company_key)
                                yield lead

                                # Try to scrape company detail page for founders
                                company_url = lead.get_profile_url("yc_jobs")
                                if company_url:
                                    async for founder in self._scrape_company_detail(
                                        company_url, lead.company_name
                                    ):
                                        yield founder

                    except Exception as e:
                        logger.debug(f"YC Jobs card parse error: {e}")
                        continue

        except Exception as e:
            logger.warning(f"YC Jobs scrape failed for '{query}': {e}")

    async def _parse_company_card(
        self, card, ctx: SearchContext
    ) -> Lead | None:
        """Parse a single company card from the search results."""
        # Company name
        name_el = await card.query_selector(
            "h2, h3, h4, [class*='company-name'], [class*='name']"
        )
        company_name = ""
        if name_el:
            company_name = (await name_el.inner_text()).strip()

        if not company_name:
            # Try from link text
            link = await card.query_selector("a")
            if link:
                company_name = (await link.inner_text()).strip()

        if not company_name or len(company_name) < 2:
            return None

        # One-liner / tagline
        tagline_el = await card.query_selector(
            "[class*='tagline'], [class*='description'], [class*='oneliner'], p"
        )
        tagline = ""
        if tagline_el:
            tagline = (await tagline_el.inner_text()).strip()

        # Batch / year
        batch_el = await card.query_selector(
            "[class*='batch'], [class*='yc-batch'], [class*='year']"
        )
        batch = ""
        if batch_el:
            batch = (await batch_el.inner_text()).strip()

        # Team size
        size_el = await card.query_selector(
            "[class*='team-size'], [class*='size'], [class*='employees']"
        )
        team_size = ""
        if size_el:
            team_size = (await size_el.inner_text()).strip()

        # Industry / vertical
        industry_el = await card.query_selector(
            "[class*='industry'], [class*='vertical'], [class*='sector']"
        )
        industry = ""
        if industry_el:
            industry = (await industry_el.inner_text()).strip()

        # Location
        location_el = await card.query_selector(
            "[class*='location'], [class*='city']"
        )
        location = ""
        if location_el:
            location = (await location_el.inner_text()).strip()

        # Company detail page link
        company_link = await card.query_selector("a[href*='/companies/']")
        company_url = ""
        if company_link:
            href = await company_link.get_attribute("href") or ""
            if href:
                company_url = (
                    f"{YC_JOBS_BASE}{href}"
                    if href.startswith("/")
                    else href
                )

        # Job count
        jobs_el = await card.query_selector(
            "[class*='job-count'], [class*='jobs'], [class*='openings']"
        )
        job_count = ""
        if jobs_el:
            job_count = (await jobs_el.inner_text()).strip()

        lead = Lead(
            full_name=company_name,
            company_name=company_name,
            location=location,
            industry=industry,
            lead_type=LeadType.COMPANY,
            source_platforms=["yc_jobs"],
            tags=["yc-company", "hiring"],
        )

        if tagline:
            lead.bio = tagline[:500]

        if company_url:
            lead.add_profile("yc_jobs", company_url)

        # Signals
        if batch:
            lead.signals["yc_batch"] = batch
            # Extract year from batch (e.g., "W24", "S23")
            batch_match = re.search(r"[WS](\d{2})", batch)
            if batch_match:
                year = int(batch_match.group(1))
                full_year = 2000 + year if year < 50 else 1900 + year
                lead.signals["yc_year"] = full_year

        if team_size:
            lead.signals["team_size"] = team_size
            # Tag by team size
            size_match = re.search(r"(\d+)", team_size)
            if size_match:
                size = int(size_match.group(1))
                if size <= 10:
                    lead.tags.append("early-stage")
                elif size <= 50:
                    lead.tags.append("growth-stage")
                else:
                    lead.tags.append("scale-stage")

        if job_count:
            lead.signals["open_positions"] = job_count

        if industry:
            lead.signals["industry"] = industry
            industry_lower = industry.lower()
            for tag_kw in ["fintech", "healthtech", "edtech", "ai", "saas",
                           "marketplace", "devtools", "biotech", "climate"]:
                if tag_kw in industry_lower:
                    lead.tags.append(tag_kw)

        # Add context-based tags
        for target_industry in ctx.target_industries:
            if target_industry.lower() in (tagline + industry + company_name).lower():
                lead.tags.append(target_industry.lower())

        lead.set_scraped_now()
        return lead

    async def _scrape_company_detail(
        self, company_url: str, company_name: str
    ) -> AsyncIterator[Lead]:
        """Scrape a YC company detail page for founder and team info."""
        try:
            async with get_page() as page:
                await page.goto(
                    company_url,
                    wait_until="domcontentloaded",
                    timeout=15000,
                )
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    return

                # Find founder/team section
                founder_cards = await page.query_selector_all(
                    "[class*='founder'], [class*='team-member'], "
                    "[class*='Founder'], [class*='people'] > div"
                )

                for card in founder_cards:
                    try:
                        name_el = await card.query_selector(
                            "h3, h4, [class*='name'], strong"
                        )
                        name = ""
                        if name_el:
                            name = (await name_el.inner_text()).strip()

                        role_el = await card.query_selector(
                            "[class*='title'], [class*='role'], p, span"
                        )
                        role = ""
                        if role_el:
                            role = (await role_el.inner_text()).strip()

                        # LinkedIn link
                        linkedin_el = await card.query_selector(
                            "a[href*='linkedin.com']"
                        )
                        linkedin_url = ""
                        if linkedin_el:
                            linkedin_url = await linkedin_el.get_attribute("href") or ""

                        # Twitter link
                        twitter_el = await card.query_selector(
                            "a[href*='twitter.com'], a[href*='x.com']"
                        )
                        twitter_url = ""
                        if twitter_el:
                            twitter_url = await twitter_el.get_attribute("href") or ""

                        if not name or len(name) < 2:
                            continue

                        lead = Lead(
                            full_name=name,
                            title=role[:100] if role else "Founder",
                            company_name=company_name,
                            lead_type=LeadType.PERSON,
                            source_platforms=["yc_jobs"],
                            tags=["yc-founder"],
                        )

                        parts = name.split(None, 1)
                        lead.first_name = parts[0] if parts else ""
                        lead.last_name = parts[1] if len(parts) > 1 else ""

                        if linkedin_url:
                            lead.add_profile("linkedin", linkedin_url)
                        if twitter_url:
                            lead.add_profile("twitter", twitter_url)

                        # Tag based on role
                        role_lower = (role or "").lower()
                        for tag in ["founder", "co-founder", "ceo", "cto",
                                    "coo", "cfo", "vp"]:
                            if tag in role_lower:
                                lead.tags.append(tag)

                        lead.add_profile("yc_jobs", company_url)
                        lead.set_scraped_now()
                        yield lead

                    except Exception:
                        continue

                # Also extract company website from the detail page
                website_el = await page.query_selector(
                    "a[href]:not([href*='workatastartup'])"
                    ":not([href*='ycombinator'])"
                    ":not([href*='linkedin'])"
                    ":not([href*='twitter'])"
                    ":not([href*='github'])"
                )
                if website_el:
                    website = await website_el.get_attribute("href") or ""
                    if website and website.startswith("http"):
                        logger.debug(
                            f"YC company {company_name} website: {website}"
                        )

        except Exception as e:
            logger.debug(
                f"YC Jobs detail scrape failed for {company_name}: {e}"
            )
