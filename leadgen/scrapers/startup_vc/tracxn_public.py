"""Tracxn public company profile scraper.

Uses Playwright to browse Tracxn's publicly accessible company pages.
Extracts founder names, LinkedIn URLs, funding data, company status,
and technology sector information.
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

TRACXN_BASE = "https://tracxn.com"


class TracxnPublicScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "tracxn_public"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.STARTUP_VC

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Tracxn has bot detection; stay conservative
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
        """Try direct company URL, then fall back to search and Google dork."""
        # Strategy 1: Direct company page (Tracxn uses slug URLs)
        slug = query.lower().replace(" ", "-")
        slug = re.sub(r"[^a-z0-9-]", "", slug)
        direct_url = f"{TRACXN_BASE}/d/companies/{slug}"

        found_results = False
        async for lead in self._scrape_company_page(direct_url, query, ctx):
            yield lead
            found_results = True

        if found_results:
            return

        # Strategy 2: Tracxn search
        search_url = f"{TRACXN_BASE}/search?q={quote_plus(query)}"
        async for lead in self._scrape_search_results(search_url, query, ctx):
            yield lead
            found_results = True

        if found_results:
            return

        # Strategy 3: Google dork
        async for lead in self._google_dork_tracxn(query, ctx):
            yield lead

    # ------------------------------------------------------------------
    # Company page scraper
    # ------------------------------------------------------------------

    async def _scrape_company_page(
        self, url: str, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Scrape a Tracxn company page for founders and metadata."""
        try:
            async with get_page() as page:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                if not resp or resp.status >= 400:
                    return

                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("Tracxn CAPTCHA detected")
                    return

                title_text = await page.title()
                if "not found" in title_text.lower() or "404" in title_text:
                    return

                # Company name from heading
                h1 = await page.query_selector("h1")
                company_name = ""
                if h1:
                    company_name = (await h1.inner_text()).strip()
                if not company_name:
                    company_name = query

                page_text = await page.inner_text("body")

                # -- Company-level lead --
                company_lead = Lead(
                    full_name=company_name,
                    company_name=company_name,
                    lead_type=LeadType.COMPANY,
                    source_platforms=["tracxn"],
                    tags=["startup"],
                )
                company_lead.add_profile("tracxn", url)

                # Description / tagline
                desc_el = await page.query_selector(
                    '[class*="description"], [class*="tagline"], '
                    '[class*="summary"], [class*="about"] p'
                )
                if desc_el:
                    company_lead.bio = (await desc_el.inner_text()).strip()[:500]

                # Funding
                funding_match = re.search(
                    r"(?:Total Funding|Raised)\s*[:\s]*\$?([\d,.]+\s*[MBK]?)",
                    page_text, re.IGNORECASE,
                )
                if funding_match:
                    company_lead.signals["funding_raised"] = funding_match.group(1).strip()

                # Last round
                round_match = re.search(
                    r"(Series [A-Z]|Seed|Pre-Seed|Angel|Bridge|IPO)",
                    page_text, re.IGNORECASE,
                )
                if round_match:
                    company_lead.signals["last_round"] = round_match.group(1)

                # Status
                status = ""
                for marker in ["Dead", "Closed", "Shut Down", "Acquired",
                               "Inactive", "Active", "Operating"]:
                    if marker.lower() in page_text.lower():
                        status = marker.lower()
                        company_lead.signals["company_status"] = status
                        break
                if status in ("dead", "closed", "shut down", "inactive"):
                    company_lead.tags.append("dead-startup")
                elif status == "acquired":
                    company_lead.tags.append("acquired")

                # Website
                site_el = await page.query_selector(
                    'a[href*="http"]:not([href*="tracxn"]):not([href*="google"])'
                    ':not([href*="linkedin"]):not([href*="twitter"])'
                )
                if site_el:
                    site_url = await site_el.get_attribute("href") or ""
                    if site_url and len(site_url) < 200 and "tracxn" not in site_url:
                        company_lead.company_domain = self._extract_domain(site_url)
                        company_lead.add_profile("website", site_url)

                # Location
                loc_el = await page.query_selector(
                    '[class*="location"], [class*="hq"], [class*="address"]'
                )
                if loc_el:
                    company_lead.location = (await loc_el.inner_text()).strip()[:100]

                # Industry / sector
                sector_el = await page.query_selector(
                    '[class*="sector"], [class*="industry"], [class*="vertical"], '
                    '[class*="category"]'
                )
                if sector_el:
                    company_lead.industry = (await sector_el.inner_text()).strip()[:100]

                company_lead.set_scraped_now()
                yield company_lead

                # -- Founders and team --
                # Look for founder/team sections
                team_sections = await page.query_selector_all(
                    "[class*='founder'], [class*='team'], [class*='people'], "
                    "[class*='executive'], [class*='leadership'], "
                    "[class*='management']"
                )

                seen_names: set[str] = set()
                for section in team_sections[:20]:
                    async for lead in self._extract_person_from_section(
                        section, company_name, company_lead.company_domain,
                        url, status, seen_names, ctx
                    ):
                        yield lead

                # Fallback: person cards or list items within the page
                if not seen_names:
                    person_links = await page.query_selector_all(
                        'a[href*="/person/"], a[href*="/people/"], '
                        'a[href*="linkedin.com/in/"]'
                    )
                    for link in person_links[:15]:
                        try:
                            href = await link.get_attribute("href") or ""
                            link_text = (await link.inner_text()).strip()

                            if "linkedin.com/in/" in href:
                                lead = Lead(
                                    company_name=company_name,
                                    company_domain=company_lead.company_domain,
                                    source_platforms=["tracxn"],
                                    tags=["team-member"],
                                )
                                li_match = re.search(
                                    r"linkedin\.com/in/([a-zA-Z0-9_-]+)", href
                                )
                                lead.add_profile(
                                    "linkedin", href,
                                    li_match.group(1) if li_match else ""
                                )
                                if link_text and len(link_text.split()) <= 5:
                                    lead.full_name = link_text
                                lead.set_scraped_now()
                                yield lead
                            elif "/person/" in href or "/people/" in href:
                                name = link_text
                                if name and name not in seen_names and len(name.split()) <= 5:
                                    seen_names.add(name)
                                    lead = Lead(
                                        full_name=name,
                                        company_name=company_name,
                                        company_domain=company_lead.company_domain,
                                        source_platforms=["tracxn"],
                                        tags=["team-member"],
                                    )
                                    parts = name.split(None, 1)
                                    lead.first_name = parts[0] if parts else ""
                                    lead.last_name = parts[1] if len(parts) > 1 else ""
                                    full_url = (
                                        f"{TRACXN_BASE}{href}"
                                        if href.startswith("/")
                                        else href
                                    )
                                    lead.add_profile("tracxn", full_url)
                                    lead.set_scraped_now()
                                    yield lead
                        except Exception:
                            continue

        except Exception as e:
            logger.warning(f"Tracxn company page failed for {url}: {e}")

    # ------------------------------------------------------------------
    # Extract person from section element
    # ------------------------------------------------------------------

    async def _extract_person_from_section(
        self,
        section,
        company_name: str,
        company_domain: str,
        tracxn_url: str,
        company_status: str,
        seen_names: set[str],
        ctx: SearchContext,
    ) -> AsyncIterator[Lead]:
        """Extract a person from a founder/team section element."""
        try:
            text = (await section.inner_text()).strip()
            lines = [l.strip() for l in text.split("\n") if l.strip()]
            if not lines:
                return

            name = lines[0][:50]
            if name in seen_names or len(name) < 3:
                return
            words = name.split()
            if len(words) < 2 or len(words) > 5:
                return
            seen_names.add(name)

            title = lines[1] if len(lines) > 1 else ""

            lead = Lead(
                full_name=name,
                title=title[:100],
                company_name=company_name,
                company_domain=company_domain,
                source_platforms=["tracxn"],
                tags=[],
            )

            parts = name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

            # Role tags
            title_lower = (title or "").lower()
            for role in ["founder", "co-founder", "ceo", "cto", "coo", "cfo",
                         "board", "advisor", "investor", "partner"]:
                if role in title_lower:
                    lead.tags.append(role)
            if not lead.tags:
                lead.tags.append("team-member")

            # Company status signal
            if company_status in ("dead", "closed", "shut down", "inactive"):
                lead.tags.append("dead-startup")
                lead.signals["company_status"] = "shut_down"

            # LinkedIn
            li_el = await section.query_selector("a[href*='linkedin.com/in/']")
            if li_el:
                li_url = await li_el.get_attribute("href") or ""
                if li_url:
                    lead.add_profile("linkedin", li_url)

            # Twitter
            tw_el = await section.query_selector("a[href*='twitter.com/'], a[href*='x.com/']")
            if tw_el:
                tw_url = await tw_el.get_attribute("href") or ""
                if tw_url:
                    lead.add_profile("twitter", tw_url)

            lead.add_profile("tracxn", tracxn_url)
            lead.set_scraped_now()
            yield lead

        except Exception:
            pass

    # ------------------------------------------------------------------
    # Search results page
    # ------------------------------------------------------------------

    async def _scrape_search_results(
        self, url: str, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Scrape Tracxn search results page for company links."""
        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    return

                company_links = await page.query_selector_all(
                    'a[href*="/d/companies/"]'
                )

                seen_slugs: set[str] = set()
                for link in company_links[:5]:
                    href = await link.get_attribute("href") or ""
                    slug_match = re.search(r"/d/companies/([^/?#]+)", href)
                    if not slug_match:
                        continue
                    slug = slug_match.group(1)
                    if slug in seen_slugs:
                        continue
                    seen_slugs.add(slug)

                    company_url = f"{TRACXN_BASE}/d/companies/{slug}"
                    async for lead in self._scrape_company_page(company_url, query, ctx):
                        yield lead

        except Exception as e:
            logger.debug(f"Tracxn search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Google dorking
    # ------------------------------------------------------------------

    async def _google_dork_tracxn(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Use Google to find Tracxn company pages."""
        dork = f'site:tracxn.com/d/companies "{query}"'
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
                    if "tracxn.com/d/companies/" not in href:
                        continue

                    # Extract Tracxn URL from Google redirect
                    tracxn_match = re.search(
                        r"(https?://(?:www\.)?tracxn\.com/d/companies/[^&\s\"']+)",
                        href,
                    )
                    if tracxn_match:
                        async for lead in self._scrape_company_page(
                            tracxn_match.group(1), query, ctx
                        ):
                            yield lead
                        break

        except Exception as e:
            logger.debug(f"Google dork for Tracxn failed: {e}")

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
