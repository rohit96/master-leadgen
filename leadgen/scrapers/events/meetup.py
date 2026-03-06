"""Meetup scraper — finds event organizers and community leaders.

Uses Playwright to search Meetup for groups and events, extracting
organizer names and event details.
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

MEETUP_BASE = "https://www.meetup.com"


class MeetupScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "meetup"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.EVENTS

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
            async for lead in self._search_groups(query, limiter):
                yield lead

    async def _search_groups(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search Meetup for groups matching the query."""
        search_url = f"{MEETUP_BASE}/find/?keywords={quote_plus(query)}&source=EVENTS"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=25000)
                await asyncio.sleep(3)

                html = await page.content()

                # Check for bot detection
                if "not a robot" in html.lower() or "captcha" in html.lower():
                    logger.warning("Meetup bot detection triggered")
                    return

                # Find group links from search results
                # Meetup search results typically show event cards with group info
                group_links = await page.query_selector_all(
                    'a[href*="meetup.com/"][data-testid], '
                    'a[class*="groupCard"], '
                    'div[data-testid="categoryResults-eventCard"] a'
                )

                # Fallback: broader link selection
                if not group_links:
                    group_links = await page.query_selector_all(
                        'a[href*="/events/"], a[href*="meetup.com/"]'
                    )

                seen_groups: set[str] = set()
                group_urls: list[str] = []

                for link in group_links:
                    href = await link.get_attribute("href") or ""
                    if not href:
                        continue
                    # Extract group slug from URL
                    # Patterns: /GroupName/, /GroupName/events/xxx
                    match = re.search(
                        r"meetup\.com/([a-zA-Z0-9_-]+)(?:/|$)", href
                    )
                    if not match:
                        # Relative URLs
                        match = re.search(r"^/([a-zA-Z0-9_-]+)(?:/|$)", href)
                    if match:
                        slug = match.group(1).lower()
                        # Skip non-group paths
                        if slug in (
                            "find", "topics", "cities", "about", "help",
                            "pro", "apps", "blog", "events", "login",
                        ):
                            continue
                        if slug not in seen_groups:
                            seen_groups.add(slug)
                            full_url = (
                                f"{MEETUP_BASE}/{match.group(1)}/"
                                if href.startswith("/")
                                else href.split("/events")[0].rstrip("/") + "/"
                            )
                            group_urls.append(full_url)

                # Visit group pages to extract organizer info
                for group_url in group_urls[:8]:
                    await limiter.wait()
                    async for lead in self._scrape_group_page(group_url, query):
                        yield lead

        except Exception as e:
            logger.warning(f"Meetup search failed for '{query}': {e}")

    async def _scrape_group_page(
        self, group_url: str, query: str
    ) -> AsyncIterator[Lead]:
        """Scrape a Meetup group page for organizer info."""
        try:
            async with get_page() as page:
                await page.goto(group_url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(2)

                html = await page.content()

                # Extract group name
                group_name = ""
                title_el = await page.query_selector("h1")
                if title_el:
                    group_name = (await title_el.inner_text()).strip()

                # Group location
                group_location = ""
                location_el = await page.query_selector(
                    'a[data-testid="group-location-link"], '
                    'p[class*="location"], '
                    'span[class*="location"]'
                )
                if location_el:
                    group_location = (await location_el.inner_text()).strip()

                # Members count
                members_count = 0
                members_el = await page.query_selector(
                    'span[class*="member"], p[class*="member"]'
                )
                if members_el:
                    members_text = (await members_el.inner_text()).strip()
                    count_match = re.search(r"([\d,]+)", members_text.replace(",", ""))
                    if count_match:
                        members_count = int(count_match.group(1))

                # Extract group description/topics
                description = ""
                desc_el = await page.query_selector(
                    'div[class*="group-description"], '
                    'div[class*="groupAbout"], '
                    'p[class*="description"]'
                )
                if desc_el:
                    description = (await desc_el.inner_text()).strip()[:500]

                # Try to find organizers section
                organizer_els = await page.query_selector_all(
                    'a[href*="/members/"], '
                    'div[class*="organizer"] a, '
                    'section[id*="organizer"] a'
                )

                # Also look for "Organized by" text pattern
                if not organizer_els:
                    all_text = await page.inner_text("body")
                    org_match = re.search(
                        r"[Oo]rganized?\s+by\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,3})",
                        all_text,
                    )
                    if org_match:
                        organizer_name = org_match.group(1).strip()
                        if organizer_name and len(organizer_name) > 2:
                            lead = self._build_lead(
                                name=organizer_name,
                                group_name=group_name,
                                group_url=group_url,
                                location=group_location,
                                members_count=members_count,
                                role="organizer",
                                query=query,
                                bio=description,
                            )
                            yield lead
                    return

                seen_names: set[str] = set()
                for org_el in organizer_els[:5]:
                    try:
                        name = (await org_el.inner_text()).strip()
                        href = await org_el.get_attribute("href") or ""

                        # Skip non-person links
                        if not name or len(name) < 2 or len(name) > 60:
                            continue
                        # Skip text that looks like a button or link
                        if name.lower() in ("see all", "view all", "more", "join"):
                            continue
                        if name in seen_names:
                            continue
                        seen_names.add(name)

                        member_url = ""
                        if href:
                            member_url = (
                                f"{MEETUP_BASE}{href}"
                                if href.startswith("/")
                                else href
                            )

                        lead = self._build_lead(
                            name=name,
                            group_name=group_name,
                            group_url=group_url,
                            location=group_location,
                            members_count=members_count,
                            role="organizer",
                            query=query,
                            member_url=member_url,
                            bio=description,
                        )
                        yield lead

                    except Exception as e:
                        logger.debug(f"Failed to parse organizer element: {e}")

        except Exception as e:
            logger.debug(f"Failed to scrape group page {group_url}: {e}")

    def _build_lead(
        self,
        name: str,
        group_name: str,
        group_url: str,
        location: str = "",
        members_count: int = 0,
        role: str = "organizer",
        query: str = "",
        member_url: str = "",
        bio: str = "",
    ) -> Lead:
        """Build a Lead from extracted Meetup data."""
        lead = Lead(
            full_name=name,
            company_name=group_name,
            title=f"Meetup {role.title()}",
            location=location,
            bio=bio[:500] if bio else "",
            source_platforms=["meetup"],
            tags=["events", f"meetup-{role}", "community-leader"],
        )

        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        if member_url:
            lead.add_profile("meetup", member_url)
        if group_url:
            lead.add_profile("meetup_group", group_url)

        lead.signals["meetup_group"] = group_name
        lead.signals["meetup_role"] = role
        if members_count:
            lead.signals["group_members"] = members_count
        lead.signals["search_query"] = query

        lead.set_scraped_now()
        return lead
