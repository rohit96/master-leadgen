"""Dribbble scraper — finds designers via public user search.

Uses Playwright to search Dribbble's user search page and extract
designer profiles including name, location, bio, and portfolio URL.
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

DRIBBBLE_BASE = "https://dribbble.com"


class DribbbleScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "dribbble"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.CREATIVE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (6, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        queries = list(ctx.keywords)
        for company in ctx.company_names:
            if company not in queries:
                queries.append(company)

        for query in queries[:10]:
            await limiter.wait()
            async for lead in self._search_users(query, limiter):
                yield lead

    async def _search_users(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search Dribbble for users matching the query."""
        search_url = f"{DRIBBBLE_BASE}/search/users?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(3)

                html = await page.content()

                if "captcha" in html.lower() or "access denied" in html.lower():
                    logger.warning("Dribbble access issue detected")
                    return

                # User result cards
                user_cards = await page.query_selector_all(
                    'li[class*="user-"], '
                    'div[class*="results-pane"] li, '
                    'ul[class*="users"] li'
                )

                # Broader fallback
                if not user_cards:
                    user_cards = await page.query_selector_all(
                        'div[id="search-results"] li, '
                        'div[class*="search-results"] li'
                    )

                seen_usernames: set[str] = set()

                for card in user_cards[:25]:
                    try:
                        lead = await self._parse_user_card(card, query, seen_usernames)
                        if lead:
                            yield lead
                    except Exception as e:
                        logger.debug(f"Failed to parse Dribbble user card: {e}")

                # If card-based parsing yielded nothing, try a broader approach
                if not user_cards:
                    async for lead in self._parse_from_html(html, query):
                        yield lead

        except Exception as e:
            logger.warning(f"Dribbble search failed for '{query}': {e}")

    async def _parse_user_card(
        self, card, query: str, seen_usernames: set[str]
    ) -> Lead | None:
        """Parse a single Dribbble user card."""
        # Find profile link
        link_el = await card.query_selector(
            'a[href*="/"][class*="name"], '
            'a[class*="display-name"], '
            'h3 a, h2 a, a.user-name'
        )
        if not link_el:
            link_el = await card.query_selector("a")
        if not link_el:
            return None

        name = (await link_el.inner_text()).strip()
        href = await link_el.get_attribute("href") or ""

        if not name or len(name) < 2:
            return None

        # Extract username from URL
        username = ""
        if href:
            un_match = re.search(r"dribbble\.com/([a-zA-Z0-9_-]+)", href)
            if un_match:
                username = un_match.group(1)
            elif href.startswith("/"):
                # Relative URL
                parts = href.strip("/").split("/")
                if parts and parts[0] not in ("search", "shots", "tags", "designers"):
                    username = parts[0]

        if username and username in seen_usernames:
            return None
        if username:
            seen_usernames.add(username)

        profile_url = ""
        if username:
            profile_url = f"{DRIBBBLE_BASE}/{username}"
        elif href:
            profile_url = f"{DRIBBBLE_BASE}{href}" if href.startswith("/") else href

        # Location
        location = ""
        loc_el = await card.query_selector(
            'span[class*="location"], '
            'span[class*="locale"], '
            'p[class*="location"]'
        )
        if loc_el:
            location = (await loc_el.inner_text()).strip()

        # Bio / tagline
        bio = ""
        bio_el = await card.query_selector(
            'p[class*="bio"], '
            'span[class*="tagline"], '
            'p[class*="description"]'
        )
        if bio_el:
            bio = (await bio_el.inner_text()).strip()

        # Shots/followers count
        shots_count = 0
        followers_count = 0
        stat_els = await card.query_selector_all(
            'span[class*="stat"], span[class*="count"]'
        )
        for stat_el in stat_els:
            stat_text = (await stat_el.inner_text()).strip().lower()
            num_match = re.search(r"([\d,]+)", stat_text.replace(",", ""))
            if num_match:
                num = int(num_match.group(1))
                if "shot" in stat_text:
                    shots_count = num
                elif "follower" in stat_text:
                    followers_count = num

        # Check for "Available for hire" badge
        available_for_hire = False
        hire_el = await card.query_selector(
            'span[class*="hire"], '
            'span[class*="available"], '
            'div[class*="badge"]'
        )
        if hire_el:
            hire_text = (await hire_el.inner_text()).strip().lower()
            if "hire" in hire_text or "available" in hire_text:
                available_for_hire = True

        lead = Lead(
            full_name=name,
            title="Designer",
            location=location,
            bio=bio[:500] if bio else "",
            source_platforms=["dribbble"],
            tags=["creative", "designer"],
        )

        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        if profile_url:
            lead.add_profile("dribbble", profile_url, username)

        lead.signals["dribbble_shots"] = shots_count
        lead.signals["dribbble_followers"] = followers_count

        if available_for_hire:
            lead.tags.append("available-for-hire")
            lead.signals["available_for_hire"] = True

        # Try to identify specialization from bio
        if bio:
            bio_lower = bio.lower()
            specializations = [
                ("ui/ux", ["ui", "ux", "user interface", "user experience"]),
                ("branding", ["brand", "branding", "identity"]),
                ("illustration", ["illustrat", "drawing"]),
                ("motion", ["motion", "animation", "animate"]),
                ("product-design", ["product design"]),
                ("web-design", ["web design", "website"]),
                ("mobile-design", ["mobile", "app design", "ios", "android"]),
            ]
            for tag, keywords in specializations:
                if any(kw in bio_lower for kw in keywords):
                    lead.tags.append(tag)

        lead.set_scraped_now()
        return lead

    async def _parse_from_html(self, html: str, query: str) -> AsyncIterator[Lead]:
        """Fallback: parse user data from raw HTML using BeautifulSoup."""
        try:
            from bs4 import BeautifulSoup

            soup = BeautifulSoup(html, "lxml")

            # Look for user profile links
            profile_links = soup.find_all(
                "a", href=re.compile(r"^https?://dribbble\.com/[a-zA-Z0-9_-]+$")
            )

            seen: set[str] = set()
            for link in profile_links[:20]:
                href = link.get("href", "")
                text = link.get_text(strip=True)
                if not text or len(text) < 2 or text in seen:
                    continue
                # Skip non-name text
                if text.lower() in ("dribbble", "search", "sign up", "log in"):
                    continue
                seen.add(text)

                username_match = re.search(r"dribbble\.com/([a-zA-Z0-9_-]+)", href)
                username = username_match.group(1) if username_match else ""

                lead = Lead(
                    full_name=text,
                    title="Designer",
                    source_platforms=["dribbble"],
                    tags=["creative", "designer"],
                )

                parts = text.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                lead.add_profile("dribbble", href, username)
                lead.set_scraped_now()
                yield lead

        except ImportError:
            logger.debug("BeautifulSoup not available for Dribbble HTML fallback")
        except Exception as e:
            logger.debug(f"Dribbble HTML fallback failed: {e}")
