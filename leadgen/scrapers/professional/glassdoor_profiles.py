"""Glassdoor company profile scraper — leadership team extraction.

Uses Playwright to browse Glassdoor's public company overview pages.
Extracts CEO names, leadership team members, company size, ratings,
and related metadata.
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

GD_BASE = "https://www.glassdoor.com"


class GlassdoorProfilesScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "glassdoor_profiles"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.PROFESSIONAL

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Glassdoor is aggressive with bot detection
        return (3, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    # ------------------------------------------------------------------
    # Main entry
    # ------------------------------------------------------------------

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = list(ctx.company_names[:15])
        for kw in ctx.keywords[:5]:
            if kw not in queries:
                queries.append(kw)

        yielded = 0
        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break
            async for lead in self._search_and_scrape(query, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    # ------------------------------------------------------------------
    # Search and scrape
    # ------------------------------------------------------------------

    async def _search_and_scrape(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search Glassdoor for a company and scrape its overview page."""
        # Strategy 1: Glassdoor search
        search_url = (
            f"{GD_BASE}/Search/results.htm"
            f"?keyword={quote_plus(query)}&typeFacet=company"
        )

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(3)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("Glassdoor CAPTCHA detected")
                    # Fallback to Google dorking
                    async for lead in self._google_dork_glassdoor(query, ctx):
                        yield lead
                    return

                # Find company profile links
                company_links = await page.query_selector_all(
                    'a[href*="/Overview/"], a[href*="/Reviews/"], '
                    'a[href*="/Working-at-"]'
                )

                seen_urls: set[str] = set()
                for link in company_links[:5]:
                    href = await link.get_attribute("href") or ""
                    if not href or href in seen_urls:
                        continue
                    seen_urls.add(href)

                    # Normalize to full URL
                    full_url = href if href.startswith("http") else f"{GD_BASE}{href}"

                    # Convert Reviews URL to Overview URL
                    if "/Reviews/" in full_url:
                        full_url = full_url.replace("/Reviews/", "/Overview/").replace(
                            "-Reviews-", "-Overview-"
                        )

                    async for lead in self._scrape_company_overview(
                        full_url, query, ctx
                    ):
                        yield lead
                    break  # Just scrape the first matching company

        except Exception as e:
            logger.warning(f"Glassdoor search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Company overview page
    # ------------------------------------------------------------------

    async def _scrape_company_overview(
        self, url: str, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Scrape a Glassdoor company overview page for leadership data."""
        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(3)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("Glassdoor overview page CAPTCHA")
                    return

                title_text = await page.title()
                if "not found" in title_text.lower():
                    return

                page_text = await page.inner_text("body")

                # Extract company name
                h1 = await page.query_selector("h1, [data-test='employer-name']")
                company_name = ""
                if h1:
                    company_name = (await h1.inner_text()).strip()
                    # Clean up: "Company Name Reviews" -> "Company Name"
                    company_name = re.sub(
                        r"\s*(Reviews|Overview|Salaries|Jobs).*$", "", company_name
                    ).strip()
                if not company_name:
                    company_name = query

                # -- Company-level lead --
                company_lead = Lead(
                    full_name=company_name,
                    company_name=company_name,
                    lead_type=LeadType.COMPANY,
                    source_platforms=["glassdoor"],
                    tags=["company"],
                )
                company_lead.add_profile("glassdoor", url)

                # Rating
                rating_el = await page.query_selector(
                    "[data-test='rating'], [class*='rating'], "
                    "[class*='ratingNum'], [class*='overall-rating']"
                )
                if rating_el:
                    rating_text = (await rating_el.inner_text()).strip()
                    rating_match = re.match(r"(\d\.?\d?)", rating_text)
                    if rating_match:
                        company_lead.signals["glassdoor_rating"] = rating_match.group(1)

                # Company size
                size_match = re.search(
                    r"(?:Size|Employees)\s*[:\s]*([\d,]+\s*(?:to|-)?\s*[\d,]*\s*(?:employees|Employees)?)",
                    page_text, re.IGNORECASE,
                )
                if size_match:
                    company_lead.signals["company_size"] = size_match.group(1).strip()

                # Industry
                industry_match = re.search(
                    r"(?:Industry|Sector)\s*[:\s]*([^\n]+)",
                    page_text, re.IGNORECASE,
                )
                if industry_match:
                    company_lead.industry = industry_match.group(1).strip()[:100]

                # Headquarters
                hq_match = re.search(
                    r"(?:Headquarters|HQ|Location)\s*[:\s]*([^\n]+)",
                    page_text, re.IGNORECASE,
                )
                if hq_match:
                    company_lead.location = hq_match.group(1).strip()[:100]

                # Founded year
                founded_match = re.search(
                    r"(?:Founded)\s*[:\s]*(\d{4})", page_text, re.IGNORECASE
                )
                if founded_match:
                    company_lead.signals["founded_year"] = founded_match.group(1)

                # Website
                site_el = await page.query_selector(
                    'a[data-test="employer-website"], '
                    'a[href*="http"]:not([href*="glassdoor"]):not([href*="google"])'
                )
                if site_el:
                    site_url = await site_el.get_attribute("href") or ""
                    if site_url and "glassdoor" not in site_url and len(site_url) < 200:
                        company_lead.company_domain = self._extract_domain(site_url)
                        company_lead.add_profile("website", site_url)

                company_lead.set_scraped_now()
                yield company_lead

                # -- CEO extraction --
                seen_names: set[str] = set()

                ceo_el = await page.query_selector(
                    "[data-test='ceo-name'], [class*='ceo'], [class*='CEO'], "
                    "[class*='chief-executive']"
                )
                if ceo_el:
                    ceo_name = (await ceo_el.inner_text()).strip()
                    ceo_name = re.sub(r"^(CEO|Chief Executive Officer)\s*[:\s]*", "", ceo_name).strip()
                    if ceo_name and len(ceo_name) < 50 and len(ceo_name.split()) <= 5:
                        seen_names.add(ceo_name)
                        lead = Lead(
                            full_name=ceo_name,
                            title="CEO",
                            company_name=company_name,
                            company_domain=company_lead.company_domain,
                            source_platforms=["glassdoor"],
                            tags=["ceo"],
                        )
                        parts = ceo_name.split(None, 1)
                        lead.first_name = parts[0] if parts else ""
                        lead.last_name = parts[1] if len(parts) > 1 else ""

                        # CEO approval rating
                        approval_el = await page.query_selector(
                            "[data-test='ceo-approval'], [class*='ceoApproval'], "
                            "[class*='approve']"
                        )
                        if approval_el:
                            approval_text = (await approval_el.inner_text()).strip()
                            approval_match = re.search(r"(\d+)%", approval_text)
                            if approval_match:
                                lead.signals["ceo_approval_pct"] = approval_match.group(1)

                        lead.signals["glassdoor_url"] = url
                        lead.set_scraped_now()
                        yield lead

                # -- Leadership team extraction from page text --
                leader_patterns = [
                    r"(?:CEO|Chief Executive Officer)[:\s]+([A-Z][a-z]+ [A-Z][a-z]+(?:\s[A-Z][a-z]+)?)",
                    r"(?:CTO|Chief Technology Officer)[:\s]+([A-Z][a-z]+ [A-Z][a-z]+(?:\s[A-Z][a-z]+)?)",
                    r"(?:CFO|Chief Financial Officer)[:\s]+([A-Z][a-z]+ [A-Z][a-z]+(?:\s[A-Z][a-z]+)?)",
                    r"(?:COO|Chief Operating Officer)[:\s]+([A-Z][a-z]+ [A-Z][a-z]+(?:\s[A-Z][a-z]+)?)",
                    r"(?:President)[:\s]+([A-Z][a-z]+ [A-Z][a-z]+(?:\s[A-Z][a-z]+)?)",
                    r"(?:Founder|Co-Founder)[:\s]+([A-Z][a-z]+ [A-Z][a-z]+(?:\s[A-Z][a-z]+)?)",
                    r"([A-Z][a-z]+ [A-Z][a-z]+)\s*[\-\u2013,]\s*(CEO|CTO|CFO|COO|Founder|Co-Founder|President)",
                ]

                for pattern in leader_patterns:
                    for match in re.finditer(pattern, page_text):
                        groups = match.groups()
                        if len(groups) == 1:
                            name = groups[0].strip()
                            # Determine role from the pattern
                            role = ""
                            for r in ["CEO", "CTO", "CFO", "COO", "President", "Founder"]:
                                if r.lower() in pattern.lower():
                                    role = r
                                    break
                        else:
                            # Name-Role pattern
                            name = groups[0].strip()
                            role = groups[1].strip()

                        if name in seen_names or len(name) > 50 or len(name.split()) > 5:
                            continue
                        seen_names.add(name)

                        lead = Lead(
                            full_name=name,
                            title=role,
                            company_name=company_name,
                            company_domain=company_lead.company_domain,
                            source_platforms=["glassdoor"],
                            tags=[role.lower().replace("-", "").replace(" ", "-")] if role else ["executive"],
                        )
                        parts = name.split(None, 1)
                        lead.first_name = parts[0] if parts else ""
                        lead.last_name = parts[1] if len(parts) > 1 else ""
                        lead.signals["glassdoor_url"] = url
                        lead.set_scraped_now()
                        yield lead

        except Exception as e:
            logger.warning(f"Glassdoor overview scrape failed for {url}: {e}")

    # ------------------------------------------------------------------
    # Google dorking fallback
    # ------------------------------------------------------------------

    async def _google_dork_glassdoor(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Use Google to find Glassdoor company pages when direct search fails."""
        dork = f'site:glassdoor.com/Overview "{query}"'
        search_url = f"https://www.google.com/search?q={quote_plus(dork)}&num=5"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    return

                results = await page.query_selector_all("div.g a")
                for result in results[:5]:
                    href = await result.get_attribute("href") or ""
                    gd_match = re.search(
                        r"(https?://(?:www\.)?glassdoor\.com/Overview/[^&\s\"']+)",
                        href,
                    )
                    if gd_match:
                        async for lead in self._scrape_company_overview(
                            gd_match.group(1), query, ctx
                        ):
                            yield lead
                        break

        except Exception as e:
            logger.debug(f"Google dork for Glassdoor failed: {e}")

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_domain(url: str) -> str:
        if not url:
            return ""
        url = url.lower().strip()
        for prefix in ["https://", "http://", "www."]:
            if url.startswith(prefix):
                url = url[len(prefix):]
        return url.split("/")[0].split(":")[0]
