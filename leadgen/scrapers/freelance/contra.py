"""Contra scraper — finds freelancer profiles via browser scraping.

Uses Playwright to search Contra.com's public freelancer directory and
extract profile data including name, title, skills, portfolio links,
and project counts.

Contra is a freelancer platform for independent professionals. Uses
JS-heavy rendering, so browser-based access is required.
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

CONTRA_BASE = "https://contra.com"


class ContraScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "contra"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.FREELANCE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        for query in ctx.keywords[:5]:
            await limiter.wait()
            async for lead in self._search_freelancers(query, limiter):
                yield lead

    async def _search_freelancers(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search Contra for freelancer profiles."""
        search_url = f"{CONTRA_BASE}/search/independents?query={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(3)

                html = await page.content()

                # Check for bot detection
                if any(
                    marker in html.lower()
                    for marker in [
                        "captcha", "access denied", "blocked",
                        "unusual activity", "verify you are human",
                    ]
                ):
                    logger.warning("Contra bot detection triggered")
                    return

                # Freelancer profile cards
                profile_cards = await page.query_selector_all(
                    'div[data-testid="independent-card"], '
                    'a[class*="IndependentCard"], '
                    'div[class*="independent-card"], '
                    'div[class*="FreelancerCard"], '
                    'article[class*="independent"]'
                )

                # Broader fallback
                if not profile_cards:
                    profile_cards = await page.query_selector_all(
                        'a[href*="/independent/"], '
                        'div[class*="card"] a[href*="/independent/"], '
                        'div[class*="search-result"]'
                    )

                seen_names: set[str] = set()

                for card in profile_cards[:25]:
                    try:
                        lead = await self._parse_profile_card(card, query, seen_names)
                        if lead:
                            yield lead
                    except Exception as e:
                        logger.debug(f"Failed to parse Contra profile card: {e}")

        except Exception as e:
            logger.warning(f"Contra search failed for '{query}': {e}")

    async def _parse_profile_card(
        self, card, query: str, seen_names: set[str]
    ) -> Lead | None:
        """Parse a single Contra freelancer profile card."""
        # Name
        name_el = await card.query_selector(
            'span[class*="name"], '
            'h3[class*="name"], '
            'p[class*="name"], '
            'div[class*="IndependentName"], '
            'span[data-testid="independent-name"]'
        )
        if not name_el:
            name_el = await card.query_selector("h3, h4")
        if not name_el:
            return None

        name = (await name_el.inner_text()).strip()

        if not name or len(name) < 2 or name.lower() in seen_names:
            return None
        seen_names.add(name.lower())

        # Profile URL
        profile_url = ""
        # The card itself might be a link
        card_tag = await card.evaluate("el => el.tagName.toLowerCase()")
        if card_tag == "a":
            profile_href = await card.get_attribute("href") or ""
        else:
            link_el = await card.query_selector("a[href*='/independent/']")
            profile_href = ""
            if link_el:
                profile_href = await link_el.get_attribute("href") or ""

        if profile_href:
            profile_url = (
                f"{CONTRA_BASE}{profile_href}"
                if profile_href.startswith("/")
                else profile_href
            )

        # Title / headline
        title = ""
        title_el = await card.query_selector(
            'span[class*="title"], '
            'p[class*="title"], '
            'span[class*="headline"], '
            'div[class*="IndependentTitle"], '
            'span[data-testid="independent-title"]'
        )
        if title_el:
            title = (await title_el.inner_text()).strip()[:200]

        # Location
        location = ""
        loc_el = await card.query_selector(
            'span[class*="location"], '
            'p[class*="location"], '
            'div[class*="IndependentLocation"]'
        )
        if loc_el:
            location = (await loc_el.inner_text()).strip()

        # Skills / tags
        skills: list[str] = []
        skill_els = await card.query_selector_all(
            'span[class*="skill"], '
            'span[class*="tag"], '
            'div[class*="skill"] span, '
            'span[class*="badge"]'
        )
        for skill_el in skill_els[:15]:
            skill = (await skill_el.inner_text()).strip()
            if skill and skill not in skills and len(skill) < 50:
                skills.append(skill)

        # Hourly rate
        hourly_rate = ""
        rate_el = await card.query_selector(
            'span[class*="rate"], '
            'div[class*="rate"], '
            'span[data-testid="hourly-rate"]'
        )
        if rate_el:
            rate_text = (await rate_el.inner_text()).strip()
            rate_match = re.search(r"\$?([\d,.]+)", rate_text)
            if rate_match:
                hourly_rate = rate_match.group(1)

        # Project count
        project_count = ""
        proj_el = await card.query_selector(
            'span[class*="project-count"], '
            'span[class*="projects"], '
            'div[class*="ProjectCount"]'
        )
        if proj_el:
            proj_text = (await proj_el.inner_text()).strip()
            proj_match = re.search(r"(\d+)", proj_text)
            if proj_match:
                project_count = proj_match.group(1)

        # Bio snippet
        bio = ""
        bio_el = await card.query_selector(
            'p[class*="bio"], '
            'p[class*="description"], '
            'span[class*="about"], '
            'div[class*="IndependentBio"]'
        )
        if bio_el:
            bio = (await bio_el.inner_text()).strip()

        lead = Lead(
            full_name=name,
            title=title or "Independent Professional",
            location=location,
            bio=bio[:500] if bio else "",
            source_platforms=["contra"],
            tags=["freelancer", "independent"],
        )

        # Parse name parts
        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Parse location
        if location:
            loc_parts = [p.strip() for p in location.split(",")]
            if len(loc_parts) >= 2:
                lead.city = loc_parts[0]
                lead.country = loc_parts[-1]
            elif len(loc_parts) == 1:
                lead.country = loc_parts[0]

        # Profile link
        if profile_url:
            username = ""
            un_match = re.search(r"/independent/([^/?]+)", profile_url)
            if un_match:
                username = un_match.group(1)
            lead.add_profile("contra", profile_url, username)

        # Signals
        if hourly_rate:
            lead.signals["hourly_rate_usd"] = hourly_rate
        if project_count:
            lead.signals["project_count"] = int(project_count)
        if skills:
            lead.signals["skills"] = "; ".join(skills)
            for skill in skills[:5]:
                lead.tags.append(f"skill:{skill.lower()}")

        # Tags based on rate
        try:
            rate_val = float(hourly_rate.replace(",", "")) if hourly_rate else 0
            if rate_val >= 150:
                lead.tags.append("premium-rate")
            elif rate_val >= 75:
                lead.tags.append("mid-rate")
            elif rate_val > 0:
                lead.tags.append("entry-rate")
        except ValueError:
            pass

        lead.set_scraped_now()
        return lead
