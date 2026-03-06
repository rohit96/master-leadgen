"""G2 scraper — finds B2B software companies and their leadership.

Uses Playwright to search G2.com for product listings, then extracts
company names, product categories, and linked company profiles.
G2 is heavily JS-rendered, so browser strategy is required.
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

G2_BASE = "https://www.g2.com"


class G2Scraper(BaseScraper):

    @property
    def name(self) -> str:
        return "g2"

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
            async for lead in self._search_products(query, seen_slugs):
                yield lead

    async def _search_products(
        self, query: str, seen: set[str]
    ) -> AsyncIterator[Lead]:
        """Search G2 for products matching the query."""
        search_url = f"{G2_BASE}/search?query={quote_plus(query)}"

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
                    logger.warning("G2 CAPTCHA detected, skipping")
                    return

                # Extract product cards from search results
                # G2 uses various card layouts; try multiple selectors
                product_cards = await page.query_selector_all(
                    '[class*="product-card"], '
                    '[data-testid*="product"], '
                    '.paper--product, '
                    'div[id*="product-card"]'
                )

                if not product_cards:
                    # Fallback: look for any links to /products/ paths
                    product_cards = await page.query_selector_all(
                        'a[href*="/products/"]'
                    )

                for card in product_cards[:20]:
                    try:
                        lead = await self._parse_product_card(card, page, seen)
                        if lead:
                            yield lead
                    except Exception:
                        continue

                # Also try to extract from structured product list pages
                async for lead in self._extract_from_search_results(
                    page, seen
                ):
                    yield lead

        except Exception as e:
            logger.warning(f"G2 search failed for '{query}': {e}")

    async def _parse_product_card(
        self, card, page, seen: set[str]
    ) -> Lead | None:
        """Parse a product card element into a Lead."""
        # Try to find product name
        name_el = await card.query_selector(
            'h3, h4, [class*="product-name"], [class*="title"], div[class*="name"]'
        )
        product_name = ""
        if name_el:
            product_name = (await name_el.inner_text()).strip()
        else:
            # Card itself might be a link with text
            product_name = (await card.inner_text()).strip()
            # Take only first line if multiline
            product_name = product_name.split("\n")[0].strip()

        if not product_name or len(product_name) < 2:
            return None

        # De-dup by product name slug
        slug = re.sub(r"[^a-z0-9]", "", product_name.lower())
        if slug in seen:
            return None
        seen.add(slug)

        # Try to find product URL
        link_el = await card.query_selector('a[href*="/products/"]')
        product_url = ""
        if link_el:
            product_url = await link_el.get_attribute("href") or ""
            if product_url and not product_url.startswith("http"):
                product_url = f"{G2_BASE}{product_url}"

        # Try to find vendor/company name
        vendor_el = await card.query_selector(
            '[class*="vendor"], [class*="company"], '
            '[class*="by-line"], [class*="seller"], small'
        )
        vendor_name = ""
        if vendor_el:
            vendor_name = (await vendor_el.inner_text()).strip()
            # Remove "by " prefix
            vendor_name = re.sub(r"^by\s+", "", vendor_name, flags=re.IGNORECASE)

        # Try to find rating
        rating_el = await card.query_selector(
            '[class*="rating"], [class*="star"], [aria-label*="star"]'
        )
        rating = ""
        if rating_el:
            rating_text = await rating_el.get_attribute("aria-label") or ""
            if not rating_text:
                rating_text = (await rating_el.inner_text()).strip()
            rating_match = re.search(r"(\d+\.?\d*)", rating_text)
            if rating_match:
                rating = rating_match.group(1)

        # Try to find review count
        review_el = await card.query_selector(
            '[class*="review-count"], [class*="reviews"]'
        )
        review_count = ""
        if review_el:
            review_text = (await review_el.inner_text()).strip()
            count_match = re.search(r"(\d[\d,]*)", review_text)
            if count_match:
                review_count = count_match.group(1).replace(",", "")

        # Try to find category
        cat_el = await card.query_selector(
            '[class*="category"], [class*="segment"]'
        )
        category = ""
        if cat_el:
            category = (await cat_el.inner_text()).strip()

        lead = Lead(
            full_name=product_name,
            company_name=vendor_name or product_name,
            lead_type=LeadType.COMPANY,
            industry=category,
            source_platforms=["g2"],
            tags=["b2b-software"],
        )

        if product_url:
            lead.add_profile("g2", product_url)

        if rating:
            lead.signals["g2_rating"] = float(rating)
        if review_count:
            lead.signals["g2_review_count"] = int(review_count)
        if category:
            lead.signals["g2_category"] = category

        lead.set_scraped_now()
        return lead

    async def _extract_from_search_results(
        self, page, seen: set[str]
    ) -> AsyncIterator[Lead]:
        """Fallback extraction from broader search result structure."""
        try:
            # Look for any product links we may have missed
            all_product_links = await page.query_selector_all(
                'a[href*="/products/"]'
            )

            for link in all_product_links[:30]:
                href = await link.get_attribute("href") or ""
                text = (await link.inner_text()).strip()

                if not text or len(text) < 2 or len(text) > 100:
                    continue

                slug = re.sub(r"[^a-z0-9]", "", text.lower())
                if slug in seen:
                    continue
                seen.add(slug)

                full_url = href if href.startswith("http") else f"{G2_BASE}{href}"

                # Try to extract company name from the product URL slug
                url_match = re.search(r"/products/([^/?#]+)", href)
                product_slug = url_match.group(1) if url_match else ""

                lead = Lead(
                    full_name=text,
                    company_name=text,
                    lead_type=LeadType.COMPANY,
                    source_platforms=["g2"],
                    tags=["b2b-software"],
                )
                lead.add_profile("g2", full_url, product_slug)

                # Visit the product page to get more details
                async for enriched_lead in self._scrape_product_page(
                    full_url, lead
                ):
                    yield enriched_lead
                    break  # Only yield the enriched version

                # If we didn't enrich, yield the basic lead
                if not lead.signals:
                    lead.set_scraped_now()
                    yield lead

        except Exception as e:
            logger.debug(f"G2 fallback extraction failed: {e}")

    async def _scrape_product_page(
        self, url: str, base_lead: Lead
    ) -> AsyncIterator[Lead]:
        """Visit a G2 product page and extract detailed information."""
        try:
            async with get_page() as page:
                await page.goto(
                    url, wait_until="domcontentloaded", timeout=15000
                )
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    return

                # Extract company website
                website_el = await page.query_selector(
                    'a[href*="visit-website"], '
                    'a[data-testid*="website"], '
                    '[class*="website"] a'
                )
                if website_el:
                    website = await website_el.get_attribute("href") or ""
                    if website and "g2.com" not in website:
                        base_lead.company_domain = website

                # Extract description
                desc_el = await page.query_selector(
                    '[class*="description"], '
                    '[class*="about"], '
                    '[itemprop="description"]'
                )
                if desc_el:
                    desc_text = (await desc_el.inner_text()).strip()
                    base_lead.bio = desc_text[:500]

                # Extract company details from sidebar
                detail_els = await page.query_selector_all(
                    '[class*="detail"], [class*="attribute"]'
                )
                for el in detail_els:
                    text = (await el.inner_text()).strip().lower()
                    if "headquarter" in text or "location" in text:
                        # Next sibling or child might have the value
                        value_el = await el.query_selector("span, p, div")
                        if value_el:
                            base_lead.location = (
                                await value_el.inner_text()
                            ).strip()
                    elif "founded" in text:
                        value_el = await el.query_selector("span, p, div")
                        if value_el:
                            founded = (await value_el.inner_text()).strip()
                            base_lead.signals["g2_founded"] = founded

                # Extract LinkedIn profile link if present
                li_links = await page.query_selector_all(
                    'a[href*="linkedin.com"]'
                )
                for li_link in li_links:
                    li_url = await li_link.get_attribute("href") or ""
                    if "linkedin.com/company/" in li_url:
                        base_lead.add_profile("linkedin", li_url)
                    elif "linkedin.com/in/" in li_url:
                        base_lead.add_profile("linkedin", li_url)

                # Extract Twitter link
                tw_links = await page.query_selector_all(
                    'a[href*="twitter.com"], a[href*="x.com"]'
                )
                for tw_link in tw_links:
                    tw_url = await tw_link.get_attribute("href") or ""
                    if tw_url:
                        base_lead.add_profile("twitter", tw_url)

                base_lead.set_scraped_now()
                yield base_lead

        except Exception as e:
            logger.debug(f"G2 product page scrape failed for {url}: {e}")
