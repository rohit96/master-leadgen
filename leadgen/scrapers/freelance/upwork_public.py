"""Upwork public profile scraper — finds freelancers via public search.

Uses Playwright to search Upwork's public freelancer directory and extract
profile data including name, title, location, hourly rate, and skills.

Note: Upwork aggressively blocks scraping. This scraper uses conservative
rate limits and browser-based access only.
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

UPWORK_BASE = "https://www.upwork.com"


class UpworkPublicScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "upwork_public"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.FREELANCE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (3, 60.0)  # Very conservative — Upwork is aggressive with blocking

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        for query in ctx.keywords[:5]:
            await limiter.wait()
            async for lead in self._search_profiles(query, limiter):
                yield lead

    async def _search_profiles(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search Upwork freelancer profiles."""
        search_url = f"{UPWORK_BASE}/search/profiles/?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(4)  # Upwork loads dynamically

                html = await page.content()

                # Check for bot detection
                if any(
                    marker in html.lower()
                    for marker in [
                        "captcha", "access denied", "blocked",
                        "unusual activity", "verify you are human",
                    ]
                ):
                    logger.warning("Upwork bot detection triggered")
                    return

                # Freelancer profile cards
                profile_cards = await page.query_selector_all(
                    'div[data-test="freelancer-card"], '
                    'section[data-test="search-results"] article, '
                    'div[class*="FreelancerTile"], '
                    'div[class*="profile-tile"]'
                )

                # Broader fallback
                if not profile_cards:
                    profile_cards = await page.query_selector_all(
                        'div[data-qa="tile"], '
                        'article[class*="result"], '
                        'section[class*="search-result"] > div'
                    )

                seen_names: set[str] = set()

                for card in profile_cards[:20]:
                    try:
                        lead = await self._parse_profile_card(card, query, seen_names)
                        if lead:
                            yield lead
                    except Exception as e:
                        logger.debug(f"Failed to parse Upwork profile card: {e}")

        except Exception as e:
            logger.warning(f"Upwork search failed for '{query}': {e}")

    async def _parse_profile_card(
        self, card, query: str, seen_names: set[str]
    ) -> Lead | None:
        """Parse a single Upwork freelancer profile card."""
        # Name
        name_el = await card.query_selector(
            'a[data-test="freelancer-name"], '
            'a[class*="identity-name"], '
            'h4[class*="name"] a, '
            'span[class*="identity"] a, '
            'a[data-qa="tile_name"]'
        )
        if not name_el:
            name_el = await card.query_selector("h4 a, h3 a")
        if not name_el:
            return None

        name = (await name_el.inner_text()).strip()
        profile_href = await name_el.get_attribute("href") or ""

        if not name or len(name) < 2 or name in seen_names:
            return None
        seen_names.add(name)

        profile_url = ""
        if profile_href:
            profile_url = (
                f"{UPWORK_BASE}{profile_href}"
                if profile_href.startswith("/")
                else profile_href
            )

        # Title / headline
        title = ""
        title_el = await card.query_selector(
            'p[data-test="freelancer-title"], '
            'h4[class*="title"]:not(:has(a)), '
            'span[data-test="job-title"], '
            'p[class*="title"], '
            'div[data-qa="tile_title"]'
        )
        if title_el:
            title = (await title_el.inner_text()).strip()[:200]

        # Location
        location = ""
        loc_el = await card.query_selector(
            'span[data-test="freelancer-location"], '
            'span[class*="location"], '
            'div[data-qa="tile_location"]'
        )
        if loc_el:
            location = (await loc_el.inner_text()).strip()

        # Hourly rate
        hourly_rate = ""
        rate_el = await card.query_selector(
            'span[data-test="rate"], '
            'strong[class*="rate"], '
            'span[class*="hourly-rate"], '
            'div[data-qa="tile_rate"]'
        )
        if rate_el:
            rate_text = (await rate_el.inner_text()).strip()
            # Extract numeric rate: "$50.00/hr" -> "50.00"
            rate_match = re.search(r"\$?([\d,.]+)", rate_text)
            if rate_match:
                hourly_rate = rate_match.group(1)

        # Skills
        skills: list[str] = []
        skill_els = await card.query_selector_all(
            'span[data-test="skill"], '
            'a[class*="skill"], '
            'span[class*="skill-name"], '
            'span[class*="badge-text"]'
        )
        for skill_el in skill_els[:15]:
            skill = (await skill_el.inner_text()).strip()
            if skill and skill not in skills:
                skills.append(skill)

        # Job success score
        success_score = ""
        success_el = await card.query_selector(
            'span[data-test="job-success"], '
            'span[class*="job-success"], '
            'div[data-qa="tile_job_success"]'
        )
        if success_el:
            success_text = (await success_el.inner_text()).strip()
            score_match = re.search(r"(\d+)%", success_text)
            if score_match:
                success_score = score_match.group(1)

        # Earnings / hours worked
        earned = ""
        earned_el = await card.query_selector(
            'span[data-test="earned"], '
            'span[class*="earnings"]'
        )
        if earned_el:
            earned = (await earned_el.inner_text()).strip()

        # Description / bio snippet
        bio = ""
        bio_el = await card.query_selector(
            'p[data-test="description"], '
            'div[class*="description"], '
            'p[class*="overview"]'
        )
        if bio_el:
            bio = (await bio_el.inner_text()).strip()

        lead = Lead(
            full_name=name,
            title=title or "Freelancer",
            location=location,
            bio=bio[:500] if bio else "",
            source_platforms=["upwork"],
            tags=["freelancer"],
        )

        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Parse location into components
        if location:
            loc_parts = [p.strip() for p in location.split(",")]
            if len(loc_parts) >= 2:
                lead.city = loc_parts[0]
                lead.country = loc_parts[-1]
            elif len(loc_parts) == 1:
                lead.country = loc_parts[0]

        if profile_url:
            # Extract username from URL
            username = ""
            un_match = re.search(r"/freelancers/~([a-zA-Z0-9]+)", profile_url)
            if un_match:
                username = un_match.group(1)
            lead.add_profile("upwork", profile_url, username)

        # Signals
        if hourly_rate:
            lead.signals["hourly_rate_usd"] = hourly_rate
        if success_score:
            lead.signals["job_success_score"] = int(success_score)
        if skills:
            lead.signals["skills"] = "; ".join(skills)
            for skill in skills[:5]:
                lead.tags.append(f"skill:{skill.lower()}")
        if earned:
            lead.signals["total_earned"] = earned

        # Categorize by rate
        try:
            rate_val = float(hourly_rate.replace(",", "")) if hourly_rate else 0
            if rate_val >= 100:
                lead.tags.append("premium-rate")
            elif rate_val >= 50:
                lead.tags.append("mid-rate")
            elif rate_val > 0:
                lead.tags.append("entry-rate")
        except ValueError:
            pass

        lead.set_scraped_now()
        return lead
