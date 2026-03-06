"""Fiverr public seller profile scraper — finds freelancers via browser.

Uses Playwright to search Fiverr's public seller directory and extract
seller profiles including name, title, level, rating, reviews,
languages, and skills.

Fiverr uses JS-heavy rendering, so browser-based access is required.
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

FIVERR_BASE = "https://www.fiverr.com"


class FiverrPublicScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "fiverr_public"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.FREELANCE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (3, 60.0)  # Conservative — Fiverr blocks aggressively

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        for query in ctx.keywords[:5]:
            await limiter.wait()
            async for lead in self._search_sellers(query, limiter):
                yield lead

    async def _search_sellers(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search Fiverr for public seller gig listings."""
        search_url = f"{FIVERR_BASE}/search/gigs?query={quote_plus(query)}"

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
                        "just a moment",
                    ]
                ):
                    logger.warning("Fiverr bot detection triggered")
                    return

                # Gig cards (each contains seller info)
                gig_cards = await page.query_selector_all(
                    'div[class*="gig-card-layout"], '
                    'div[class*="GigCard"], '
                    'div[class*="gig-wrapper"], '
                    'div[data-testid="gig-card"]'
                )

                # Broader fallback
                if not gig_cards:
                    gig_cards = await page.query_selector_all(
                        'div[class*="listing-card"], '
                        'article[class*="gig"], '
                        'div[class*="basic-gig-card"]'
                    )

                seen_sellers: set[str] = set()

                for card in gig_cards[:25]:
                    try:
                        lead = await self._parse_gig_card(card, query, seen_sellers)
                        if lead:
                            yield lead
                    except Exception as e:
                        logger.debug(f"Failed to parse Fiverr gig card: {e}")

        except Exception as e:
            logger.warning(f"Fiverr search failed for '{query}': {e}")

    async def _parse_gig_card(
        self, card, query: str, seen_sellers: set[str]
    ) -> Lead | None:
        """Parse a single Fiverr gig card to extract seller info."""
        # Seller name / username
        seller_el = await card.query_selector(
            'a[class*="seller-name"], '
            'a[data-testid="seller-name"], '
            'span[class*="seller-name"], '
            'a[href*="/sellers/"], '
            'a[class*="username"]'
        )
        if not seller_el:
            seller_el = await card.query_selector(
                'div[class*="seller-info"] a, '
                'div[class*="SellerInfo"] a'
            )
        if not seller_el:
            return None

        seller_name = (await seller_el.inner_text()).strip()
        seller_href = await seller_el.get_attribute("href") or ""

        if not seller_name or len(seller_name) < 2:
            return None

        seller_key = seller_name.lower()
        if seller_key in seen_sellers:
            return None
        seen_sellers.add(seller_key)

        profile_url = ""
        if seller_href:
            profile_url = (
                f"{FIVERR_BASE}{seller_href}"
                if seller_href.startswith("/")
                else seller_href
            )

        # Seller level (e.g., "Level 2 Seller", "Top Rated Seller")
        level = ""
        level_el = await card.query_selector(
            'span[class*="seller-level"], '
            'span[class*="level-badge"], '
            'span[data-testid="seller-level"], '
            'div[class*="SellerLevel"]'
        )
        if level_el:
            level = (await level_el.inner_text()).strip()

        # Gig title (used as a proxy for specialization)
        gig_title = ""
        title_el = await card.query_selector(
            'a[class*="gig-title"], '
            'h3[class*="gig-title"], '
            'p[class*="gig-title"], '
            'a[data-testid="gig-title"], '
            'span[class*="GigTitle"]'
        )
        if title_el:
            gig_title = (await title_el.inner_text()).strip()[:200]

        # Rating
        rating = ""
        rating_el = await card.query_selector(
            'span[class*="rating-score"], '
            'span[data-testid="rating-score"], '
            'b[class*="rating"]'
        )
        if rating_el:
            rating_text = (await rating_el.inner_text()).strip()
            rating_match = re.search(r"([\d.]+)", rating_text)
            if rating_match:
                rating = rating_match.group(1)

        # Review count
        review_count = ""
        review_el = await card.query_selector(
            'span[class*="rating-count"], '
            'span[data-testid="rating-count"], '
            'span[class*="reviews-count"]'
        )
        if review_el:
            review_text = (await review_el.inner_text()).strip()
            # Extract number: "(1.2k)" -> "1200", "(500)" -> "500"
            review_clean = review_text.replace("(", "").replace(")", "")
            if "k" in review_clean.lower():
                k_match = re.search(r"([\d.]+)k", review_clean, re.I)
                if k_match:
                    review_count = str(int(float(k_match.group(1)) * 1000))
            else:
                num_match = re.search(r"(\d+)", review_clean)
                if num_match:
                    review_count = num_match.group(1)

        # Starting price
        price = ""
        price_el = await card.query_selector(
            'span[class*="price"], '
            'a[class*="price"], '
            'span[data-testid="gig-price"], '
            'span[class*="Price"]'
        )
        if price_el:
            price_text = (await price_el.inner_text()).strip()
            price_match = re.search(r"\$?([\d,.]+)", price_text)
            if price_match:
                price = price_match.group(1)

        # Location from seller info
        location = ""
        loc_el = await card.query_selector(
            'span[class*="seller-country"], '
            'span[class*="country"], '
            'div[class*="SellerCountry"]'
        )
        if loc_el:
            location = (await loc_el.inner_text()).strip()

        lead = Lead(
            full_name=seller_name,
            title=gig_title or "Freelancer",
            location=location,
            source_platforms=["fiverr"],
            tags=["freelancer"],
        )

        # Since Fiverr uses usernames, keep full_name as display name
        parts = seller_name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        if location:
            lead.country = location

        # Profile link
        if profile_url:
            username = ""
            un_match = re.search(r"/([^/?]+)\s*$", profile_url.rstrip("/"))
            if un_match:
                username = un_match.group(1)
            lead.add_profile("fiverr", profile_url, username)

        # Signals
        if rating:
            lead.signals["rating"] = float(rating)
        if review_count:
            lead.signals["review_count"] = int(review_count)
        if price:
            lead.signals["starting_price_usd"] = price
        if level:
            lead.signals["seller_level"] = level
        if gig_title:
            lead.signals["gig_title"] = gig_title

        # Tags based on level
        if level:
            level_lower = level.lower()
            if "top rated" in level_lower:
                lead.tags.append("top-rated-seller")
            elif "level 2" in level_lower:
                lead.tags.append("level-2-seller")
            elif "level 1" in level_lower:
                lead.tags.append("level-1-seller")

        # Tags based on metrics
        try:
            if rating and float(rating) >= 4.8:
                lead.tags.append("top-rated")
            if review_count and int(review_count) >= 100:
                lead.tags.append("highly-reviewed")
            if review_count and int(review_count) >= 1000:
                lead.tags.append("mega-seller")
        except ValueError:
            pass

        lead.set_scraped_now()
        return lead
