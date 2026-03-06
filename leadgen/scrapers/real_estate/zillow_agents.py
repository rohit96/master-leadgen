"""Zillow agent directory scraper — finds real estate agents via browser.

Uses Playwright to search Zillow's public agent directory and extract
agent profiles including name, brokerage, specialties, active listings,
sales count, and contact information.

Zillow uses JS-heavy rendering, so browser-based access is required.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

ZILLOW_BASE = "https://www.zillow.com"


class ZillowAgentsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "zillow_agents"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.REAL_ESTATE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (3, 60.0)  # Conservative — Zillow is aggressive with blocking

    def supports_context(self, ctx: SearchContext) -> bool:
        return "real_estate" in ctx.target_industries or any(
            kw in " ".join(ctx.keywords).lower()
            for kw in ["agent", "realtor", "real estate", "broker", "property"]
        ) or bool(ctx.locations)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        # Use locations as primary search terms for agent directories
        queries: list[str] = []
        for loc in ctx.locations:
            queries.append(loc)
        for kw in ctx.keywords:
            if kw not in queries:
                queries.append(kw)

        if not queries:
            queries = ["New York", "Los Angeles", "Chicago"]

        for query in queries[:5]:
            await limiter.wait()
            async for lead in self._search_agents(query, limiter):
                yield lead

    async def _search_agents(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search Zillow agent directory for a location."""
        # Zillow agent directory URL pattern: /professionals/real-estate-agent-reviews/{location}/
        location_slug = query.lower().replace(" ", "-").replace(",", "")
        search_url = f"{ZILLOW_BASE}/professionals/real-estate-agent-reviews/{quote_plus(location_slug)}/"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(4)

                html = await page.content()

                # Check for bot detection
                if any(
                    marker in html.lower()
                    for marker in [
                        "captcha", "access denied", "blocked",
                        "unusual activity", "verify you are human",
                    ]
                ):
                    logger.warning("Zillow bot detection triggered")
                    return

                # Agent profile cards
                agent_cards = await page.query_selector_all(
                    'div[class*="StyledAgentCard"], '
                    'div[class*="agent-card"], '
                    'div[data-test="agent-card"], '
                    'article[class*="agent"], '
                    'div[class*="AgentFinder"]'
                )

                # Broader fallback
                if not agent_cards:
                    agent_cards = await page.query_selector_all(
                        'div[class*="professional-card"], '
                        'li[class*="agent-info"], '
                        'div[class*="agent-result"]'
                    )

                seen_names: set[str] = set()

                for card in agent_cards[:25]:
                    try:
                        lead = await self._parse_agent_card(card, query, seen_names)
                        if lead:
                            yield lead
                    except Exception as e:
                        logger.debug(f"Failed to parse Zillow agent card: {e}")

        except Exception as e:
            logger.warning(f"Zillow agent search failed for '{query}': {e}")

    async def _parse_agent_card(
        self, card, location_query: str, seen_names: set[str]
    ) -> Lead | None:
        """Parse a single Zillow agent card."""
        # Agent name
        name_el = await card.query_selector(
            'a[class*="agent-name"], '
            'a[data-test="agent-name"], '
            'h2[class*="name"] a, '
            'span[class*="AgentName"], '
            'a[href*="/profile/"]'
        )
        if not name_el:
            name_el = await card.query_selector("a h2, h2 a, h3 a")
        if not name_el:
            return None

        name = (await name_el.inner_text()).strip()
        profile_href = await name_el.get_attribute("href") or ""

        if not name or len(name) < 2 or name.lower() in seen_names:
            return None
        seen_names.add(name.lower())

        profile_url = ""
        if profile_href:
            profile_url = (
                f"{ZILLOW_BASE}{profile_href}"
                if profile_href.startswith("/")
                else profile_href
            )

        # Brokerage / company
        brokerage = ""
        brokerage_el = await card.query_selector(
            'span[class*="brokerage"], '
            'div[class*="brokerage"], '
            'span[data-test="brokerage-name"], '
            'p[class*="company"], '
            'span[class*="AgentBrokerage"]'
        )
        if brokerage_el:
            brokerage = (await brokerage_el.inner_text()).strip()

        # Phone number
        phone = ""
        phone_el = await card.query_selector(
            'a[href^="tel:"], '
            'span[class*="phone"], '
            'span[data-test="phone"]'
        )
        if phone_el:
            phone_text = (await phone_el.inner_text()).strip()
            phone_match = re.search(r"[\d()\-.\s+]{7,}", phone_text)
            if phone_match:
                phone = phone_match.group(0).strip()

        # Rating / reviews
        rating = ""
        rating_el = await card.query_selector(
            'span[class*="rating"], '
            'span[data-test="agent-rating"], '
            'div[class*="stars"]'
        )
        if rating_el:
            rating_text = (await rating_el.inner_text()).strip()
            rating_match = re.search(r"([\d.]+)", rating_text)
            if rating_match:
                rating = rating_match.group(1)

        review_count = ""
        review_el = await card.query_selector(
            'span[class*="review-count"], '
            'span[data-test="review-count"], '
            'a[class*="reviews"]'
        )
        if review_el:
            review_text = (await review_el.inner_text()).strip()
            review_match = re.search(r"(\d+)", review_text)
            if review_match:
                review_count = review_match.group(1)

        # Sales count / active listings
        sales_count = ""
        sales_el = await card.query_selector(
            'span[class*="sales"], '
            'div[class*="past-sales"], '
            'span[data-test="sales-count"]'
        )
        if sales_el:
            sales_text = (await sales_el.inner_text()).strip()
            sales_match = re.search(r"(\d+)", sales_text)
            if sales_match:
                sales_count = sales_match.group(1)

        active_listings = ""
        listings_el = await card.query_selector(
            'span[class*="listings"], '
            'div[class*="active-listings"], '
            'span[data-test="listings-count"]'
        )
        if listings_el:
            listings_text = (await listings_el.inner_text()).strip()
            listings_match = re.search(r"(\d+)", listings_text)
            if listings_match:
                active_listings = listings_match.group(1)

        # Specialties
        specialties: list[str] = []
        spec_els = await card.query_selector_all(
            'span[class*="specialty"], '
            'div[class*="specialty"] span, '
            'span[class*="badge"]'
        )
        for spec_el in spec_els[:10]:
            spec = (await spec_el.inner_text()).strip()
            if spec and spec not in specialties:
                specialties.append(spec)

        lead = Lead(
            full_name=name,
            title="Real Estate Agent",
            company_name=brokerage,
            phone=phone,
            location=location_query,
            industry="real estate",
            source_platforms=["zillow"],
            tags=["real-estate", "agent"],
        )

        # Parse name parts
        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Parse location
        loc_parts = [p.strip() for p in location_query.split(",")]
        if len(loc_parts) >= 2:
            lead.city = loc_parts[0]
            lead.state = loc_parts[-1]
        elif len(loc_parts) == 1:
            lead.city = loc_parts[0]

        # Profile link
        if profile_url:
            lead.add_profile("zillow", profile_url)

        # Signals
        if rating:
            lead.signals["rating"] = float(rating)
        if review_count:
            lead.signals["review_count"] = int(review_count)
        if sales_count:
            lead.signals["sales_count"] = int(sales_count)
        if active_listings:
            lead.signals["active_listings"] = int(active_listings)
        if specialties:
            lead.signals["specialties"] = "; ".join(specialties)

        # Tags based on metrics
        try:
            if review_count and int(review_count) >= 50:
                lead.tags.append("highly-reviewed")
            if rating and float(rating) >= 4.5:
                lead.tags.append("top-rated")
            if sales_count and int(sales_count) >= 100:
                lead.tags.append("high-volume")
        except ValueError:
            pass

        lead.set_scraped_now()
        return lead
