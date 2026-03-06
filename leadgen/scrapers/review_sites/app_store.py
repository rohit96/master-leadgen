"""Apple App Store scraper — finds app developers and company info.

Uses Playwright to search apps.apple.com for app listings, then extracts
developer names, company info, app categories, ratings, and linked websites.
The App Store web interface requires JS rendering for search results.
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

APP_STORE_BASE = "https://apps.apple.com"


class AppStoreScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "app_store"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.REVIEW_SITE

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
            async for lead in self._search_apps(query, seen_slugs):
                yield lead

    async def _search_apps(
        self, query: str, seen: set[str]
    ) -> AsyncIterator[Lead]:
        """Search the Apple App Store for apps matching the query."""
        # Apple App Store search URL
        search_url = (
            f"{APP_STORE_BASE}/us/search?term={quote_plus(query)}"
        )

        try:
            async with get_page() as page:
                await page.goto(
                    search_url,
                    wait_until="domcontentloaded",
                    timeout=20000,
                )
                await asyncio.sleep(3)

                # Extract app listing cards
                app_cards = await page.query_selector_all(
                    '[class*="we-lockup"], '
                    '[class*="l-row"], '
                    'a[href*="/app/"], '
                    '[class*="search-result"]'
                )

                if not app_cards:
                    # Broader fallback
                    app_cards = await page.query_selector_all(
                        'section a[href*="/app/"], '
                        'li a[href*="/app/"]'
                    )

                for card in app_cards[:20]:
                    try:
                        lead = await self._parse_app_card(card, seen)
                        if lead:
                            yield lead
                    except Exception:
                        continue

        except Exception as e:
            logger.warning(f"App Store search failed for '{query}': {e}")

    async def _parse_app_card(
        self, card, seen: set[str]
    ) -> Lead | None:
        """Parse an App Store listing card into a Lead."""
        # App name
        name_el = await card.query_selector(
            '[class*="we-lockup__title"], '
            'h2, h3, '
            '[class*="app-name"], '
            '[class*="title"]'
        )
        app_name = ""
        if name_el:
            app_name = (await name_el.inner_text()).strip()
        else:
            app_name = (await card.inner_text()).strip()
            app_name = app_name.split("\n")[0].strip()

        if not app_name or len(app_name) < 2 or len(app_name) > 100:
            return None

        # De-dup
        slug = re.sub(r"[^a-z0-9]", "", app_name.lower())
        if slug in seen or not slug:
            return None
        seen.add(slug)

        # App URL
        link_el = await card.query_selector('a[href*="/app/"]')
        app_url = ""
        if link_el:
            app_url = await link_el.get_attribute("href") or ""
            if app_url and not app_url.startswith("http"):
                app_url = f"{APP_STORE_BASE}{app_url}"
        elif await card.get_attribute("href"):
            href = await card.get_attribute("href") or ""
            if "/app/" in href:
                app_url = (
                    href if href.startswith("http") else f"{APP_STORE_BASE}{href}"
                )

        # Developer name
        dev_el = await card.query_selector(
            '[class*="we-lockup__subtitle"], '
            '[class*="developer"], '
            '[class*="subtitle"], '
            'span[class*="by"]'
        )
        developer = ""
        if dev_el:
            developer = (await dev_el.inner_text()).strip()

        # Category
        cat_el = await card.query_selector(
            '[class*="genre"], '
            '[class*="category"]'
        )
        category = ""
        if cat_el:
            category = (await cat_el.inner_text()).strip()

        # Rating
        rating_el = await card.query_selector(
            '[class*="we-star-rating"], '
            '[class*="rating"], '
            'figure[aria-label*="star"]'
        )
        rating = ""
        if rating_el:
            rating_text = await rating_el.get_attribute("aria-label") or ""
            rating_match = re.search(r"(\d+\.?\d*)", rating_text)
            if rating_match:
                rating = rating_match.group(1)

        # Price
        price_el = await card.query_selector(
            '[class*="we-lockup__price"], '
            '[class*="price"]'
        )
        price = ""
        if price_el:
            price = (await price_el.inner_text()).strip()

        lead = Lead(
            full_name=app_name,
            company_name=developer or app_name,
            industry=category,
            lead_type=LeadType.COMPANY,
            source_platforms=["app_store"],
            tags=["ios-app", "mobile-developer"],
        )

        if app_url:
            lead.add_profile("app_store", app_url)

        if developer:
            lead.signals["app_store_developer"] = developer
        if rating:
            lead.signals["app_store_rating"] = float(rating)
        if price:
            lead.signals["app_store_price"] = price
        if category:
            lead.signals["app_store_category"] = category

        # Visit app page for enrichment
        if app_url:
            enriched = await self._scrape_app_page(app_url, lead)
            if enriched:
                return enriched

        lead.set_scraped_now()
        return lead

    async def _scrape_app_page(
        self, url: str, base_lead: Lead
    ) -> Lead | None:
        """Visit an App Store app page and extract detailed developer info."""
        try:
            async with get_page() as page:
                await page.goto(
                    url, wait_until="domcontentloaded", timeout=15000
                )
                await asyncio.sleep(2)

                # Developer name (more reliable on detail page)
                dev_el = await page.query_selector(
                    'h2[class*="product-header__identity"] a, '
                    '[class*="app-header__identity"] a, '
                    'a[href*="/developer/"]'
                )
                if dev_el:
                    dev_name = (await dev_el.inner_text()).strip()
                    if dev_name:
                        base_lead.company_name = dev_name
                        base_lead.signals["app_store_developer"] = dev_name

                    # Developer page URL
                    dev_url = await dev_el.get_attribute("href") or ""
                    if dev_url:
                        full_dev_url = (
                            dev_url
                            if dev_url.startswith("http")
                            else f"{APP_STORE_BASE}{dev_url}"
                        )
                        base_lead.signals["app_store_developer_url"] = (
                            full_dev_url
                        )

                # App description
                desc_el = await page.query_selector(
                    '[class*="section__description"], '
                    '[class*="we-truncate"], '
                    '[data-testid*="description"]'
                )
                if desc_el:
                    desc_text = (await desc_el.inner_text()).strip()
                    if desc_text:
                        base_lead.bio = desc_text[:500]

                # Rating and review count (more detailed on app page)
                rating_el = await page.query_selector(
                    '[class*="we-customer-ratings__averages"], '
                    '[class*="we-rating-count"]'
                )
                if rating_el:
                    rating_text = (await rating_el.inner_text()).strip()
                    rating_match = re.search(r"(\d+\.?\d*)", rating_text)
                    if rating_match:
                        base_lead.signals["app_store_rating"] = float(
                            rating_match.group(1)
                        )

                review_count_el = await page.query_selector(
                    '[class*="we-customer-ratings__count"], '
                    '[class*="rating-count"]'
                )
                if review_count_el:
                    count_text = (await review_count_el.inner_text()).strip()
                    count_match = re.search(r"([\d,.]+[KkMm]?)", count_text)
                    if count_match:
                        base_lead.signals["app_store_review_count"] = (
                            count_match.group(1)
                        )

                # What's New section (indicates active development)
                whatsnew_el = await page.query_selector(
                    '[class*="whats-new"], '
                    '[data-testid*="version-history"]'
                )
                if whatsnew_el:
                    version_text = (await whatsnew_el.inner_text()).strip()
                    version_match = re.search(
                        r"Version\s+([\d.]+)", version_text
                    )
                    if version_match:
                        base_lead.signals["app_store_latest_version"] = (
                            version_match.group(1)
                        )

                # Developer website from app info section
                info_links = await page.query_selector_all(
                    'a[class*="link"][href*="http"], '
                    '[class*="information"] a[href*="http"]'
                )
                for info_link in info_links:
                    href = await info_link.get_attribute("href") or ""
                    text = (await info_link.inner_text()).strip().lower()
                    if (
                        href
                        and "apple.com" not in href
                        and ("website" in text or "developer" in text or "support" in text)
                    ):
                        if "website" in text:
                            base_lead.company_domain = href
                        elif "support" in text:
                            base_lead.signals["app_store_support_url"] = href

                # Privacy policy link (useful for domain extraction)
                privacy_el = await page.query_selector(
                    'a[href*="privacy"], a[class*="privacy"]'
                )
                if privacy_el and not base_lead.company_domain:
                    priv_url = await privacy_el.get_attribute("href") or ""
                    if priv_url and "apple.com" not in priv_url:
                        base_lead.signals["app_store_privacy_url"] = priv_url

                base_lead.set_scraped_now()
                return base_lead

        except Exception as e:
            logger.debug(f"App Store page scrape failed for {url}: {e}")
            return None
