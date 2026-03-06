"""Capterra scraper — finds B2B software vendors and review summaries.

Uses Playwright to search Capterra.com for software products, then
extracts vendor names, software categories, ratings, and review summaries.
Capterra requires JS rendering for its search results.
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

CAPTERRA_BASE = "https://www.capterra.com"


class CapterraScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "capterra"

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
            async for lead in self._search_software(query, seen_slugs):
                yield lead

    async def _search_software(
        self, query: str, seen: set[str]
    ) -> AsyncIterator[Lead]:
        """Search Capterra for software matching the query."""
        search_url = f"{CAPTERRA_BASE}/search/?query={quote_plus(query)}"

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
                    logger.warning("Capterra CAPTCHA detected, skipping")
                    return

                # Extract product listing cards
                # Capterra uses card-based layouts for search results
                product_cards = await page.query_selector_all(
                    '[class*="listing-card"], '
                    '[data-testid*="product-card"], '
                    '[class*="product-card"], '
                    '[class*="search-result"]'
                )

                if not product_cards:
                    # Broader fallback: look for structured list items
                    product_cards = await page.query_selector_all(
                        'div[class*="card"], '
                        'article, '
                        'li[class*="product"]'
                    )

                for card in product_cards[:20]:
                    try:
                        lead = await self._parse_listing_card(card, seen)
                        if lead:
                            yield lead
                    except Exception:
                        continue

                # Fallback: extract from product links
                if not product_cards:
                    async for lead in self._extract_from_links(page, seen):
                        yield lead

        except Exception as e:
            logger.warning(f"Capterra search failed for '{query}': {e}")

    async def _parse_listing_card(
        self, card, seen: set[str]
    ) -> Lead | None:
        """Parse a Capterra listing card into a Lead."""
        # Software name
        name_el = await card.query_selector(
            'h2, h3, h4, '
            '[class*="product-name"], '
            '[class*="listing-name"], '
            '[class*="title"] a, '
            'a[class*="name"]'
        )
        software_name = ""
        if name_el:
            software_name = (await name_el.inner_text()).strip()

        if not software_name or len(software_name) < 2:
            return None

        # De-dup
        slug = re.sub(r"[^a-z0-9]", "", software_name.lower())
        if slug in seen:
            return None
        seen.add(slug)

        # Vendor / company name
        vendor_el = await card.query_selector(
            '[class*="vendor"], '
            '[class*="company"], '
            '[class*="by-line"], '
            '[class*="provider"]'
        )
        vendor_name = ""
        if vendor_el:
            vendor_name = (await vendor_el.inner_text()).strip()
            vendor_name = re.sub(
                r"^by\s+", "", vendor_name, flags=re.IGNORECASE
            )

        # Product URL
        link_el = await card.query_selector(
            'a[href*="/software/"], a[href*="/p/"], a[href*="/reviews/"]'
        )
        product_url = ""
        if link_el:
            product_url = await link_el.get_attribute("href") or ""
            if product_url and not product_url.startswith("http"):
                product_url = f"{CAPTERRA_BASE}{product_url}"

        # Rating
        rating_el = await card.query_selector(
            '[class*="rating"], '
            '[class*="overall-rating"], '
            '[aria-label*="rating"]'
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
            '[class*="review-count"], '
            '[class*="reviews"], '
            '[class*="num-reviews"]'
        )
        review_count = ""
        if review_el:
            review_text = (await review_el.inner_text()).strip()
            count_match = re.search(r"(\d[\d,]*)", review_text)
            if count_match:
                review_count = count_match.group(1).replace(",", "")

        # Description / snippet
        desc_el = await card.query_selector(
            '[class*="description"], '
            '[class*="snippet"], '
            '[class*="summary"], '
            'p'
        )
        description = ""
        if desc_el:
            description = (await desc_el.inner_text()).strip()[:500]

        # Category
        cat_el = await card.query_selector(
            '[class*="category"], [class*="segment"], [class*="type"]'
        )
        category = ""
        if cat_el:
            category = (await cat_el.inner_text()).strip()

        lead = Lead(
            full_name=software_name,
            company_name=vendor_name or software_name,
            bio=description,
            lead_type=LeadType.COMPANY,
            industry=category,
            source_platforms=["capterra"],
            tags=["b2b-software"],
        )

        if product_url:
            lead.add_profile("capterra", product_url)

        if rating:
            lead.signals["capterra_rating"] = float(rating)
        if review_count:
            lead.signals["capterra_review_count"] = int(review_count)
        if category:
            lead.signals["capterra_category"] = category

        lead.set_scraped_now()
        return lead

    async def _extract_from_links(
        self, page, seen: set[str]
    ) -> AsyncIterator[Lead]:
        """Fallback: extract leads from product links on the page."""
        try:
            links = await page.query_selector_all(
                'a[href*="/software/"], a[href*="/p/"], a[href*="/reviews/"]'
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
                    else f"{CAPTERRA_BASE}{href}"
                )

                lead = Lead(
                    full_name=text,
                    company_name=text,
                    lead_type=LeadType.COMPANY,
                    source_platforms=["capterra"],
                    tags=["b2b-software"],
                )
                lead.add_profile("capterra", full_url)

                # Try to scrape the product page for more detail
                enriched = await self._scrape_product_page(full_url, lead)
                if enriched:
                    yield enriched
                else:
                    lead.set_scraped_now()
                    yield lead

        except Exception as e:
            logger.debug(f"Capterra link extraction failed: {e}")

    async def _scrape_product_page(
        self, url: str, base_lead: Lead
    ) -> Lead | None:
        """Visit a Capterra product page and extract detailed info."""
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
                    'a[href*="visit"], '
                    'a[data-testid*="website"], '
                    '[class*="website"] a, '
                    'a[rel="noopener"][target="_blank"]'
                )
                if website_el:
                    website = await website_el.get_attribute("href") or ""
                    if website and "capterra.com" not in website:
                        base_lead.company_domain = website

                # Full description
                desc_el = await page.query_selector(
                    '[class*="description"], '
                    '[class*="about"], '
                    '[class*="overview"]'
                )
                if desc_el:
                    desc_text = (await desc_el.inner_text()).strip()
                    if desc_text and len(desc_text) > len(base_lead.bio):
                        base_lead.bio = desc_text[:500]

                # Pros summary (useful signal)
                pros_el = await page.query_selector(
                    '[class*="pros"], [data-testid*="pros"]'
                )
                if pros_el:
                    pros_text = (await pros_el.inner_text()).strip()
                    base_lead.signals["capterra_pros_summary"] = pros_text[:300]

                # Cons summary
                cons_el = await page.query_selector(
                    '[class*="cons"], [data-testid*="cons"]'
                )
                if cons_el:
                    cons_text = (await cons_el.inner_text()).strip()
                    base_lead.signals["capterra_cons_summary"] = cons_text[:300]

                # Company size / details
                detail_items = await page.query_selector_all(
                    '[class*="detail-item"], '
                    '[class*="info-item"], '
                    '[class*="attribute"]'
                )
                for item in detail_items:
                    text = (await item.inner_text()).strip().lower()
                    if "company size" in text or "employees" in text:
                        value_match = re.search(
                            r"(\d[\d,]*\s*[-–]\s*\d[\d,]*|\d[\d,]*\+?)", text
                        )
                        if value_match:
                            base_lead.signals["capterra_company_size"] = (
                                value_match.group(1)
                            )
                    elif "founded" in text or "year" in text:
                        year_match = re.search(r"((?:19|20)\d{2})", text)
                        if year_match:
                            base_lead.signals["capterra_founded"] = (
                                year_match.group(1)
                            )

                base_lead.set_scraped_now()
                return base_lead

        except Exception as e:
            logger.debug(f"Capterra product page scrape failed for {url}: {e}")
            return None
