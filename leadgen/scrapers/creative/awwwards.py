"""Awwwards scraper — discovers award-winning designers and agencies.

Awwwards.com showcases the best web design talent. This scraper uses
Playwright to search for profiles/agencies and extract designer info
from award entries and profile pages.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

AWWWARDS_BASE = "https://www.awwwards.com"

# Design role keywords
DESIGN_ROLES = [
    "designer", "ux designer", "ui designer", "product designer",
    "web designer", "creative director", "art director",
    "design lead", "front-end developer", "full-stack designer",
    "interaction designer", "visual designer",
]

# General role keywords for tagging
ROLE_KEYWORDS = [
    "founder", "co-founder", "cofounder", "ceo", "cto", "coo",
    "vp", "director", "head of", "chief", "president",
    "entrepreneur", "freelance", "agency",
]


class AwwwardsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "awwwards"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.CREATIVE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = list(ctx.keywords)
        for company in ctx.company_names:
            if company not in queries:
                queries.append(company)

        seen_profiles: set[str] = set()

        # Strategy 1: Search Awwwards directory
        for query in queries[:8]:
            async for lead in self._search_directory(query, ctx, seen_profiles):
                yield lead

        # Strategy 2: Browse award winners for recent nominees
        async for lead in self._browse_winners(ctx, seen_profiles):
            yield lead

    # ------------------------------------------------------------------
    # Directory search
    # ------------------------------------------------------------------

    async def _search_directory(
        self, query: str, ctx: SearchContext, seen_profiles: set[str]
    ) -> AsyncIterator[Lead]:
        """Search the Awwwards directory/search for designers matching the query."""
        search_url = f"{AWWWARDS_BASE}/websites/search/?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(
                    search_url, wait_until="domcontentloaded", timeout=25000
                )
                await asyncio.sleep(3)

                html = await page.content()
                if "captcha" in html.lower() or "access denied" in html.lower():
                    logger.warning("Awwwards access issue detected")
                    return

                # Parse site entries (each awarded site has designer/agency info)
                entries = await page.query_selector_all(
                    'li[class*="js-collectable"], '
                    'div[class*="box-item"], '
                    'article[class*="js-collectable"]'
                )

                if not entries:
                    entries = await page.query_selector_all(
                        'ul[class*="list"] li, '
                        'div[class*="grid"] article'
                    )

                for entry in entries[:20]:
                    try:
                        lead = await self._parse_entry(entry, ctx, seen_profiles)
                        if lead:
                            yield lead
                    except Exception as e:
                        logger.debug(f"Failed to parse Awwwards entry: {e}")

                # Also try the designers/agencies directory
                dir_url = f"{AWWWARDS_BASE}/agencies/?q={quote_plus(query)}"
                await page.goto(
                    dir_url, wait_until="domcontentloaded", timeout=20000
                )
                await asyncio.sleep(3)

                agency_cards = await page.query_selector_all(
                    'li[class*="directory"], '
                    'div[class*="agency-card"], '
                    'article[class*="directory"]'
                )

                if not agency_cards:
                    agency_cards = await page.query_selector_all(
                        'ul[class*="directory"] li, '
                        'div[class*="list-agencies"] li'
                    )

                for card in agency_cards[:15]:
                    try:
                        lead = await self._parse_agency_card(card, ctx, seen_profiles)
                        if lead:
                            yield lead
                    except Exception as e:
                        logger.debug(f"Failed to parse Awwwards agency card: {e}")

        except Exception as e:
            logger.warning(f"Awwwards search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Browse recent winners
    # ------------------------------------------------------------------

    async def _browse_winners(
        self, ctx: SearchContext, seen_profiles: set[str]
    ) -> AsyncIterator[Lead]:
        """Browse recent Awwwards winners to discover designers."""
        winners_url = f"{AWWWARDS_BASE}/awards/sites-of-the-day/"

        try:
            async with get_page() as page:
                await page.goto(
                    winners_url, wait_until="domcontentloaded", timeout=25000
                )
                await asyncio.sleep(3)

                entries = await page.query_selector_all(
                    'li[class*="js-collectable"], '
                    'div[class*="box-item"], '
                    'article'
                )

                for entry in entries[:15]:
                    try:
                        lead = await self._parse_entry(entry, ctx, seen_profiles)
                        if lead:
                            yield lead
                    except Exception:
                        continue

        except Exception as e:
            logger.debug(f"Awwwards winners browse failed: {e}")

    # ------------------------------------------------------------------
    # Entry parsing (awarded site)
    # ------------------------------------------------------------------

    async def _parse_entry(
        self, entry, ctx: SearchContext, seen_profiles: set[str]
    ) -> Lead | None:
        """Parse an Awwwards site entry for designer/agency info."""
        # Site title
        title = ""
        title_el = await entry.query_selector(
            'h2 a, h3 a, a[class*="title"], span[class*="title"]'
        )
        if title_el:
            title = (await title_el.inner_text()).strip()

        # Designer/agency name
        designer_name = ""
        designer_el = await entry.query_selector(
            'a[class*="author"], span[class*="author"], '
            'a[class*="designer"], div[class*="by"] a, '
            'p[class*="by"] a'
        )
        if designer_el:
            designer_name = (await designer_el.inner_text()).strip()

        # Profile link
        profile_url = ""
        if designer_el:
            href = await designer_el.get_attribute("href") or ""
            if href:
                profile_url = (
                    f"{AWWWARDS_BASE}{href}" if href.startswith("/") else href
                )

        # Award type badge
        award_type = ""
        badge_el = await entry.query_selector(
            'span[class*="badge"], span[class*="award"], '
            'div[class*="label"]'
        )
        if badge_el:
            award_type = (await badge_el.inner_text()).strip()

        if not designer_name:
            return None

        # Dedup
        dedup_key = designer_name.lower().strip()
        if dedup_key in seen_profiles:
            return None
        seen_profiles.add(dedup_key)

        lead = Lead(
            full_name=designer_name,
            title="Designer",
            source_platforms=["awwwards"],
            tags=["creative", "designer", "awwwards", "award-winner"],
        )

        parts = designer_name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        if profile_url:
            lead.add_profile("awwwards", profile_url)

        lead.signals["awwwards_site"] = title
        if award_type:
            lead.signals["award_type"] = award_type
            lead.tags.append(f"award-{award_type.lower().replace(' ', '-')}")

        # Match company from context
        combined = f"{designer_name} {title}".lower()
        for company in ctx.company_names:
            if company.lower() in combined:
                lead.company_name = company
                break

        lead.set_scraped_now()
        return lead

    # ------------------------------------------------------------------
    # Agency card parsing
    # ------------------------------------------------------------------

    async def _parse_agency_card(
        self, card, ctx: SearchContext, seen_profiles: set[str]
    ) -> Lead | None:
        """Parse an agency card from the Awwwards directory."""
        # Agency name
        name = ""
        name_el = await card.query_selector(
            'h2 a, h3 a, a[class*="name"], span[class*="name"]'
        )
        if name_el:
            name = (await name_el.inner_text()).strip()

        # Profile link
        profile_url = ""
        if name_el:
            href = await name_el.get_attribute("href") or ""
            if href:
                profile_url = (
                    f"{AWWWARDS_BASE}{href}" if href.startswith("/") else href
                )

        # Location
        location = ""
        loc_el = await card.query_selector(
            'span[class*="location"], span[class*="country"], '
            'div[class*="location"]'
        )
        if loc_el:
            location = (await loc_el.inner_text()).strip()

        # Description / tagline
        bio = ""
        bio_el = await card.query_selector(
            'p, span[class*="desc"], div[class*="tagline"]'
        )
        if bio_el:
            bio = (await bio_el.inner_text()).strip()

        # Award count
        award_count = 0
        award_el = await card.query_selector(
            'span[class*="award"], span[class*="count"]'
        )
        if award_el:
            award_text = (await award_el.inner_text()).strip()
            num_match = re.search(r"(\d+)", award_text)
            if num_match:
                award_count = int(num_match.group(1))

        if not name:
            return None

        dedup_key = name.lower().strip()
        if dedup_key in seen_profiles:
            return None
        seen_profiles.add(dedup_key)

        lead = Lead(
            full_name=name,
            title="Agency" if "agency" not in name.lower() else "",
            company_name=name,
            location=location,
            bio=bio[:500] if bio else "",
            source_platforms=["awwwards"],
            tags=["creative", "design-agency", "awwwards"],
        )

        if profile_url:
            lead.add_profile("awwwards", profile_url)

        lead.signals["awwwards_awards"] = award_count

        # Website from profile URL
        website_el = await card.query_selector(
            'a[class*="website"], a[class*="url"], '
            'a[rel="nofollow"]'
        )
        if website_el:
            website_href = await website_el.get_attribute("href") or ""
            if website_href and "awwwards.com" not in website_href:
                lead.company_domain = website_href

        # Tags from bio
        if bio:
            bio_lower = bio.lower()
            for role in ROLE_KEYWORDS:
                if role in bio_lower:
                    tag = role.replace(" ", "-")
                    if tag not in lead.tags:
                        lead.tags.append(tag)

            specializations = [
                ("branding", ["brand", "branding"]),
                ("web-development", ["web dev", "development"]),
                ("ecommerce", ["ecommerce", "e-commerce"]),
                ("mobile", ["mobile", "app"]),
                ("ux-strategy", ["ux strategy", "user experience"]),
            ]
            for tag, keywords in specializations:
                if any(kw in bio_lower for kw in keywords):
                    if tag not in lead.tags:
                        lead.tags.append(tag)

        lead.set_scraped_now()
        return lead
