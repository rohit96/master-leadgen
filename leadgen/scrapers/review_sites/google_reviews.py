"""Google Reviews scraper — finds businesses and owner info from Google Maps.

Uses Playwright to search Google Maps/Places for business listings, then
extracts business names, owner info, ratings, review counts, and addresses.
Google Maps is JS-heavy and requires browser rendering.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.browser import get_page
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

GOOGLE_MAPS_BASE = "https://www.google.com/maps"


class GoogleReviewsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "google_reviews"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.REVIEW_SITE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (3, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = ctx.company_names + ctx.keywords
        seen_slugs: set[str] = set()

        for query in queries[:10]:
            # Append location context if available
            search_query = query
            if ctx.locations:
                search_query = f"{query} {ctx.locations[0]}"

            async for lead in self._search_places(search_query, seen_slugs):
                yield lead

    async def _search_places(
        self, query: str, seen: set[str]
    ) -> AsyncIterator[Lead]:
        """Search Google Maps for businesses matching the query."""
        search_url = (
            f"{GOOGLE_MAPS_BASE}/search/{quote_plus(query)}"
        )

        try:
            async with get_page() as page:
                await page.goto(
                    search_url,
                    wait_until="domcontentloaded",
                    timeout=25000,
                )
                await asyncio.sleep(4)

                # Google Maps renders results in a side panel
                # Wait for results to appear
                try:
                    await page.wait_for_selector(
                        '[role="feed"], [class*="result"], a[href*="/maps/place/"]',
                        timeout=10000,
                    )
                except Exception:
                    logger.debug(f"Google Maps results not found for '{query}'")
                    return

                # Extract business listing elements
                listing_els = await page.query_selector_all(
                    'a[href*="/maps/place/"], '
                    'div[class*="result-container"], '
                    '[role="article"]'
                )

                if not listing_els:
                    # Broader fallback
                    listing_els = await page.query_selector_all(
                        '[class*="Nv2PK"], '  # Common Maps result class
                        '[class*="hfpxzc"]'    # Maps link class
                    )

                for el in listing_els[:15]:
                    try:
                        lead = await self._parse_listing(el, page, seen)
                        if lead:
                            yield lead
                    except Exception:
                        continue

        except Exception as e:
            logger.warning(f"Google Maps search failed for '{query}': {e}")

    async def _parse_listing(
        self, el, page, seen: set[str]
    ) -> Lead | None:
        """Parse a Google Maps listing element into a Lead."""
        # Business name
        name_el = await el.query_selector(
            '[class*="fontHeadlineSmall"], '
            '[class*="qBF1Pd"], '
            'h3, span[class*="title"]'
        )
        business_name = ""
        if name_el:
            business_name = (await name_el.inner_text()).strip()
        else:
            # Try aria-label on link elements
            aria = await el.get_attribute("aria-label") or ""
            if aria:
                business_name = aria.strip()

        if not business_name or len(business_name) < 2:
            return None

        # De-dup
        slug = re.sub(r"[^a-z0-9]", "", business_name.lower())
        if slug in seen or not slug:
            return None
        seen.add(slug)

        # Place URL
        place_url = ""
        link_el = await el.query_selector('a[href*="/maps/place/"]')
        if link_el:
            place_url = await link_el.get_attribute("href") or ""
        elif await el.get_attribute("href"):
            href = await el.get_attribute("href") or ""
            if "/maps/place/" in href:
                place_url = href

        # Rating
        rating_el = await el.query_selector(
            '[class*="MW4etd"], '
            '[class*="rating"], '
            'span[role="img"]'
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
        review_el = await el.query_selector(
            '[class*="UY7F9"], '
            '[class*="review"], '
            'span[class*="count"]'
        )
        review_count = ""
        if review_el:
            review_text = (await review_el.inner_text()).strip()
            count_match = re.search(r"\(?([\d,]+)\)?", review_text)
            if count_match:
                review_count = count_match.group(1).replace(",", "")

        # Category / business type
        category_el = await el.query_selector(
            '[class*="W4Efsd"]:nth-child(1), '
            '[class*="category"], '
            '[class*="type"]'
        )
        category = ""
        if category_el:
            cat_text = (await category_el.inner_text()).strip()
            # Often formatted as "Category · Price level" or similar
            category = cat_text.split("\n")[0].strip()
            category = category.split(" · ")[0].strip()

        # Address
        address_el = await el.query_selector(
            '[class*="W4Efsd"]:nth-child(2), '
            '[class*="address"]'
        )
        address = ""
        if address_el:
            address = (await address_el.inner_text()).strip()
            address = address.split("\n")[0].strip()[:200]

        # Phone (sometimes visible in snippet)
        full_text = (await el.inner_text()).strip()
        phone = ""
        phone_match = re.search(
            r"(\+?\d[\d\s\-().]{7,15}\d)", full_text
        )
        if phone_match:
            phone = phone_match.group(1).strip()

        lead = Lead(
            company_name=business_name,
            phone=phone,
            location=address,
            industry=category,
            lead_type=LeadType.COMPANY,
            source_platforms=["google_maps"],
            tags=["local-business"],
        )

        if place_url:
            lead.add_profile("google_maps", place_url)

        if rating:
            lead.signals["google_rating"] = float(rating)
        if review_count:
            lead.signals["google_review_count"] = int(review_count)
        if category:
            lead.signals["google_category"] = category

        # Try clicking into the place for more details
        if place_url:
            enriched = await self._scrape_place_detail(place_url, lead)
            if enriched:
                return enriched

        lead.set_scraped_now()
        return lead

    async def _scrape_place_detail(
        self, url: str, base_lead: Lead
    ) -> Lead | None:
        """Visit a Google Maps place page to extract owner/business details."""
        try:
            async with get_page() as page:
                await page.goto(
                    url, wait_until="domcontentloaded", timeout=20000
                )
                await asyncio.sleep(3)

                # Business website
                website_el = await page.query_selector(
                    'a[data-item-id="authority"], '
                    'a[class*="CsEnBe"][href*="http"], '
                    'a[aria-label*="Website"]'
                )
                if website_el:
                    website = await website_el.get_attribute("href") or ""
                    if website and "google.com" not in website:
                        base_lead.company_domain = website

                # Phone number
                phone_el = await page.query_selector(
                    'button[data-item-id*="phone"], '
                    '[data-tooltip*="phone"], '
                    '[aria-label*="Phone"]'
                )
                if phone_el and not base_lead.phone:
                    phone_text = await phone_el.get_attribute("aria-label") or ""
                    if not phone_text:
                        phone_text = (await phone_el.inner_text()).strip()
                    phone_match = re.search(
                        r"(\+?\d[\d\s\-().]{7,15}\d)", phone_text
                    )
                    if phone_match:
                        base_lead.phone = phone_match.group(1).strip()

                # Full address
                addr_el = await page.query_selector(
                    'button[data-item-id="address"], '
                    '[aria-label*="Address"]'
                )
                if addr_el:
                    addr_text = await addr_el.get_attribute("aria-label") or ""
                    if not addr_text:
                        addr_text = (await addr_el.inner_text()).strip()
                    addr_text = re.sub(r"^Address:\s*", "", addr_text).strip()
                    if addr_text:
                        base_lead.location = addr_text[:200]

                # Hours
                hours_el = await page.query_selector(
                    '[aria-label*="Hours"], '
                    '[data-item-id*="oh"]'
                )
                if hours_el:
                    hours_label = await hours_el.get_attribute("aria-label") or ""
                    if hours_label:
                        base_lead.signals["google_hours"] = hours_label[:200]

                # Owner responses (indicates owner engagement)
                owner_responses = await page.query_selector_all(
                    '[class*="owner-response"], '
                    '[class*="CDe7pd"]'
                )
                if owner_responses:
                    base_lead.signals["google_owner_responses"] = len(
                        owner_responses
                    )

                # Business description
                about_el = await page.query_selector(
                    '[class*="WeS02d"], '
                    '[class*="PYvSYb"], '
                    '[class*="bfdHYd"]'
                )
                if about_el:
                    about_text = (await about_el.inner_text()).strip()
                    if about_text:
                        base_lead.bio = about_text[:500]

                base_lead.set_scraped_now()
                return base_lead

        except Exception as e:
            logger.debug(
                f"Google Maps place detail scrape failed for {url}: {e}"
            )
            return None
