"""Clutch.co scraper — finds agencies, IT services companies, and their leadership.

Uses Playwright to search Clutch.co for company profiles, then extracts
company names, service categories, ratings, locations, and leadership info.
Clutch is heavily JS-rendered, so browser strategy is required.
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

CLUTCH_BASE = "https://clutch.co"


class ClutchScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "clutch"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.B2B_DIRECTORY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (4, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = ctx.company_names + ctx.keywords
        seen_slugs: set[str] = set()

        for query in queries[:15]:
            async for lead in self._search_companies(query, seen_slugs):
                yield lead

    async def _search_companies(
        self, query: str, seen: set[str]
    ) -> AsyncIterator[Lead]:
        """Search Clutch for companies matching the query."""
        search_url = f"{CLUTCH_BASE}/search?query={quote_plus(query)}"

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
                    logger.warning("Clutch CAPTCHA detected, skipping")
                    return

                # Extract company cards from search results
                company_cards = await page.query_selector_all(
                    '[class*="provider-row"], '
                    '[class*="provider-card"], '
                    '[class*="company-card"], '
                    'li[class*="provider"]'
                )

                if not company_cards:
                    # Fallback: look for links to /profile/ paths
                    company_cards = await page.query_selector_all(
                        'a[href*="/profile/"]'
                    )

                for card in company_cards[:20]:
                    try:
                        lead = await self._parse_company_card(card, seen)
                        if lead:
                            yield lead
                    except Exception:
                        continue

                # Fallback: extract from directory listing links
                async for lead in self._extract_from_directory_links(
                    page, seen
                ):
                    yield lead

        except Exception as e:
            logger.warning(f"Clutch search failed for '{query}': {e}")

    async def _parse_company_card(
        self, card, seen: set[str]
    ) -> Lead | None:
        """Parse a Clutch company card into a Lead."""
        # Company name
        name_el = await card.query_selector(
            'h3, h4, '
            '[class*="company-name"], '
            '[class*="provider-name"], '
            '[class*="title"] a, '
            'a[class*="name"]'
        )
        company_name = ""
        if name_el:
            company_name = (await name_el.inner_text()).strip()
        else:
            company_name = (await card.inner_text()).strip()
            company_name = company_name.split("\n")[0].strip()

        if not company_name or len(company_name) < 2:
            return None

        # De-dup
        slug = re.sub(r"[^a-z0-9]", "", company_name.lower())
        if slug in seen:
            return None
        seen.add(slug)

        # Profile URL
        link_el = await card.query_selector(
            'a[href*="/profile/"], a[href*="/company/"]'
        )
        profile_url = ""
        if link_el:
            profile_url = await link_el.get_attribute("href") or ""
            if profile_url and not profile_url.startswith("http"):
                profile_url = f"{CLUTCH_BASE}{profile_url}"

        # Rating
        rating_el = await card.query_selector(
            '[class*="rating"], '
            '[class*="star-rating"], '
            '[class*="score"]'
        )
        rating = ""
        if rating_el:
            rating_text = await rating_el.get_attribute("aria-label") or ""
            if not rating_text:
                rating_text = (await rating_el.inner_text()).strip()
            rating_match = re.search(r"(\d+\.?\d*)", rating_text)
            if rating_match:
                rating = rating_match.group(1)

        # Review count
        review_el = await card.query_selector(
            '[class*="review"], [class*="reviews-count"]'
        )
        review_count = ""
        if review_el:
            review_text = (await review_el.inner_text()).strip()
            count_match = re.search(r"(\d[\d,]*)", review_text)
            if count_match:
                review_count = count_match.group(1).replace(",", "")

        # Location
        location_el = await card.query_selector(
            '[class*="location"], '
            '[class*="locality"], '
            '[class*="address"]'
        )
        location = ""
        if location_el:
            location = (await location_el.inner_text()).strip()

        # Service line / category
        service_el = await card.query_selector(
            '[class*="service"], '
            '[class*="tagline"], '
            '[class*="focus"]'
        )
        service_line = ""
        if service_el:
            service_line = (await service_el.inner_text()).strip()

        # Min project size / hourly rate
        rate_el = await card.query_selector(
            '[class*="rate"], '
            '[class*="price"], '
            '[class*="budget"]'
        )
        hourly_rate = ""
        if rate_el:
            hourly_rate = (await rate_el.inner_text()).strip()

        # Company size
        size_el = await card.query_selector(
            '[class*="employees"], '
            '[class*="size"], '
            '[class*="team-size"]'
        )
        company_size = ""
        if size_el:
            company_size = (await size_el.inner_text()).strip()

        lead = Lead(
            company_name=company_name,
            location=location,
            industry=service_line,
            lead_type=LeadType.COMPANY,
            source_platforms=["clutch"],
            tags=["agency", "b2b-services"],
        )

        if profile_url:
            lead.add_profile("clutch", profile_url)

        if rating:
            lead.signals["clutch_rating"] = float(rating)
        if review_count:
            lead.signals["clutch_review_count"] = int(review_count)
        if service_line:
            lead.signals["clutch_service_line"] = service_line
        if hourly_rate:
            lead.signals["clutch_hourly_rate"] = hourly_rate
        if company_size:
            lead.signals["clutch_company_size"] = company_size

        lead.set_scraped_now()
        return lead

    async def _extract_from_directory_links(
        self, page, seen: set[str]
    ) -> AsyncIterator[Lead]:
        """Fallback: extract from profile links on the page."""
        try:
            links = await page.query_selector_all(
                'a[href*="/profile/"], a[href*="/company/"]'
            )

            for link in links[:30]:
                href = await link.get_attribute("href") or ""
                text = (await link.inner_text()).strip()

                if not text or len(text) < 2 or len(text) > 100:
                    continue

                slug = re.sub(r"[^a-z0-9]", "", text.lower())
                if slug in seen:
                    continue
                seen.add(slug)

                full_url = (
                    href
                    if href.startswith("http")
                    else f"{CLUTCH_BASE}{href}"
                )

                lead = Lead(
                    company_name=text,
                    lead_type=LeadType.COMPANY,
                    source_platforms=["clutch"],
                    tags=["agency", "b2b-services"],
                )
                lead.add_profile("clutch", full_url)

                # Visit profile page for enrichment
                enriched = await self._scrape_profile_page(full_url, lead)
                if enriched:
                    yield enriched
                else:
                    lead.set_scraped_now()
                    yield lead

        except Exception as e:
            logger.debug(f"Clutch link extraction failed: {e}")

    async def _scrape_profile_page(
        self, url: str, base_lead: Lead
    ) -> Lead | None:
        """Visit a Clutch profile page and extract detailed company info."""
        try:
            async with get_page() as page:
                await page.goto(
                    url, wait_until="domcontentloaded", timeout=15000
                )
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    return None

                # Company website
                website_el = await page.query_selector(
                    'a[class*="website"], '
                    'a[data-link_type*="website"], '
                    'a[href*="utm_source=clutch"]'
                )
                if website_el:
                    website = await website_el.get_attribute("href") or ""
                    if website and "clutch.co" not in website:
                        base_lead.company_domain = website

                # Company description
                desc_el = await page.query_selector(
                    '[class*="description"], '
                    '[class*="about"], '
                    '[class*="summary"]'
                )
                if desc_el:
                    desc_text = (await desc_el.inner_text()).strip()
                    base_lead.bio = desc_text[:500]

                # Leadership / key contacts
                people_els = await page.query_selector_all(
                    '[class*="team-member"], '
                    '[class*="leadership"], '
                    '[class*="contact-person"]'
                )
                for person_el in people_els[:5]:
                    person_name_el = await person_el.query_selector(
                        '[class*="name"], h4, h5, strong'
                    )
                    person_title_el = await person_el.query_selector(
                        '[class*="title"], [class*="position"], span'
                    )
                    if person_name_el:
                        pname = (await person_name_el.inner_text()).strip()
                        ptitle = ""
                        if person_title_el:
                            ptitle = (await person_title_el.inner_text()).strip()
                        base_lead.signals.setdefault("clutch_leadership", [])
                        base_lead.signals["clutch_leadership"].append(
                            {"name": pname, "title": ptitle}
                        )

                # LinkedIn link
                li_links = await page.query_selector_all(
                    'a[href*="linkedin.com"]'
                )
                for li_link in li_links:
                    li_url = await li_link.get_attribute("href") or ""
                    if "linkedin.com/company/" in li_url:
                        base_lead.add_profile("linkedin", li_url)

                # Clutch-specific details
                detail_items = await page.query_selector_all(
                    '[class*="detail"], [class*="field"]'
                )
                for item in detail_items:
                    text = (await item.inner_text()).strip().lower()
                    if "founded" in text:
                        year_match = re.search(r"((?:19|20)\d{2})", text)
                        if year_match:
                            base_lead.signals["clutch_founded"] = (
                                year_match.group(1)
                            )
                    elif "employee" in text:
                        size_match = re.search(
                            r"(\d[\d,]*\s*[-–]\s*\d[\d,]*|\d[\d,]*\+?)", text
                        )
                        if size_match:
                            base_lead.signals["clutch_company_size"] = (
                                size_match.group(1)
                            )

                base_lead.set_scraped_now()
                return base_lead

        except Exception as e:
            logger.debug(f"Clutch profile scrape failed for {url}: {e}")
            return None
