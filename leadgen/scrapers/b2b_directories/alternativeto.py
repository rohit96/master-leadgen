"""AlternativeTo scraper — finds software products and developer/company info.

Uses Playwright to search AlternativeTo.net for software listings, then
extracts product names, developer companies, platform tags, and linked profiles.
AlternativeTo uses JS rendering for search results and product pages.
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

ALTERNATIVETO_BASE = "https://alternativeto.net"


class AlternativeToScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "alternativeto"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.B2B_DIRECTORY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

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
        """Search AlternativeTo for software matching the query."""
        search_url = (
            f"{ALTERNATIVETO_BASE}/browse/search/?q={quote_plus(query)}"
        )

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
                    logger.warning("AlternativeTo CAPTCHA detected, skipping")
                    return

                # Extract app listing items
                app_cards = await page.query_selector_all(
                    '[class*="app-listing"], '
                    '[class*="app-card"], '
                    '[class*="search-result"], '
                    '[data-testid*="app"], '
                    'article'
                )

                if not app_cards:
                    # Fallback: look for links to /software/ paths
                    app_cards = await page.query_selector_all(
                        'a[href*="/software/"]'
                    )

                for card in app_cards[:20]:
                    try:
                        lead = await self._parse_app_card(card, seen)
                        if lead:
                            yield lead
                    except Exception:
                        continue

        except Exception as e:
            logger.warning(f"AlternativeTo search failed for '{query}': {e}")

    async def _parse_app_card(
        self, card, seen: set[str]
    ) -> Lead | None:
        """Parse an AlternativeTo app listing into a Lead."""
        # App / product name
        name_el = await card.query_selector(
            'h2, h3, h4, '
            '[class*="app-name"], '
            '[class*="title"], '
            'a[class*="name"]'
        )
        app_name = ""
        if name_el:
            app_name = (await name_el.inner_text()).strip()
        else:
            app_name = (await card.inner_text()).strip()
            app_name = app_name.split("\n")[0].strip()

        if not app_name or len(app_name) < 2 or len(app_name) > 80:
            return None

        # De-dup
        slug = re.sub(r"[^a-z0-9]", "", app_name.lower())
        if slug in seen or not slug:
            return None
        seen.add(slug)

        # App URL
        link_el = await card.query_selector(
            'a[href*="/software/"]'
        )
        app_url = ""
        if link_el:
            href = await link_el.get_attribute("href") or ""
            if href:
                app_url = (
                    href
                    if href.startswith("http")
                    else f"{ALTERNATIVETO_BASE}{href}"
                )

        # Description
        desc_el = await card.query_selector(
            '[class*="description"], '
            '[class*="tagline"], '
            '[class*="summary"], '
            'p'
        )
        description = ""
        if desc_el:
            description = (await desc_el.inner_text()).strip()[:500]

        # Platform tags (Web, Windows, Mac, Linux, etc.)
        tag_els = await card.query_selector_all(
            '[class*="platform"], '
            '[class*="tag"], '
            '[class*="badge"]'
        )
        platforms: list[str] = []
        for tag_el in tag_els[:10]:
            tag_text = (await tag_el.inner_text()).strip()
            if tag_text and len(tag_text) < 30:
                platforms.append(tag_text)

        # Likes / upvotes
        like_el = await card.query_selector(
            '[class*="like"], '
            '[class*="upvote"], '
            '[class*="vote-count"]'
        )
        likes = ""
        if like_el:
            like_text = (await like_el.inner_text()).strip()
            like_match = re.search(r"(\d[\d,]*)", like_text)
            if like_match:
                likes = like_match.group(1).replace(",", "")

        # Developer / company name
        dev_el = await card.query_selector(
            '[class*="developer"], '
            '[class*="by"], '
            '[class*="company"]'
        )
        developer = ""
        if dev_el:
            developer = (await dev_el.inner_text()).strip()
            developer = re.sub(r"^by\s+", "", developer, flags=re.IGNORECASE)

        # Pricing model
        pricing_el = await card.query_selector(
            '[class*="pricing"], [class*="price"], [class*="cost"]'
        )
        pricing = ""
        if pricing_el:
            pricing = (await pricing_el.inner_text()).strip()

        lead = Lead(
            full_name=app_name,
            company_name=developer or app_name,
            bio=description,
            lead_type=LeadType.COMPANY,
            source_platforms=["alternativeto"],
            tags=["software"],
        )

        if app_url:
            lead.add_profile("alternativeto", app_url)

        if platforms:
            lead.signals["alternativeto_platforms"] = platforms
        if likes:
            lead.signals["alternativeto_likes"] = int(likes)
        if pricing:
            lead.signals["alternativeto_pricing"] = pricing

        # Visit product page for enrichment
        if app_url:
            enriched = await self._scrape_app_page(app_url, lead)
            if enriched:
                return enriched

        lead.set_scraped_now()
        return lead

    async def _scrape_app_page(
        self, url: str, base_lead: Lead
    ) -> Lead | None:
        """Visit an AlternativeTo app page and extract detailed info."""
        try:
            async with get_page() as page:
                await page.goto(
                    url, wait_until="domcontentloaded", timeout=15000
                )
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    return None

                # Official website
                website_el = await page.query_selector(
                    'a[class*="official"], '
                    'a[class*="website"], '
                    'a[rel="nofollow noopener"][target="_blank"]'
                )
                if website_el:
                    website = await website_el.get_attribute("href") or ""
                    if website and "alternativeto.net" not in website:
                        base_lead.company_domain = website

                # Full description
                desc_el = await page.query_selector(
                    '[class*="full-description"], '
                    '[class*="about"], '
                    '[class*="app-description"]'
                )
                if desc_el:
                    desc_text = (await desc_el.inner_text()).strip()
                    if desc_text and len(desc_text) > len(base_lead.bio):
                        base_lead.bio = desc_text[:500]

                # Developer / company info
                dev_section = await page.query_selector(
                    '[class*="developer"], '
                    '[class*="author"], '
                    '[class*="maker"]'
                )
                if dev_section:
                    dev_text = (await dev_section.inner_text()).strip()
                    if dev_text:
                        base_lead.signals["alternativeto_developer"] = (
                            dev_text[:200]
                        )
                        # Update company name if we got better info
                        dev_name = dev_text.split("\n")[0].strip()
                        if dev_name and len(dev_name) < 80:
                            base_lead.company_name = dev_name

                # Number of alternatives
                alt_count_el = await page.query_selector(
                    '[class*="alternatives-count"], '
                    '[class*="alt-count"]'
                )
                if alt_count_el:
                    alt_text = (await alt_count_el.inner_text()).strip()
                    alt_match = re.search(r"(\d+)", alt_text)
                    if alt_match:
                        base_lead.signals["alternativeto_alt_count"] = int(
                            alt_match.group(1)
                        )

                # License type
                license_el = await page.query_selector(
                    '[class*="license"], [class*="licence"]'
                )
                if license_el:
                    license_text = (await license_el.inner_text()).strip()
                    base_lead.signals["alternativeto_license"] = license_text

                # Social / external links
                ext_links = await page.query_selector_all(
                    'a[href*="twitter.com"], '
                    'a[href*="x.com"], '
                    'a[href*="github.com"], '
                    'a[href*="linkedin.com"]'
                )
                for ext in ext_links:
                    ext_url = await ext.get_attribute("href") or ""
                    if "github.com" in ext_url:
                        base_lead.add_profile("github", ext_url)
                    elif "linkedin.com" in ext_url:
                        base_lead.add_profile("linkedin", ext_url)
                    elif "twitter.com" in ext_url or "x.com" in ext_url:
                        base_lead.add_profile("twitter", ext_url)

                base_lead.set_scraped_now()
                return base_lead

        except Exception as e:
            logger.debug(
                f"AlternativeTo app page scrape failed for {url}: {e}"
            )
            return None
