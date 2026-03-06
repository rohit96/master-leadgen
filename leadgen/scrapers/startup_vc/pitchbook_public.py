"""PitchBook public profile scraper — company and people data.

Uses Playwright to scrape publicly accessible PitchBook company and
people profile pages. Extracts founder names, LinkedIn URLs, funding
data, and company metadata from the public-facing site.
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

PB_BASE = "https://pitchbook.com"


class PitchBookPublicScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "pitchbook_public"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.STARTUP_VC

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        # PitchBook is aggressive with bot detection — go slow
        return (3, 60.0)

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
    # Search via Google dorking (PitchBook's own search requires login)
    # ------------------------------------------------------------------

    async def _search_and_scrape(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Use Google to find PitchBook public profiles, then scrape them."""
        google_query = f'site:pitchbook.com/profiles "{query}" company'
        search_url = f"https://www.google.com/search?q={quote_plus(google_query)}&num=10"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("Google CAPTCHA when searching PitchBook profiles")
                    return

                # Extract PitchBook profile URLs from Google results
                result_links = await page.query_selector_all('a[href*="pitchbook.com/profiles/"]')
                seen_slugs: set[str] = set()

                for link in result_links[:10]:
                    href = await link.get_attribute("href") or ""
                    # Google wraps URLs — extract actual URL
                    pb_match = re.search(
                        r"(https?://(?:www\.)?pitchbook\.com/profiles/[^&\s\"']+)", href
                    )
                    if not pb_match:
                        continue

                    profile_url = pb_match.group(1)
                    slug_match = re.search(r"/profiles/([^/?#]+)", profile_url)
                    if not slug_match:
                        continue

                    slug = slug_match.group(1)
                    if slug in seen_slugs:
                        continue
                    seen_slugs.add(slug)

                    # Determine if it's a company or person profile
                    if "/company/" in profile_url or "#overview" in profile_url:
                        async for lead in self._scrape_company_profile(
                            profile_url, query, ctx
                        ):
                            yield lead
                    else:
                        async for lead in self._scrape_person_profile(
                            profile_url, query, ctx
                        ):
                            yield lead

                # Also try direct company profile URL pattern
                if not seen_slugs:
                    slug = query.lower().replace(" ", "-")
                    slug = re.sub(r"[^a-z0-9-]", "", slug)
                    direct_url = f"{PB_BASE}/profiles/company/{slug}"
                    async for lead in self._scrape_company_profile(
                        direct_url, query, ctx
                    ):
                        yield lead

        except Exception as e:
            logger.warning(f"PitchBook search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Company profile
    # ------------------------------------------------------------------

    async def _scrape_company_profile(
        self, url: str, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Scrape a PitchBook company profile page."""
        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(3)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("PitchBook CAPTCHA on company profile")
                    return

                title = await page.title()
                if "not found" in title.lower() or "404" in title:
                    return

                # Company name
                h1 = await page.query_selector("h1")
                company_name = ""
                if h1:
                    company_name = (await h1.inner_text()).strip()
                if not company_name:
                    company_name = query

                page_text = await page.inner_text("body")

                # Company lead
                company_lead = Lead(
                    full_name=company_name,
                    company_name=company_name,
                    lead_type=LeadType.COMPANY,
                    source_platforms=["pitchbook"],
                    tags=["startup"],
                )
                company_lead.add_profile("pitchbook", url)

                # Description
                desc_el = await page.query_selector(
                    '[class*="description"], [class*="summary"], '
                    '[class*="overview"] p, [class*="tagline"]'
                )
                if desc_el:
                    company_lead.bio = (await desc_el.inner_text()).strip()[:500]

                # Funding
                funding_match = re.search(
                    r"(?:Total Raised|Funding)\s*[:\s]*\$?([\d,.]+[MBK]?)",
                    page_text, re.IGNORECASE,
                )
                if funding_match:
                    company_lead.signals["funding_raised"] = funding_match.group(1)

                # Last funding round
                round_match = re.search(
                    r"(Series [A-Z]|Seed|Pre-Seed|Angel|IPO|Grant)",
                    page_text, re.IGNORECASE,
                )
                if round_match:
                    company_lead.signals["last_round"] = round_match.group(1)

                # Status
                status_lower = ""
                for marker in ["Dead", "Closed", "Out of Business", "Acquired",
                               "Inactive", "Active", "Operating"]:
                    if marker.lower() in page_text.lower():
                        status_lower = marker.lower()
                        company_lead.signals["company_status"] = status_lower
                        break
                if status_lower in ("dead", "closed", "out of business", "inactive"):
                    company_lead.tags.append("dead-startup")
                elif status_lower == "acquired":
                    company_lead.tags.append("acquired")

                # Website
                site_el = await page.query_selector(
                    'a[href*="http"]:not([href*="pitchbook"]):not([href*="google"]):not([href*="linkedin"])'
                )
                if site_el:
                    site_url = await site_el.get_attribute("href") or ""
                    if site_url and len(site_url) < 200:
                        company_lead.company_domain = self._extract_domain(site_url)
                        company_lead.add_profile("website", site_url)

                # Location
                loc_match = re.search(
                    r"(?:Headquarters|HQ|Location)\s*[:\s]*([\w\s,]+(?:USA|UK|Canada|Germany|France|India|Australia)[\w\s,]*)",
                    page_text, re.IGNORECASE,
                )
                if loc_match:
                    company_lead.location = loc_match.group(1).strip()[:100]

                # Industry
                industry_el = await page.query_selector(
                    '[class*="industry"], [class*="sector"], [class*="vertical"]'
                )
                if industry_el:
                    company_lead.industry = (await industry_el.inner_text()).strip()[:100]

                company_lead.set_scraped_now()
                yield company_lead

                # -- Extract people --
                async for lead in self._extract_people_from_page(
                    page, html, company_name, company_lead.company_domain, url, ctx
                ):
                    yield lead

        except Exception as e:
            logger.warning(f"PitchBook company profile failed for {url}: {e}")

    # ------------------------------------------------------------------
    # Person profile
    # ------------------------------------------------------------------

    async def _scrape_person_profile(
        self, url: str, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Scrape a PitchBook person profile page."""
        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    return

                title = await page.title()
                if "not found" in title.lower():
                    return

                h1 = await page.query_selector("h1")
                name = ""
                if h1:
                    name = (await h1.inner_text()).strip()

                if not name or len(name) < 2:
                    return

                page_text = await page.inner_text("body")

                lead = Lead(
                    full_name=name,
                    source_platforms=["pitchbook"],
                )
                lead.add_profile("pitchbook", url)

                parts = name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                # Title / role
                role_el = await page.query_selector(
                    '[class*="title"], [class*="role"], [class*="position"]'
                )
                if role_el:
                    lead.title = (await role_el.inner_text()).strip()[:100]

                # Company association
                company_el = await page.query_selector(
                    '[class*="company"], [class*="affiliation"] a'
                )
                if company_el:
                    lead.company_name = (await company_el.inner_text()).strip()
                if not lead.company_name:
                    lead.company_name = query

                # LinkedIn
                li_el = await page.query_selector('a[href*="linkedin.com/in/"]')
                if li_el:
                    li_url = await li_el.get_attribute("href") or ""
                    if li_url:
                        lead.add_profile("linkedin", li_url)

                # Tags
                title_lower = (lead.title or "").lower()
                for tag in ["founder", "co-founder", "ceo", "cto", "coo", "cfo",
                            "partner", "managing director", "investor", "board"]:
                    if tag in title_lower:
                        lead.tags.append(tag)
                if not lead.tags:
                    lead.tags.append("executive")

                # Bio
                bio_el = await page.query_selector(
                    '[class*="bio"], [class*="about"], [class*="description"]'
                )
                if bio_el:
                    lead.bio = (await bio_el.inner_text()).strip()[:500]

                lead.set_scraped_now()
                yield lead

        except Exception as e:
            logger.warning(f"PitchBook person profile failed for {url}: {e}")

    # ------------------------------------------------------------------
    # People extraction from company page
    # ------------------------------------------------------------------

    async def _extract_people_from_page(
        self,
        page,
        html: str,
        company_name: str,
        company_domain: str,
        pb_url: str,
        ctx: SearchContext,
    ) -> AsyncIterator[Lead]:
        """Extract team members from a PitchBook company profile."""
        # Look for people sections / cards
        people_cards = await page.query_selector_all(
            '[class*="person"], [class*="team"] li, [class*="executive"] li, '
            '[class*="board"] li, [class*="People"] [class*="card"]'
        )

        seen_names: set[str] = set()
        for card in people_cards:
            try:
                name_el = await card.query_selector(
                    'h3, h4, h5, [class*="name"], strong, a'
                )
                name = ""
                if name_el:
                    name = (await name_el.inner_text()).strip()

                role_el = await card.query_selector(
                    '[class*="title"], [class*="role"], span, small'
                )
                role = ""
                if role_el:
                    role = (await role_el.inner_text()).strip()

                li_el = await card.query_selector('a[href*="linkedin.com/in/"]')
                li_url = ""
                if li_el:
                    li_url = await li_el.get_attribute("href") or ""

                pb_person = await card.query_selector('a[href*="/profiles/"]')
                pb_person_url = ""
                if pb_person:
                    pb_person_url = await pb_person.get_attribute("href") or ""

                if not name or name in seen_names or len(name) < 2:
                    continue
                seen_names.add(name)

                lead = Lead(
                    full_name=name,
                    title=role[:100] if role else "",
                    company_name=company_name,
                    company_domain=company_domain,
                    source_platforms=["pitchbook"],
                )

                parts = name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                if li_url:
                    lead.add_profile("linkedin", li_url)
                if pb_person_url:
                    full_url = (
                        f"{PB_BASE}{pb_person_url}"
                        if pb_person_url.startswith("/")
                        else pb_person_url
                    )
                    lead.add_profile("pitchbook", full_url)

                role_lower = (role or "").lower()
                for tag in ["founder", "co-founder", "ceo", "cto", "coo",
                            "cfo", "partner", "board", "investor"]:
                    if tag in role_lower:
                        lead.tags.append(tag)
                if not lead.tags:
                    lead.tags.append("executive")

                lead.set_scraped_now()
                yield lead

            except Exception:
                continue

        # Fallback: LinkedIn URLs from HTML
        if not seen_names:
            li_pattern = re.compile(
                r"https?://(?:www\.)?linkedin\.com/in/([a-zA-Z0-9_-]+)"
            )
            for match in li_pattern.finditer(html):
                lead = Lead(
                    company_name=company_name,
                    company_domain=company_domain,
                    source_platforms=["pitchbook"],
                    tags=["team-member"],
                )
                lead.add_profile("linkedin", match.group(0), match.group(1))
                lead.add_profile("pitchbook", pb_url)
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
