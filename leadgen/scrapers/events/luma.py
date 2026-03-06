"""Luma scraper — discovers event organizers and attendees on lu.ma.

Luma (lu.ma) is an event hosting platform popular with tech communities.
This scraper uses Playwright to:
1. Search for events by keyword via DuckDuckGo dorking.
2. Visit event pages to extract organizer profiles and details.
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

LUMA_BASE = "https://lu.ma"

# Pattern for Luma event/profile URLs
LUMA_EVENT_RE = re.compile(
    r"(?:https?://)?(?:www\.)?lu\.ma/([a-zA-Z0-9_-]+)"
)

# Person name pattern
NAME_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3}$")

# Role keywords
ROLE_KEYWORDS = [
    "founder", "co-founder", "cofounder", "ceo", "cto", "coo",
    "vp", "director", "head of", "chief", "president",
    "entrepreneur", "investor", "advisor", "organizer",
    "community lead", "community manager",
]


class LumaScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "luma"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.EVENTS

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = self._build_queries(ctx)
        seen_organizers: set[str] = set()

        # Strategy 1: DuckDuckGo site-search for Luma events
        for query in queries:
            async for lead in self._search_ddg(query, ctx, seen_organizers):
                yield lead

        # Strategy 2: Search Luma's own discovery page
        for kw in ctx.keywords[:5]:
            async for lead in self._search_luma_discover(kw, ctx, seen_organizers):
                yield lead

    # ------------------------------------------------------------------
    # DuckDuckGo site-search
    # ------------------------------------------------------------------

    async def _search_ddg(
        self, query: str, ctx: SearchContext, seen_organizers: set[str]
    ) -> AsyncIterator[Lead]:
        """Search DuckDuckGo for Luma event pages."""
        url = f"https://duckduckgo.com/?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if "captcha" in html.lower() or "not a robot" in html.lower():
                    logger.warning("DuckDuckGo CAPTCHA during Luma search")
                    return

                results = await page.query_selector_all("[data-result]")
                if not results:
                    results = await page.query_selector_all(
                        ".result__body, .results .result"
                    )

                event_urls: list[str] = []
                for result in results[:15]:
                    try:
                        link_el = await result.query_selector("a[href]")
                        if not link_el:
                            continue
                        href = await link_el.get_attribute("href") or ""
                        if "lu.ma/" in href:
                            event_urls.append(href)
                    except Exception:
                        continue

                # Visit event pages to extract organizers
                for event_url in event_urls[:8]:
                    async for lead in self._scrape_event_page(
                        event_url, ctx, seen_organizers
                    ):
                        yield lead

        except Exception as e:
            logger.warning(f"DDG Luma search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Luma discover page
    # ------------------------------------------------------------------

    async def _search_luma_discover(
        self, keyword: str, ctx: SearchContext, seen_organizers: set[str]
    ) -> AsyncIterator[Lead]:
        """Search Luma's discover/explore page."""
        discover_url = f"{LUMA_BASE}/discover?q={quote_plus(keyword)}"

        try:
            async with get_page() as page:
                await page.goto(
                    discover_url, wait_until="domcontentloaded", timeout=20000
                )
                await asyncio.sleep(3)

                # Find event cards
                event_cards = await page.query_selector_all(
                    'a[href*="/"], div[class*="event-card"] a, '
                    'div[class*="card"] a[href]'
                )

                event_urls: list[str] = []
                seen_slugs: set[str] = set()

                for card in event_cards[:20]:
                    try:
                        href = await card.get_attribute("href") or ""
                        if not href:
                            continue
                        # Normalize URL
                        if href.startswith("/"):
                            full_url = f"{LUMA_BASE}{href}"
                        elif "lu.ma" in href:
                            full_url = href
                        else:
                            continue

                        match = LUMA_EVENT_RE.search(full_url)
                        if match:
                            slug = match.group(1)
                            if slug not in seen_slugs and slug not in (
                                "discover", "login", "signup", "about", "pricing"
                            ):
                                seen_slugs.add(slug)
                                event_urls.append(full_url)
                    except Exception:
                        continue

                for event_url in event_urls[:8]:
                    async for lead in self._scrape_event_page(
                        event_url, ctx, seen_organizers
                    ):
                        yield lead

        except Exception as e:
            logger.debug(f"Luma discover search failed for '{keyword}': {e}")

    # ------------------------------------------------------------------
    # Event page scraping
    # ------------------------------------------------------------------

    async def _scrape_event_page(
        self, event_url: str, ctx: SearchContext, seen_organizers: set[str]
    ) -> AsyncIterator[Lead]:
        """Scrape a Luma event page for organizer information."""
        try:
            async with get_page() as page:
                await page.goto(
                    event_url, wait_until="domcontentloaded", timeout=20000
                )
                await asyncio.sleep(3)

                # Event title
                event_title = ""
                title_el = await page.query_selector(
                    'h1, div[class*="title"] h1, span[class*="event-title"]'
                )
                if title_el:
                    event_title = (await title_el.inner_text()).strip()

                # Event location
                event_location = ""
                loc_el = await page.query_selector(
                    'div[class*="location"], span[class*="location"], '
                    'a[class*="location"]'
                )
                if loc_el:
                    event_location = (await loc_el.inner_text()).strip()

                # Event date
                event_date = ""
                date_el = await page.query_selector(
                    'time, div[class*="date"], span[class*="date"]'
                )
                if date_el:
                    event_date = (
                        await date_el.get_attribute("datetime")
                        or (await date_el.inner_text()).strip()
                    )

                # Event description
                event_desc = ""
                desc_el = await page.query_selector(
                    'div[class*="description"], div[class*="about"], '
                    'div[class*="content"] p'
                )
                if desc_el:
                    event_desc = (await desc_el.inner_text()).strip()[:500]

                # Organizer info
                organizer_els = await page.query_selector_all(
                    'a[class*="host"], div[class*="host"] a, '
                    'div[class*="organizer"] a, '
                    'span[class*="host-name"], '
                    'div[class*="hosted"] a'
                )

                if not organizer_els:
                    # Fallback: look for "Hosted by" text
                    all_text = await page.inner_text("body")
                    host_match = re.search(
                        r"[Hh]osted?\s+by\s+([A-Z][a-z]+(?:\s+[A-Z][a-z]+){0,3})",
                        all_text,
                    )
                    if host_match:
                        org_name = host_match.group(1).strip()
                        if org_name and len(org_name) > 2:
                            lead = self._build_lead(
                                name=org_name,
                                event_title=event_title,
                                event_url=event_url,
                                location=event_location,
                                event_date=event_date,
                                bio=event_desc,
                                role="organizer",
                            )
                            dedup_key = org_name.lower()
                            if dedup_key not in seen_organizers:
                                seen_organizers.add(dedup_key)
                                yield lead
                    return

                for org_el in organizer_els[:5]:
                    try:
                        name = (await org_el.inner_text()).strip()
                        href = await org_el.get_attribute("href") or ""

                        if not name or len(name) < 2 or len(name) > 80:
                            continue
                        if name.lower() in ("see all", "view", "more", "register"):
                            continue

                        dedup_key = name.lower()
                        if dedup_key in seen_organizers:
                            continue
                        seen_organizers.add(dedup_key)

                        profile_url = ""
                        if href:
                            profile_url = (
                                f"{LUMA_BASE}{href}"
                                if href.startswith("/")
                                else href
                            )

                        lead = self._build_lead(
                            name=name,
                            event_title=event_title,
                            event_url=event_url,
                            location=event_location,
                            event_date=event_date,
                            bio=event_desc,
                            role="organizer",
                            profile_url=profile_url,
                        )
                        yield lead

                    except Exception as e:
                        logger.debug(f"Failed to parse Luma organizer: {e}")

                # Also look for speakers if listed
                speaker_els = await page.query_selector_all(
                    'div[class*="speaker"] a, '
                    'div[class*="presenter"] a, '
                    'section[class*="speaker"] a'
                )
                for spk_el in speaker_els[:10]:
                    try:
                        name = (await spk_el.inner_text()).strip()
                        href = await spk_el.get_attribute("href") or ""

                        if not name or len(name) < 2 or len(name) > 80:
                            continue

                        dedup_key = name.lower()
                        if dedup_key in seen_organizers:
                            continue
                        seen_organizers.add(dedup_key)

                        profile_url = ""
                        if href:
                            profile_url = (
                                f"{LUMA_BASE}{href}"
                                if href.startswith("/")
                                else href
                            )

                        lead = self._build_lead(
                            name=name,
                            event_title=event_title,
                            event_url=event_url,
                            location=event_location,
                            event_date=event_date,
                            bio=event_desc,
                            role="speaker",
                            profile_url=profile_url,
                        )
                        yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.debug(f"Luma event page scrape failed for {event_url}: {e}")

    # ------------------------------------------------------------------
    # Lead builder
    # ------------------------------------------------------------------

    def _build_lead(
        self,
        name: str,
        event_title: str,
        event_url: str,
        location: str = "",
        event_date: str = "",
        bio: str = "",
        role: str = "organizer",
        profile_url: str = "",
    ) -> Lead:
        """Build a Lead from extracted Luma data."""
        lead = Lead(
            full_name=name,
            title=f"Event {role.title()}",
            location=location,
            bio=bio[:500] if bio else "",
            source_platforms=["luma"],
            tags=["events", f"luma-{role}", "community-leader"],
        )

        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        if profile_url:
            lead.add_profile("luma", profile_url)
        if event_url:
            lead.add_profile("luma_event", event_url)

        lead.signals["luma_event"] = event_title
        lead.signals["luma_role"] = role
        if event_date:
            lead.signals["event_date"] = event_date

        # Tags from bio
        if bio:
            bio_lower = bio.lower()
            for role_kw in ROLE_KEYWORDS:
                if role_kw in bio_lower:
                    tag = role_kw.replace(" ", "-")
                    if tag not in lead.tags:
                        lead.tags.append(tag)

            if any(kw in bio_lower for kw in ["ai", "machine learning", "ml", "llm"]):
                if "ai-ml" not in lead.tags:
                    lead.tags.append("ai-ml")

        lead.set_scraped_now()
        return lead

    # ------------------------------------------------------------------
    # Query construction
    # ------------------------------------------------------------------

    def _build_queries(self, ctx: SearchContext) -> list[str]:
        """Build DuckDuckGo dork queries for Luma events."""
        queries: list[str] = []

        for company in ctx.company_names[:10]:
            queries.append(f'site:lu.ma "{company}"')

        for kw in ctx.keywords:
            queries.append(f'site:lu.ma "{kw}"')

        return queries
