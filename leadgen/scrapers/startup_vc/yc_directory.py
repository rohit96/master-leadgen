"""Y Combinator Company Directory scraper — browser-based.

Navigates ycombinator.com/companies with Playwright, supports filtering
by status (dead/inactive/active), extracts founder names, LinkedIn URLs,
batch info, and company metadata from the public directory.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator
from urllib.parse import quote_plus, urlencode

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.browser import get_page
from leadgen.net.captcha_detector import detect_captcha
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

YC_BASE = "https://www.ycombinator.com"
YC_COMPANIES = f"{YC_BASE}/companies"


class YCDirectoryScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "yc_directory"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.STARTUP_VC

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (8, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    # ------------------------------------------------------------------
    # Main entry
    # ------------------------------------------------------------------

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        # Only search by company names — keyword-only searches return noise
        # (e.g. "shutdown" returns Airbnb, DoorDash, Coinbase)
        queries = list(ctx.company_names)

        yielded = 0
        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break
            async for lead in self._search_directory(query, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    # ------------------------------------------------------------------
    # Directory search
    # ------------------------------------------------------------------

    async def _search_directory(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search the YC directory page for a query and scrape company cards."""
        search_url = f"{YC_COMPANIES}?q={quote_plus(query)}"

        # Allow overriding status filter (e.g. "Inactive" to find dead startups)
        status_filter = self.get_override(ctx, "status_filter", "")
        if status_filter:
            search_url += f"&status={quote_plus(status_filter)}"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=25000)
                await asyncio.sleep(3)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("YC directory CAPTCHA detected")
                    return

                # Scroll to load more companies (lazy-loaded list)
                for _ in range(3):
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    await asyncio.sleep(1.5)

                # Find company card links
                company_links = await page.query_selector_all(
                    'a[href*="/companies/"][class*="company"], '
                    'a[href*="/companies/"][class*="Company"], '
                    'a[href*="/companies/"][data-test*="company"]'
                )
                # Fallback: any link under /companies/<slug>
                if not company_links:
                    company_links = await page.query_selector_all(
                        'a[href^="/companies/"]'
                    )

                seen_slugs: set[str] = set()
                for link in company_links[:30]:
                    href = await link.get_attribute("href") or ""
                    match = re.search(r"/companies/([^/?#]+)", href)
                    if not match:
                        continue
                    slug = match.group(1)
                    if slug in seen_slugs or slug in ("", "top-companies"):
                        continue
                    seen_slugs.add(slug)

                    # Extract card-level info
                    card_text = await link.inner_text()
                    card_lines = [l.strip() for l in card_text.split("\n") if l.strip()]
                    company_name = card_lines[0] if card_lines else slug.replace("-", " ").title()
                    tagline = card_lines[1] if len(card_lines) > 1 else ""
                    batch_tag = ""
                    for line in card_lines:
                        if re.match(r"^[SWF]\d{2}$", line):
                            batch_tag = line

                    # Relevance check: only scrape companies that match a target
                    if not self._is_relevant_company(company_name, slug, ctx):
                        continue

                    # Visit the individual company page
                    async for lead in self._scrape_company_page(
                        slug, company_name, tagline, batch_tag, ctx
                    ):
                        yield lead

        except Exception as e:
            logger.warning(f"YC directory search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Individual company page
    # ------------------------------------------------------------------

    async def _scrape_company_page(
        self,
        slug: str,
        company_name: str,
        tagline: str,
        batch: str,
        ctx: SearchContext,
    ) -> AsyncIterator[Lead]:
        """Scrape a single YC company page for founders and metadata."""
        url = f"{YC_COMPANIES}/{slug}"
        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("YC company page CAPTCHA")
                    return

                # -- Company-level lead --
                company_lead = Lead(
                    full_name=company_name,
                    company_name=company_name,
                    bio=tagline,
                    lead_type=LeadType.COMPANY,
                    source_platforms=["yc_directory"],
                    tags=["yc-company"],
                )
                company_lead.add_profile("ycombinator", url)
                if batch:
                    company_lead.signals["yc_batch"] = batch
                    company_lead.tags.append(f"yc-{batch.lower()}")

                # Extract status from page text
                page_text = await page.inner_text("body")
                status_lower = ""
                for marker in ["Inactive", "Dead", "Acquired", "Active"]:
                    if marker in page_text:
                        status_lower = marker.lower()
                        company_lead.signals["company_status"] = status_lower
                        break
                if status_lower in ("inactive", "dead"):
                    company_lead.tags.append("dead-startup")
                elif status_lower == "acquired":
                    company_lead.tags.append("acquired")

                # Website link
                site_link = await page.query_selector('a[href*="http"][rel="noopener"]')
                if site_link:
                    site_url = await site_link.get_attribute("href") or ""
                    if site_url and "ycombinator" not in site_url:
                        company_lead.company_domain = self._extract_domain(site_url)
                        company_lead.add_profile("website", site_url)

                company_lead.set_scraped_now()
                yield company_lead

                # -- Founders --
                # YC pages typically show founders in a "Founders" or "Active Founders" section
                founder_sections = await page.query_selector_all(
                    '[class*="founder"], [class*="Founder"], '
                    'section:has(h2:text-matches("Founder", "i"))'
                )

                # Broader: look for person-card-like elements with LinkedIn links
                if not founder_sections:
                    founder_sections = await page.query_selector_all(
                        'div:has(a[href*="linkedin.com/in/"])'
                    )

                seen_names: set[str] = set()

                for section in founder_sections:
                    # Find name
                    name_el = await section.query_selector(
                        'h3, h4, [class*="name"], [class*="Name"], strong'
                    )
                    name = ""
                    if name_el:
                        name = (await name_el.inner_text()).strip()

                    # Find LinkedIn
                    li_el = await section.query_selector('a[href*="linkedin.com/in/"]')
                    li_url = ""
                    if li_el:
                        li_url = await li_el.get_attribute("href") or ""

                    # Find Twitter / X
                    tw_el = await section.query_selector(
                        'a[href*="twitter.com/"], a[href*="x.com/"]'
                    )
                    tw_url = ""
                    if tw_el:
                        tw_url = await tw_el.get_attribute("href") or ""

                    if not name:
                        # Try extracting from section text
                        section_text = await section.inner_text()
                        name_match = re.search(
                            r"([A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3})", section_text
                        )
                        if name_match:
                            name = name_match.group(1)

                    if not name or name in seen_names or len(name) < 3:
                        continue
                    seen_names.add(name)

                    lead = Lead(
                        full_name=name,
                        company_name=company_name,
                        title="Founder",
                        lead_type=LeadType.PERSON,
                        source_platforms=["yc_directory"],
                        tags=["founder", "yc-founder"],
                    )

                    parts = name.split(None, 1)
                    lead.first_name = parts[0] if parts else ""
                    lead.last_name = parts[1] if len(parts) > 1 else ""

                    if li_url:
                        lead.add_profile("linkedin", li_url)
                    if tw_url:
                        lead.add_profile("twitter", tw_url)
                    lead.add_profile("ycombinator", url)

                    if batch:
                        lead.signals["yc_batch"] = batch
                    if status_lower in ("inactive", "dead"):
                        lead.tags.append("dead-startup")
                        lead.signals["company_status"] = "shut_down"
                    elif status_lower == "acquired":
                        lead.tags.append("acquired")
                        lead.signals["company_status"] = "acquired"

                    if company_lead.company_domain:
                        lead.company_domain = company_lead.company_domain

                    lead.set_scraped_now()
                    yield lead

                # Fallback: regex extraction from page HTML
                if not seen_names:
                    async for lead in self._extract_founders_fallback(
                        html, company_name, batch, status_lower, url
                    ):
                        yield lead

        except Exception as e:
            logger.warning(f"YC company page scrape failed for {slug}: {e}")

    # ------------------------------------------------------------------
    # Fallback founder extraction
    # ------------------------------------------------------------------

    async def _extract_founders_fallback(
        self,
        html: str,
        company_name: str,
        batch: str,
        status: str,
        yc_url: str,
    ) -> AsyncIterator[Lead]:
        """Regex-based fallback to extract founder names and LinkedIn URLs."""
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "lxml")
        text = soup.get_text(" ", strip=True)

        # LinkedIn URLs
        li_pattern = re.compile(
            r"https?://(?:www\.)?linkedin\.com/in/([a-zA-Z0-9_-]+)"
        )
        for match in li_pattern.finditer(html):
            username = match.group(1)
            li_url = match.group(0)

            lead = Lead(
                company_name=company_name,
                title="Founder",
                source_platforms=["yc_directory"],
                tags=["founder", "yc-founder"],
            )
            lead.add_profile("linkedin", li_url, username)
            lead.add_profile("ycombinator", yc_url)

            if batch:
                lead.signals["yc_batch"] = batch
            if status in ("inactive", "dead"):
                lead.tags.append("dead-startup")
                lead.signals["company_status"] = "shut_down"

            lead.set_scraped_now()
            yield lead

        # "Founded by" patterns
        for pattern in [
            r"[Ff]ounded by ([A-Z][a-z]+ [A-Z][a-z]+(?:\s+and\s+[A-Z][a-z]+ [A-Z][a-z]+)*)",
            r"[Ff]ounder[s]?:?\s*([A-Z][a-z]+ [A-Z][a-z]+)",
        ]:
            for match in re.finditer(pattern, text):
                names = re.split(r"\s+and\s+|,\s*", match.group(1))
                for name in names:
                    name = name.strip()
                    if 2 <= len(name.split()) <= 4:
                        lead = Lead(
                            full_name=name,
                            company_name=company_name,
                            title="Founder",
                            source_platforms=["yc_directory"],
                            tags=["founder", "yc-founder"],
                        )
                        lead.add_profile("ycombinator", yc_url)
                        if batch:
                            lead.signals["yc_batch"] = batch
                        lead.set_scraped_now()
                        yield lead

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _is_relevant_company(company_name: str, slug: str, ctx: SearchContext) -> bool:
        """Check if a YC company matches one of our target companies."""
        cn_lower = company_name.lower().strip()
        slug_lower = slug.lower().replace("-", " ")
        for target in ctx.company_names:
            t_lower = target.lower().strip()
            # Exact or substring match on company name or slug
            if t_lower == cn_lower or t_lower == slug_lower:
                return True
            if t_lower in cn_lower or cn_lower in t_lower:
                return True
            if t_lower in slug_lower or slug_lower in t_lower:
                return True
        return False

    @staticmethod
    def _extract_domain(url: str) -> str:
        if not url:
            return ""
        url = url.lower().strip()
        for prefix in ["https://", "http://", "www."]:
            if url.startswith(prefix):
                url = url[len(prefix):]
        url = url.split("/")[0].split(":")[0]
        return url
