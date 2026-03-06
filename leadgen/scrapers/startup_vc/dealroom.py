"""Dealroom.co scraper — public startup and people profiles.

Uses Playwright to browse Dealroom's public company pages, extracting
founder/team data, funding information, and company status.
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

DEALROOM_BASE = "https://dealroom.co"


class DealroomScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "dealroom"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.STARTUP_VC

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    # ------------------------------------------------------------------
    # Main entry
    # ------------------------------------------------------------------

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = list(ctx.company_names)
        for kw in ctx.keywords:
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
    # Search
    # ------------------------------------------------------------------

    async def _search_and_scrape(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search Dealroom for companies and scrape their profiles."""
        search_url = f"{DEALROOM_BASE}/companies?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=25000)
                await asyncio.sleep(3)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("Dealroom CAPTCHA detected")
                    return

                # Find company links in search results
                company_links = await page.query_selector_all(
                    'a[href*="/companies/"]'
                )

                seen_slugs: set[str] = set()
                for link in company_links[:15]:
                    href = await link.get_attribute("href") or ""
                    match = re.search(r"/companies/([^/?#]+)", href)
                    if not match:
                        continue
                    slug = match.group(1)
                    if slug in seen_slugs or slug in ("", "filter", "search"):
                        continue
                    seen_slugs.add(slug)

                    async for lead in self._scrape_company_page(slug, query, ctx):
                        yield lead

                # Also try direct slug navigation if no results
                if not seen_slugs:
                    slug = query.lower().replace(" ", "-")
                    slug = re.sub(r"[^a-z0-9-]", "", slug)
                    async for lead in self._scrape_company_page(slug, query, ctx):
                        yield lead

        except Exception as e:
            logger.warning(f"Dealroom search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Company page
    # ------------------------------------------------------------------

    async def _scrape_company_page(
        self, slug: str, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Scrape a single Dealroom company page."""
        url = f"{DEALROOM_BASE}/companies/{slug}"
        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("Dealroom company page CAPTCHA")
                    return

                # Check for 404
                title = await page.title()
                if "not found" in title.lower() or "404" in title:
                    return

                page_text = await page.inner_text("body")

                # Extract company name from page heading
                name_el = await page.query_selector("h1")
                company_name = ""
                if name_el:
                    company_name = (await name_el.inner_text()).strip()
                if not company_name:
                    company_name = query

                # Company-level lead
                company_lead = Lead(
                    full_name=company_name,
                    company_name=company_name,
                    lead_type=LeadType.COMPANY,
                    source_platforms=["dealroom"],
                    tags=["startup"],
                )
                company_lead.add_profile("dealroom", url)

                # Extract tagline/description
                desc_el = await page.query_selector(
                    '[class*="tagline"], [class*="description"], [class*="summary"], '
                    'meta[name="description"]'
                )
                if desc_el:
                    tag_name = await desc_el.evaluate("el => el.tagName")
                    if tag_name.lower() == "meta":
                        company_lead.bio = await desc_el.get_attribute("content") or ""
                    else:
                        company_lead.bio = (await desc_el.inner_text()).strip()

                # Extract funding info from page text
                funding_match = re.search(
                    r"(?:Total funding|Raised)\s*[:\s]*[\$€£]?([\d,.]+[MBK]?)",
                    page_text, re.IGNORECASE,
                )
                if funding_match:
                    company_lead.signals["funding_raised"] = funding_match.group(1)

                # Extract status
                for marker in ["Dead", "Closed", "Acquired", "Inactive", "Active"]:
                    if marker.lower() in page_text.lower():
                        company_lead.signals["company_status"] = marker.lower()
                        if marker.lower() in ("dead", "closed", "inactive"):
                            company_lead.tags.append("dead-startup")
                        elif marker.lower() == "acquired":
                            company_lead.tags.append("acquired")
                        break

                # Website
                site_el = await page.query_selector(
                    'a[href*="http"][rel*="noopener"]:not([href*="dealroom"])'
                )
                if site_el:
                    site_url = await site_el.get_attribute("href") or ""
                    if site_url and "dealroom" not in site_url:
                        company_lead.company_domain = self._extract_domain(site_url)
                        company_lead.add_profile("website", site_url)

                # Industry
                industry_el = await page.query_selector(
                    '[class*="industry"], [class*="tag"], [class*="sector"]'
                )
                if industry_el:
                    company_lead.industry = (await industry_el.inner_text()).strip()[:100]

                # Location
                loc_el = await page.query_selector(
                    '[class*="location"], [class*="hq"], [class*="address"]'
                )
                if loc_el:
                    company_lead.location = (await loc_el.inner_text()).strip()[:100]

                company_lead.set_scraped_now()
                yield company_lead

                # -- People / Founders --
                # Navigate to team tab if available
                team_link = await page.query_selector(
                    'a[href*="/team"], a[href*="#team"], '
                    '[data-tab="team"], [role="tab"]:has-text("Team")'
                )
                if team_link:
                    try:
                        await team_link.click()
                        await asyncio.sleep(2)
                    except Exception:
                        pass

                html = await page.content()
                async for lead in self._extract_people(
                    page, html, company_name, company_lead.company_domain, url, ctx
                ):
                    yield lead

        except Exception as e:
            logger.warning(f"Dealroom company page failed for {slug}: {e}")

    # ------------------------------------------------------------------
    # People extraction
    # ------------------------------------------------------------------

    async def _extract_people(
        self,
        page,
        html: str,
        company_name: str,
        company_domain: str,
        dealroom_url: str,
        ctx: SearchContext,
    ) -> AsyncIterator[Lead]:
        """Extract founders and team members from the company page."""
        # Try structured person elements
        person_cards = await page.query_selector_all(
            '[class*="person"], [class*="team-member"], [class*="founder"], '
            '[class*="People"] li, [class*="people"] li'
        )

        seen_names: set[str] = set()

        for card in person_cards:
            try:
                name_el = await card.query_selector(
                    'h3, h4, h5, [class*="name"], [class*="Name"], strong, b'
                )
                name = ""
                if name_el:
                    name = (await name_el.inner_text()).strip()

                role_el = await card.query_selector(
                    '[class*="role"], [class*="title"], [class*="position"], small, span'
                )
                role = ""
                if role_el:
                    role = (await role_el.inner_text()).strip()

                # LinkedIn
                li_el = await card.query_selector('a[href*="linkedin.com/in/"]')
                li_url = ""
                if li_el:
                    li_url = await li_el.get_attribute("href") or ""

                # Profile link on Dealroom
                profile_el = await card.query_selector('a[href*="/person/"]')
                profile_url = ""
                if profile_el:
                    profile_url = await profile_el.get_attribute("href") or ""

                if not name or name in seen_names or len(name) < 2:
                    continue
                seen_names.add(name)

                lead = Lead(
                    full_name=name,
                    title=role[:100] if role else "",
                    company_name=company_name,
                    company_domain=company_domain,
                    source_platforms=["dealroom"],
                )

                parts = name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                if li_url:
                    lead.add_profile("linkedin", li_url)
                if profile_url:
                    full_profile = (
                        f"{DEALROOM_BASE}{profile_url}"
                        if profile_url.startswith("/")
                        else profile_url
                    )
                    lead.add_profile("dealroom", full_profile)

                # Tag by role
                role_lower = (role or "").lower()
                for tag in ["founder", "co-founder", "ceo", "cto", "coo", "cfo",
                            "board member", "advisor", "investor"]:
                    if tag in role_lower:
                        lead.tags.append(tag)
                if not lead.tags:
                    lead.tags.append("team-member")

                lead.set_scraped_now()
                yield lead

            except Exception:
                continue

        # Fallback: LinkedIn URLs in HTML
        if not seen_names:
            li_pattern = re.compile(
                r"https?://(?:www\.)?linkedin\.com/in/([a-zA-Z0-9_-]+)"
            )
            for match in li_pattern.finditer(html):
                li_url = match.group(0)
                username = match.group(1)

                lead = Lead(
                    company_name=company_name,
                    company_domain=company_domain,
                    source_platforms=["dealroom"],
                    tags=["team-member"],
                )
                lead.add_profile("linkedin", li_url, username)
                lead.add_profile("dealroom", dealroom_url)
                lead.set_scraped_now()
                yield lead

        # Fallback: name-title regex patterns in page text
        if not seen_names:
            from bs4 import BeautifulSoup
            soup = BeautifulSoup(html, "lxml")
            text = soup.get_text(" ", strip=True)

            for pattern in [
                r"([A-Z][a-z]+ [A-Z][a-z]+)\s*[\-–,]\s*((?:Co-?)?Founder|CEO|CTO|COO|Board)",
                r"((?:Co-?)?Founder|CEO|CTO|COO)\s*[\-–,:]\s*([A-Z][a-z]+ [A-Z][a-z]+)",
            ]:
                for m in re.finditer(pattern, text):
                    groups = m.groups()
                    if groups[0][0].isupper() and "Founder" not in groups[0] and "CEO" not in groups[0]:
                        pname, ptitle = groups[0], groups[1]
                    else:
                        ptitle, pname = groups[0], groups[1]

                    lead = Lead(
                        full_name=pname,
                        title=ptitle,
                        company_name=company_name,
                        company_domain=company_domain,
                        source_platforms=["dealroom"],
                        tags=["founder"],
                    )
                    lead.add_profile("dealroom", dealroom_url)
                    lead.set_scraped_now()
                    yield lead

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
