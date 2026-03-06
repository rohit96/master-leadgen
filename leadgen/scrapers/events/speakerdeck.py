"""SpeakerDeck scraper — discovers speaker profiles and bios.

SpeakerDeck (speakerdeck.com) hosts presentation slides from conference
speakers. This scraper uses Playwright to search for speaker profiles
and extract name, bio, and presentation metadata.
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

SPEAKERDECK_BASE = "https://speakerdeck.com"

# Pattern for SpeakerDeck profile URLs
SPEAKERDECK_PROFILE_RE = re.compile(
    r"(?:https?://)?(?:www\.)?speakerdeck\.com/([a-zA-Z0-9_-]+)(?:/|$)"
)

# Person name pattern
NAME_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3}$")

# Role keywords
ROLE_KEYWORDS = [
    "founder", "co-founder", "cofounder", "ceo", "cto", "coo",
    "vp", "director", "head of", "chief", "president",
    "entrepreneur", "investor", "advisor", "engineer",
    "developer", "architect", "advocate", "evangelist",
]


class SpeakerDeckScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "speakerdeck"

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
        seen_speakers: set[str] = set()

        # Strategy 1: Search SpeakerDeck directly
        queries = list(ctx.keywords)
        for company in ctx.company_names:
            if company not in queries:
                queries.append(company)

        for query in queries[:10]:
            async for lead in self._search_speakerdeck(query, ctx, seen_speakers):
                yield lead

        # Strategy 2: DuckDuckGo site-search for additional profiles
        ddg_queries = self._build_ddg_queries(ctx)
        for query in ddg_queries:
            async for lead in self._search_ddg(query, ctx, seen_speakers):
                yield lead

    # ------------------------------------------------------------------
    # SpeakerDeck search
    # ------------------------------------------------------------------

    async def _search_speakerdeck(
        self, query: str, ctx: SearchContext, seen_speakers: set[str]
    ) -> AsyncIterator[Lead]:
        """Search SpeakerDeck for presentations matching the query."""
        search_url = f"{SPEAKERDECK_BASE}/search?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(
                    search_url, wait_until="domcontentloaded", timeout=20000
                )
                await asyncio.sleep(3)

                html = await page.content()
                if "captcha" in html.lower() or "access denied" in html.lower():
                    logger.warning("SpeakerDeck access issue detected")
                    return

                # Parse presentation results
                deck_cards = await page.query_selector_all(
                    'div[class*="deck-preview"], '
                    'li[class*="deck"], '
                    'article[class*="deck"]'
                )

                if not deck_cards:
                    deck_cards = await page.query_selector_all(
                        'div[class*="search-result"], '
                        'div[class*="col"] a[href*="speakerdeck.com/"]'
                    )

                for card in deck_cards[:20]:
                    try:
                        # Speaker name
                        speaker_name = ""
                        speaker_el = await card.query_selector(
                            'a[class*="author"], a[class*="speaker"], '
                            'span[class*="author"], a[href*="speakerdeck.com/"]'
                        )
                        if speaker_el:
                            speaker_name = (await speaker_el.inner_text()).strip()
                            speaker_href = await speaker_el.get_attribute("href") or ""
                        else:
                            continue

                        # Presentation title
                        deck_title = ""
                        title_el = await card.query_selector(
                            'h2 a, h3 a, a[class*="title"]'
                        )
                        if title_el:
                            deck_title = (await title_el.inner_text()).strip()

                        if not speaker_name or len(speaker_name) < 2:
                            continue

                        # Extract username from href
                        username = ""
                        if speaker_href:
                            match = SPEAKERDECK_PROFILE_RE.search(speaker_href)
                            if match:
                                username = match.group(1)
                            elif speaker_href.startswith("/"):
                                parts = speaker_href.strip("/").split("/")
                                if parts:
                                    username = parts[0]

                        dedup_key = (username or speaker_name).lower()
                        if dedup_key in seen_speakers:
                            continue
                        seen_speakers.add(dedup_key)

                        lead = Lead(
                            full_name=speaker_name,
                            title="Speaker",
                            source_platforms=["speakerdeck"],
                            tags=["events", "speaker", "conference-speaker"],
                        )

                        parts = speaker_name.split(None, 1)
                        lead.first_name = parts[0] if parts else ""
                        lead.last_name = parts[1] if len(parts) > 1 else ""

                        if username:
                            profile_url = f"{SPEAKERDECK_BASE}/{username}"
                            lead.add_profile("speakerdeck", profile_url, username)

                        lead.signals["deck_title"] = deck_title
                        lead.signals["search_query"] = query

                        # Match company
                        combined = f"{speaker_name} {deck_title}".lower()
                        for company in ctx.company_names:
                            if company.lower() in combined:
                                lead.company_name = company
                                break

                        lead.set_scraped_now()
                        yield lead

                    except Exception as e:
                        logger.debug(f"Failed to parse SpeakerDeck card: {e}")

        except Exception as e:
            logger.warning(f"SpeakerDeck search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # DuckDuckGo site-search
    # ------------------------------------------------------------------

    async def _search_ddg(
        self, query: str, ctx: SearchContext, seen_speakers: set[str]
    ) -> AsyncIterator[Lead]:
        """Search DuckDuckGo for SpeakerDeck profiles."""
        url = f"https://duckduckgo.com/?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if "captcha" in html.lower() or "not a robot" in html.lower():
                    logger.warning("DuckDuckGo CAPTCHA during SpeakerDeck search")
                    return

                results = await page.query_selector_all("[data-result]")
                if not results:
                    results = await page.query_selector_all(
                        ".result__body, .results .result"
                    )

                profile_slugs: list[str] = []
                for result in results[:15]:
                    try:
                        link_el = await result.query_selector("a[href]")
                        if not link_el:
                            continue

                        href = await link_el.get_attribute("href") or ""
                        title = await link_el.inner_text()

                        if "speakerdeck.com" not in href:
                            continue

                        match = SPEAKERDECK_PROFILE_RE.search(href)
                        if not match:
                            continue

                        slug = match.group(1).lower()
                        skip_slugs = {
                            "login", "signup", "search", "about",
                            "terms", "privacy", "explore",
                        }
                        if slug in skip_slugs or slug in seen_speakers:
                            continue

                        # Check if it's a presentation URL (has /slug/presentation-name)
                        # vs a profile URL (just /slug)
                        path_parts = href.replace("https://", "").replace(
                            "http://", ""
                        ).replace("speakerdeck.com/", "").strip("/").split("/")

                        if len(path_parts) >= 1:
                            username = path_parts[0]
                            if username not in seen_speakers:
                                seen_speakers.add(username)
                                profile_slugs.append(username)

                    except Exception:
                        continue

                # Visit profiles
                for slug in profile_slugs[:10]:
                    lead = await self._scrape_profile(slug, ctx)
                    if lead:
                        yield lead

        except Exception as e:
            logger.warning(f"DDG SpeakerDeck search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Profile page scraping
    # ------------------------------------------------------------------

    async def _scrape_profile(
        self, username: str, ctx: SearchContext
    ) -> Lead | None:
        """Scrape a SpeakerDeck profile page for speaker info."""
        profile_url = f"{SPEAKERDECK_BASE}/{username}"

        try:
            async with get_page() as page:
                await page.goto(
                    profile_url, wait_until="domcontentloaded", timeout=20000
                )
                await asyncio.sleep(3)

                # Display name
                display_name = ""
                name_el = await page.query_selector(
                    'h1, h2[class*="name"], div[class*="profile"] h1'
                )
                if name_el:
                    display_name = (await name_el.inner_text()).strip()

                # Bio
                bio = ""
                bio_el = await page.query_selector(
                    'p[class*="bio"], div[class*="bio"], '
                    'p[class*="description"]'
                )
                if bio_el:
                    bio = (await bio_el.inner_text()).strip()

                # Presentation count
                deck_count = 0
                deck_els = await page.query_selector_all(
                    'div[class*="deck"], article[class*="deck"], '
                    'li[class*="deck"]'
                )
                deck_count = len(deck_els)

                # Follower count
                followers = 0
                followers_el = await page.query_selector(
                    'span[class*="follower"], div[class*="follower"] span'
                )
                if followers_el:
                    f_text = (await followers_el.inner_text()).strip()
                    f_match = re.search(r"([\d,]+)", f_text.replace(",", ""))
                    if f_match:
                        followers = int(f_match.group(1))

                # Social links
                link_els = await page.query_selector_all(
                    'a[href*="twitter.com"], a[href*="x.com"], '
                    'a[href*="linkedin.com"], a[href*="github.com"]'
                )
                social_links: dict[str, str] = {}
                for link_el in link_els:
                    href = await link_el.get_attribute("href") or ""
                    if "linkedin.com" in href:
                        social_links["linkedin"] = href
                    elif "twitter.com" in href or "x.com" in href:
                        social_links["twitter"] = href
                    elif "github.com" in href:
                        social_links["github"] = href

                if not display_name:
                    display_name = username

                lead = Lead(
                    full_name=display_name,
                    title="Speaker",
                    bio=bio[:500] if bio else "",
                    source_platforms=["speakerdeck"],
                    tags=["events", "speaker", "conference-speaker"],
                )

                parts = display_name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                lead.add_profile("speakerdeck", profile_url, username)

                # Add social profiles
                if "linkedin" in social_links:
                    li_match = re.search(
                        r"linkedin\.com/in/([a-zA-Z0-9_-]+)",
                        social_links["linkedin"],
                    )
                    if li_match:
                        lead.add_profile(
                            "linkedin",
                            f"https://linkedin.com/in/{li_match.group(1)}",
                            li_match.group(1),
                        )

                if "twitter" in social_links:
                    tw_match = re.search(
                        r"(?:twitter\.com|x\.com)/([a-zA-Z0-9_]+)",
                        social_links["twitter"],
                    )
                    if tw_match:
                        lead.add_profile(
                            "twitter",
                            f"https://x.com/{tw_match.group(1)}",
                            tw_match.group(1),
                        )

                if "github" in social_links:
                    gh_match = re.search(
                        r"github\.com/([a-zA-Z0-9_-]+)",
                        social_links["github"],
                    )
                    if gh_match:
                        lead.add_profile(
                            "github",
                            f"https://github.com/{gh_match.group(1)}",
                            gh_match.group(1),
                        )

                lead.signals["speakerdeck_decks"] = deck_count
                lead.signals["speakerdeck_followers"] = followers

                # Tags from bio
                if bio:
                    bio_lower = bio.lower()
                    for role in ROLE_KEYWORDS:
                        if role in bio_lower:
                            tag = role.replace(" ", "-")
                            if tag not in lead.tags:
                                lead.tags.append(tag)
                            if not lead.title or lead.title == "Speaker":
                                lead.title = role.replace("-", " ").title()

                    if any(kw in bio_lower for kw in [
                        "ai", "machine learning", "ml", "llm", "deep learning",
                    ]):
                        if "ai-ml" not in lead.tags:
                            lead.tags.append("ai-ml")

                # Match company
                combined = f"{display_name} {bio}".lower()
                for company in ctx.company_names:
                    if company.lower() in combined:
                        lead.company_name = company
                        break

                lead.set_scraped_now()
                return lead

        except Exception as e:
            logger.debug(f"SpeakerDeck profile scrape failed for {username}: {e}")
            return None

    # ------------------------------------------------------------------
    # Query construction
    # ------------------------------------------------------------------

    def _build_ddg_queries(self, ctx: SearchContext) -> list[str]:
        """Build DuckDuckGo dork queries for SpeakerDeck profiles."""
        queries: list[str] = []

        for company in ctx.company_names[:10]:
            queries.append(f'site:speakerdeck.com "{company}"')

        for kw in ctx.keywords:
            queries.append(f'site:speakerdeck.com "{kw}"')

        return queries
