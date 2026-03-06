"""SaaSHub scraper — finds SaaS products, founders, and company info.

Uses Playwright to search SaaSHub.com for SaaS product listings, then
extracts product names, founder details, pricing tiers, and alternatives.
SaaSHub renders product data via JS, so browser strategy is required.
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

SAASHUB_BASE = "https://www.saashub.com"


class SaasHubScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "saashub"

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
            async for lead in self._search_products(query, seen_slugs):
                yield lead

    async def _search_products(
        self, query: str, seen: set[str]
    ) -> AsyncIterator[Lead]:
        """Search SaaSHub for products matching the query."""
        search_url = f"{SAASHUB_BASE}/search?q={quote_plus(query)}"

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
                    logger.warning("SaaSHub CAPTCHA detected, skipping")
                    return

                # Extract product cards from search results
                product_cards = await page.query_selector_all(
                    '[class*="search-result"], '
                    '[class*="product-card"], '
                    '[class*="service-card"], '
                    'div[class*="card"]'
                )

                if not product_cards:
                    product_cards = await page.query_selector_all(
                        'a[href^="/"]'
                    )
                    # Filter to likely product links
                    filtered = []
                    for card in product_cards:
                        href = await card.get_attribute("href") or ""
                        # SaaSHub product URLs are typically /product-name
                        if (
                            href
                            and not href.startswith("/search")
                            and not href.startswith("/categories")
                            and not href.startswith("/alternatives")
                            and href.count("/") == 1
                            and len(href) > 2
                        ):
                            filtered.append(card)
                    product_cards = filtered

                for card in product_cards[:20]:
                    try:
                        lead = await self._parse_product_card(card, seen)
                        if lead:
                            yield lead
                    except Exception:
                        continue

        except Exception as e:
            logger.warning(f"SaaSHub search failed for '{query}': {e}")

    async def _parse_product_card(
        self, card, seen: set[str]
    ) -> Lead | None:
        """Parse a SaaSHub product card into a Lead."""
        # Product name
        name_el = await card.query_selector(
            'h2, h3, h4, '
            '[class*="name"], '
            '[class*="title"]'
        )
        product_name = ""
        if name_el:
            product_name = (await name_el.inner_text()).strip()
        else:
            product_name = (await card.inner_text()).strip()
            product_name = product_name.split("\n")[0].strip()

        if not product_name or len(product_name) < 2 or len(product_name) > 80:
            return None

        # De-dup
        slug = re.sub(r"[^a-z0-9]", "", product_name.lower())
        if slug in seen or not slug:
            return None
        seen.add(slug)

        # Product URL
        link_el = await card.query_selector("a[href]")
        product_url = ""
        if link_el:
            href = await link_el.get_attribute("href") or ""
            if href:
                product_url = (
                    href if href.startswith("http") else f"{SAASHUB_BASE}{href}"
                )

        # Description
        desc_el = await card.query_selector(
            '[class*="description"], '
            '[class*="tagline"], '
            'p'
        )
        description = ""
        if desc_el:
            description = (await desc_el.inner_text()).strip()[:500]

        # Category tags
        tag_els = await card.query_selector_all(
            '[class*="tag"], [class*="category"], [class*="badge"]'
        )
        categories: list[str] = []
        for tag_el in tag_els[:5]:
            tag_text = (await tag_el.inner_text()).strip()
            if tag_text and len(tag_text) < 50:
                categories.append(tag_text)

        # Upvote / popularity count
        vote_el = await card.query_selector(
            '[class*="upvote"], [class*="vote"], [class*="score"]'
        )
        upvotes = ""
        if vote_el:
            vote_text = (await vote_el.inner_text()).strip()
            vote_match = re.search(r"(\d[\d,]*)", vote_text)
            if vote_match:
                upvotes = vote_match.group(1).replace(",", "")

        lead = Lead(
            full_name=product_name,
            company_name=product_name,
            bio=description,
            lead_type=LeadType.COMPANY,
            industry=", ".join(categories[:3]) if categories else "",
            source_platforms=["saashub"],
            tags=["saas", "b2b-software"],
        )

        if product_url:
            lead.add_profile("saashub", product_url)

        if categories:
            lead.signals["saashub_categories"] = categories
        if upvotes:
            lead.signals["saashub_upvotes"] = int(upvotes)

        # Visit product page for enrichment
        if product_url:
            enriched = await self._scrape_product_page(product_url, lead)
            if enriched:
                return enriched

        lead.set_scraped_now()
        return lead

    async def _scrape_product_page(
        self, url: str, base_lead: Lead
    ) -> Lead | None:
        """Visit a SaaSHub product page and extract detailed info."""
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
                    'a[rel="nofollow noopener"][target="_blank"], '
                    'a[href*="utm_source"]'
                )
                if website_el:
                    website = await website_el.get_attribute("href") or ""
                    if website and "saashub.com" not in website:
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

                # Founder / maker info
                founder_el = await page.query_selector(
                    '[class*="maker"], '
                    '[class*="founder"], '
                    '[class*="creator"], '
                    '[class*="team"]'
                )
                if founder_el:
                    founder_text = (await founder_el.inner_text()).strip()
                    if founder_text:
                        base_lead.signals["saashub_founder"] = founder_text[:200]

                # Pricing info
                pricing_el = await page.query_selector(
                    '[class*="pricing"], [class*="price"]'
                )
                if pricing_el:
                    pricing_text = (await pricing_el.inner_text()).strip()
                    base_lead.signals["saashub_pricing"] = pricing_text[:200]

                # Alternatives count
                alt_el = await page.query_selector(
                    '[class*="alternatives"] [class*="count"], '
                    'a[href*="/alternatives/"]'
                )
                if alt_el:
                    alt_text = (await alt_el.inner_text()).strip()
                    alt_match = re.search(r"(\d+)", alt_text)
                    if alt_match:
                        base_lead.signals["saashub_alternatives_count"] = int(
                            alt_match.group(1)
                        )

                # Social links
                social_links = await page.query_selector_all(
                    'a[href*="twitter.com"], '
                    'a[href*="x.com"], '
                    'a[href*="linkedin.com"], '
                    'a[href*="github.com"]'
                )
                for slink in social_links:
                    surl = await slink.get_attribute("href") or ""
                    if "linkedin.com" in surl:
                        base_lead.add_profile("linkedin", surl)
                    elif "twitter.com" in surl or "x.com" in surl:
                        base_lead.add_profile("twitter", surl)
                    elif "github.com" in surl:
                        base_lead.add_profile("github", surl)

                base_lead.set_scraped_now()
                return base_lead

        except Exception as e:
            logger.debug(f"SaaSHub product page scrape failed for {url}: {e}")
            return None
