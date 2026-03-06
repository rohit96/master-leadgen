"""Google Play Store scraper — finds app developers and company info.

Uses Playwright to search play.google.com for Android app listings, then
extracts developer names, company info, ratings, install counts, and websites.
The Play Store web interface requires JS rendering for search results.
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

PLAY_STORE_BASE = "https://play.google.com"


class PlayStoreScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "play_store"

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
        """Search Google Play Store for apps matching the query."""
        search_url = (
            f"{PLAY_STORE_BASE}/store/search?q={quote_plus(query)}&c=apps"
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
                    'div[class*="ULeU3b"], '  # Common Play Store card class
                    'a[href*="/store/apps/details"], '
                    '[class*="VfPpkd-EScbFb-JIbuQc"], '
                    'div[class*="card"]'
                )

                if not app_cards:
                    # Broader fallback
                    app_cards = await page.query_selector_all(
                        'c-wiz a[href*="/store/apps/"], '
                        'a[href*="id="]'
                    )

                for card in app_cards[:20]:
                    try:
                        lead = await self._parse_app_card(card, seen)
                        if lead:
                            yield lead
                    except Exception:
                        continue

        except Exception as e:
            logger.warning(f"Play Store search failed for '{query}': {e}")

    async def _parse_app_card(
        self, card, seen: set[str]
    ) -> Lead | None:
        """Parse a Play Store listing card into a Lead."""
        # App name
        name_el = await card.query_selector(
            'span[class*="DdYX5"], '
            '[class*="ubGTjb"], '
            '[class*="title"], '
            'h3, span[title]'
        )
        app_name = ""
        if name_el:
            app_name = (await name_el.inner_text()).strip()
            if not app_name:
                app_name = await name_el.get_attribute("title") or ""
        else:
            text = (await card.inner_text()).strip()
            app_name = text.split("\n")[0].strip()

        if not app_name or len(app_name) < 2 or len(app_name) > 100:
            return None

        # De-dup
        slug = re.sub(r"[^a-z0-9]", "", app_name.lower())
        if slug in seen or not slug:
            return None
        seen.add(slug)

        # App URL
        link_el = await card.query_selector(
            'a[href*="/store/apps/details"]'
        )
        app_url = ""
        app_id = ""
        if link_el:
            app_url = await link_el.get_attribute("href") or ""
            if app_url and not app_url.startswith("http"):
                app_url = f"{PLAY_STORE_BASE}{app_url}"
            # Extract app package id
            id_match = re.search(r"id=([^&]+)", app_url)
            if id_match:
                app_id = id_match.group(1)
        elif await card.get_attribute("href"):
            href = await card.get_attribute("href") or ""
            if "/store/apps/" in href:
                app_url = (
                    href
                    if href.startswith("http")
                    else f"{PLAY_STORE_BASE}{href}"
                )

        # Developer name
        dev_el = await card.query_selector(
            'span[class*="wMUdtb"], '
            '[class*="developer"], '
            '[class*="subtitle"], '
            'a[href*="/store/apps/developer"]'
        )
        developer = ""
        if dev_el:
            developer = (await dev_el.inner_text()).strip()

        # Rating
        rating_el = await card.query_selector(
            '[class*="w2kbF"], '
            '[class*="pf5lIe"], '
            '[aria-label*="Rated"], '
            '[class*="rating"]'
        )
        rating = ""
        if rating_el:
            rating_text = await rating_el.get_attribute("aria-label") or ""
            if not rating_text:
                rating_text = (await rating_el.inner_text()).strip()
            rating_match = re.search(r"(\d+\.?\d*)", rating_text)
            if rating_match:
                rating = rating_match.group(1)

        lead = Lead(
            full_name=app_name,
            company_name=developer or app_name,
            lead_type=LeadType.COMPANY,
            source_platforms=["play_store"],
            tags=["android-app", "mobile-developer"],
        )

        if app_url:
            lead.add_profile("play_store", app_url)

        if developer:
            lead.signals["play_store_developer"] = developer
        if rating:
            lead.signals["play_store_rating"] = float(rating)
        if app_id:
            lead.signals["play_store_app_id"] = app_id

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
        """Visit a Play Store app page and extract detailed developer info."""
        try:
            async with get_page() as page:
                await page.goto(
                    url, wait_until="domcontentloaded", timeout=15000
                )
                await asyncio.sleep(2)

                # Developer name (more reliable on detail page)
                dev_el = await page.query_selector(
                    'a[href*="/store/apps/developer"], '
                    'a[href*="/store/apps/dev"], '
                    'div[class*="Vbfug"] a'
                )
                if dev_el:
                    dev_name = (await dev_el.inner_text()).strip()
                    if dev_name:
                        base_lead.company_name = dev_name
                        base_lead.signals["play_store_developer"] = dev_name

                    # Developer page URL
                    dev_url = await dev_el.get_attribute("href") or ""
                    if dev_url:
                        full_dev_url = (
                            dev_url
                            if dev_url.startswith("http")
                            else f"{PLAY_STORE_BASE}{dev_url}"
                        )
                        base_lead.signals["play_store_developer_url"] = (
                            full_dev_url
                        )

                # App description
                desc_el = await page.query_selector(
                    '[data-g-id="description"], '
                    'div[class*="bARER"], '
                    '[itemprop="description"]'
                )
                if desc_el:
                    desc_text = (await desc_el.inner_text()).strip()
                    if desc_text:
                        base_lead.bio = desc_text[:500]

                # Install count
                install_el = await page.query_selector(
                    '[class*="ClM7O"]:has-text("Downloads"), '
                    'div:has-text("Downloads")'
                )
                if install_el:
                    install_text = (await install_el.inner_text()).strip()
                    install_match = re.search(
                        r"([\d,]+[KkMmBb+]*)", install_text
                    )
                    if install_match:
                        base_lead.signals["play_store_installs"] = (
                            install_match.group(1)
                        )

                # Category
                cat_el = await page.query_selector(
                    'a[href*="/store/apps/category/"], '
                    '[itemprop="genre"]'
                )
                if cat_el:
                    cat_text = (await cat_el.inner_text()).strip()
                    if cat_text:
                        base_lead.industry = cat_text
                        base_lead.signals["play_store_category"] = cat_text

                # Content rating
                content_rating_el = await page.query_selector(
                    '[class*="KmO8jd"], '
                    '[itemprop="contentRating"]'
                )
                if content_rating_el:
                    cr_text = (await content_rating_el.inner_text()).strip()
                    if cr_text:
                        base_lead.signals["play_store_content_rating"] = (
                            cr_text
                        )

                # Developer contact info section
                # Play Store often shows developer email and website
                contact_section = await page.query_selector_all(
                    '[class*="xFVDSb"], '
                    '[class*="pZ8Djf"], '
                    'div[class*="developer-info"] a'
                )
                for contact_el in contact_section:
                    text = (await contact_el.inner_text()).strip()
                    href = await contact_el.get_attribute("href") or ""

                    # Developer website
                    if href and "play.google.com" not in href and "mailto:" not in href:
                        if not base_lead.company_domain:
                            base_lead.company_domain = href

                    # Developer email
                    if "mailto:" in href:
                        email = href.replace("mailto:", "").strip()
                        if email and "@" in email:
                            base_lead.email = email

                    # Check text content for email pattern
                    email_match = re.search(
                        r"[\w.+-]+@[\w-]+\.[\w.]+", text
                    )
                    if email_match and not base_lead.email:
                        base_lead.email = email_match.group(0)

                # Developer address
                addr_el = await page.query_selector(
                    '[class*="benkaib"], '
                    'div:has-text("Address") + div'
                )
                if addr_el:
                    addr_text = (await addr_el.inner_text()).strip()
                    if addr_text and len(addr_text) < 200:
                        base_lead.location = addr_text

                # Last updated date
                updated_el = await page.query_selector(
                    '[class*="xg1aie"], '
                    'div:has-text("Updated on")'
                )
                if updated_el:
                    updated_text = (await updated_el.inner_text()).strip()
                    date_match = re.search(
                        r"(\w+ \d{1,2}, \d{4}|\d{4}-\d{2}-\d{2})",
                        updated_text,
                    )
                    if date_match:
                        base_lead.signals["play_store_last_updated"] = (
                            date_match.group(1)
                        )

                # Rating details
                rating_el = await page.query_selector(
                    '[class*="jILTFe"], '
                    '[itemprop="starRating"]'
                )
                if rating_el:
                    rating_text = (await rating_el.inner_text()).strip()
                    rating_match = re.search(r"(\d+\.?\d*)", rating_text)
                    if rating_match:
                        base_lead.signals["play_store_rating"] = float(
                            rating_match.group(1)
                        )

                # Review count
                review_count_el = await page.query_selector(
                    '[class*="EymY4b"], '
                    '[class*="g1rdde"]'
                )
                if review_count_el:
                    count_text = (await review_count_el.inner_text()).strip()
                    count_match = re.search(r"([\d,.]+[KkMm]?)", count_text)
                    if count_match:
                        base_lead.signals["play_store_review_count"] = (
                            count_match.group(1)
                        )

                base_lead.set_scraped_now()
                return base_lead

        except Exception as e:
            logger.debug(f"Play Store page scrape failed for {url}: {e}")
            return None
