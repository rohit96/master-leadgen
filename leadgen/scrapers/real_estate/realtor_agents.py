"""Realtor.com agent directory scraper — finds real estate agents via browser.

Uses Playwright to search Realtor.com's public agent directory and extract
agent profiles including name, brokerage, phone, specializations,
activity metrics, and ratings.

Realtor.com uses JS-heavy rendering, so browser-based access is required.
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

REALTOR_BASE = "https://www.realtor.com"


class RealtorAgentsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "realtor_agents"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.REAL_ESTATE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (3, 60.0)  # Conservative rate limit

    def supports_context(self, ctx: SearchContext) -> bool:
        return "real_estate" in ctx.target_industries or any(
            kw in " ".join(ctx.keywords).lower()
            for kw in ["agent", "realtor", "real estate", "broker", "property"]
        ) or bool(ctx.locations)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        # Use locations as primary search terms
        queries: list[str] = []
        for loc in ctx.locations:
            queries.append(loc)
        for kw in ctx.keywords:
            if kw not in queries:
                queries.append(kw)

        if not queries:
            queries = ["New York, NY", "Los Angeles, CA", "Chicago, IL"]

        for query in queries[:5]:
            await limiter.wait()
            async for lead in self._search_agents(query, limiter):
                yield lead

    async def _search_agents(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search Realtor.com agent directory for a location."""
        # Realtor.com agent finder URL pattern
        location_slug = query.strip().replace(" ", "_").replace(",", "")
        search_url = f"{REALTOR_BASE}/realestateagents/{quote_plus(location_slug)}"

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
                    logger.warning("Realtor.com bot detection triggered")
                    return

                # Agent cards
                agent_cards = await page.query_selector_all(
                    'div[data-testid="agent-card"], '
                    'div[class*="AgentCard"], '
                    'div[class*="agent-list-card"], '
                    'div[class*="card-agent"], '
                    'div[class*="agent_card"]'
                )

                # Broader fallback
                if not agent_cards:
                    agent_cards = await page.query_selector_all(
                        'div[class*="agent"] article, '
                        'li[class*="agent"], '
                        'section[class*="agent-result"]'
                    )

                seen_names: set[str] = set()

                for card in agent_cards[:25]:
                    try:
                        lead = await self._parse_agent_card(card, query, seen_names)
                        if lead:
                            yield lead
                    except Exception as e:
                        logger.debug(f"Failed to parse Realtor.com agent card: {e}")

        except Exception as e:
            logger.warning(f"Realtor.com agent search failed for '{query}': {e}")

    async def _parse_agent_card(
        self, card, location_query: str, seen_names: set[str]
    ) -> Lead | None:
        """Parse a single Realtor.com agent card."""
        # Agent name
        name_el = await card.query_selector(
            'a[data-testid="agent-name"], '
            'a[class*="agent-name"], '
            'h2[class*="agent-name"], '
            'span[class*="AgentName"], '
            'a[href*="/realestateagents/"] span'
        )
        if not name_el:
            name_el = await card.query_selector("h2 a, h3 a, a[href*='/realestateagents/']")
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
                f"{REALTOR_BASE}{profile_href}"
                if profile_href.startswith("/")
                else profile_href
            )

        # Brokerage / company
        brokerage = ""
        brokerage_el = await card.query_selector(
            'span[data-testid="agent-group"], '
            'div[class*="agent-group"], '
            'span[class*="brokerage"], '
            'p[class*="office"], '
            'span[class*="AgentGroup"]'
        )
        if brokerage_el:
            brokerage = (await brokerage_el.inner_text()).strip()

        # Phone number
        phone = ""
        phone_el = await card.query_selector(
            'a[href^="tel:"], '
            'span[data-testid="agent-phone"], '
            'span[class*="phone"]'
        )
        if phone_el:
            phone_text = (await phone_el.inner_text()).strip()
            phone_match = re.search(r"[\d()\-.\s+]{7,}", phone_text)
            if phone_match:
                phone = phone_match.group(0).strip()

        # Activity / recommendations
        activity = ""
        activity_el = await card.query_selector(
            'span[data-testid="agent-activity"], '
            'div[class*="activity"], '
            'span[class*="recent-activity"]'
        )
        if activity_el:
            activity = (await activity_el.inner_text()).strip()

        recommendations = ""
        rec_el = await card.query_selector(
            'span[data-testid="agent-recommendations"], '
            'span[class*="recommendation"], '
            'div[class*="recommendations"]'
        )
        if rec_el:
            rec_text = (await rec_el.inner_text()).strip()
            rec_match = re.search(r"(\d+)", rec_text)
            if rec_match:
                recommendations = rec_match.group(1)

        # Years of experience
        experience = ""
        exp_el = await card.query_selector(
            'span[data-testid="agent-experience"], '
            'span[class*="experience"], '
            'div[class*="experience"]'
        )
        if exp_el:
            exp_text = (await exp_el.inner_text()).strip()
            exp_match = re.search(r"(\d+)", exp_text)
            if exp_match:
                experience = exp_match.group(1)

        # Homes sold / listings
        homes_sold = ""
        sold_el = await card.query_selector(
            'span[data-testid="agent-sold"], '
            'div[class*="sold-count"], '
            'span[class*="homes-sold"]'
        )
        if sold_el:
            sold_text = (await sold_el.inner_text()).strip()
            sold_match = re.search(r"(\d+)", sold_text)
            if sold_match:
                homes_sold = sold_match.group(1)

        # Specializations
        specs: list[str] = []
        spec_els = await card.query_selector_all(
            'span[class*="specialization"], '
            'div[class*="specialization"] span, '
            'span[class*="tag"]'
        )
        for spec_el in spec_els[:10]:
            spec = (await spec_el.inner_text()).strip()
            if spec and spec not in specs:
                specs.append(spec)

        # Designation
        designation = ""
        desig_el = await card.query_selector(
            'span[class*="designation"], '
            'span[data-testid="agent-designation"]'
        )
        if desig_el:
            designation = (await desig_el.inner_text()).strip()

        title = "Real Estate Agent"
        if designation:
            title = f"Real Estate Agent, {designation}"

        lead = Lead(
            full_name=name,
            title=title,
            company_name=brokerage,
            phone=phone,
            location=location_query,
            industry="real estate",
            source_platforms=["realtor_com"],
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
            lead.add_profile("realtor_com", profile_url)

        # Signals
        if recommendations:
            lead.signals["recommendations"] = int(recommendations)
        if experience:
            lead.signals["years_experience"] = int(experience)
        if homes_sold:
            lead.signals["homes_sold"] = int(homes_sold)
        if activity:
            lead.signals["recent_activity"] = activity
        if specs:
            lead.signals["specializations"] = "; ".join(specs)
        if designation:
            lead.signals["designation"] = designation

        # Tags based on metrics
        try:
            if recommendations and int(recommendations) >= 20:
                lead.tags.append("well-recommended")
            if experience and int(experience) >= 15:
                lead.tags.append("veteran-agent")
            if homes_sold and int(homes_sold) >= 100:
                lead.tags.append("high-volume")
        except ValueError:
            pass

        lead.set_scraped_now()
        return lead
