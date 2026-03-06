"""Sessionize scraper — discovers conference speakers and their profiles.

Sessionize (sessionize.com) is a speaker submission platform used by
many tech conferences. This scraper uses Playwright to search for
speaker profiles via DuckDuckGo dorking and scrape speaker profile pages.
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

SESSIONIZE_BASE = "https://sessionize.com"

# Pattern for Sessionize speaker profile URLs
SESSIONIZE_SPEAKER_RE = re.compile(
    r"(?:https?://)?(?:www\.)?sessionize\.com/([a-zA-Z0-9_.-]+)"
)

# Person name pattern
NAME_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3}$")

# Role keywords for tagging
ROLE_KEYWORDS = [
    "founder", "co-founder", "cofounder", "ceo", "cto", "coo",
    "vp", "director", "head of", "chief", "president",
    "entrepreneur", "investor", "advisor", "engineer",
    "developer", "architect", "advocate", "evangelist",
]


class SessionizeScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "sessionize"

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
        seen_speakers: set[str] = set()

        # Strategy 1: DuckDuckGo site-search for speaker profiles
        for query in queries:
            async for lead in self._search_ddg(query, ctx, seen_speakers):
                yield lead

        # Strategy 2: Scrape discovered profiles for richer data
        profiles_to_enrich = list(seen_speakers)[:15]
        for speaker_slug in profiles_to_enrich:
            lead = await self._scrape_profile(speaker_slug, ctx)
            if lead:
                yield lead

    # ------------------------------------------------------------------
    # DuckDuckGo site-search
    # ------------------------------------------------------------------

    async def _search_ddg(
        self, query: str, ctx: SearchContext, seen_speakers: set[str]
    ) -> AsyncIterator[Lead]:
        """Search DuckDuckGo for Sessionize speaker profiles."""
        url = f"https://duckduckgo.com/?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if "captcha" in html.lower() or "not a robot" in html.lower():
                    logger.warning("DuckDuckGo CAPTCHA during Sessionize search")
                    return

                results = await page.query_selector_all("[data-result]")
                if not results:
                    results = await page.query_selector_all(
                        ".result__body, .results .result"
                    )

                for result in results[:20]:
                    try:
                        link_el = await result.query_selector("a[href]")
                        if not link_el:
                            continue

                        href = await link_el.get_attribute("href") or ""
                        title = await link_el.inner_text()

                        snippet_el = await result.query_selector(
                            ".result__snippet, .result__body"
                        )
                        snippet = await snippet_el.inner_text() if snippet_el else ""

                        lead = self._parse_result(
                            title, href, snippet, ctx, seen_speakers
                        )
                        if lead:
                            yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.warning(f"DDG Sessionize search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Profile page scraping
    # ------------------------------------------------------------------

    async def _scrape_profile(
        self, speaker_slug: str, ctx: SearchContext
    ) -> Lead | None:
        """Scrape a Sessionize speaker profile page."""
        profile_url = f"{SESSIONIZE_BASE}/{speaker_slug}"

        try:
            async with get_page() as page:
                await page.goto(
                    profile_url, wait_until="domcontentloaded", timeout=20000
                )
                await asyncio.sleep(3)

                html = await page.content()

                # Display name
                display_name = ""
                name_el = await page.query_selector(
                    'h1, h2[class*="name"], div[class*="speaker-name"]'
                )
                if name_el:
                    display_name = (await name_el.inner_text()).strip()

                # Tagline / title
                tagline = ""
                tagline_el = await page.query_selector(
                    'p[class*="tagline"], span[class*="tagline"], '
                    'div[class*="subtitle"], h3[class*="title"]'
                )
                if tagline_el:
                    tagline = (await tagline_el.inner_text()).strip()

                # Bio
                bio = ""
                bio_el = await page.query_selector(
                    'div[class*="bio"], div[class*="about"], '
                    'p[class*="bio"], section[class*="bio"]'
                )
                if bio_el:
                    bio = (await bio_el.inner_text()).strip()

                # Location
                location = ""
                loc_el = await page.query_selector(
                    'span[class*="location"], div[class*="location"]'
                )
                if loc_el:
                    location = (await loc_el.inner_text()).strip()

                # Session count
                session_count = 0
                session_els = await page.query_selector_all(
                    'div[class*="session"], li[class*="session"], '
                    'article[class*="session"]'
                )
                session_count = len(session_els)

                # Social links
                social_links: dict[str, str] = {}
                link_els = await page.query_selector_all(
                    'a[href*="twitter.com"], a[href*="x.com"], '
                    'a[href*="linkedin.com"], a[href*="github.com"], '
                    'a[class*="social"] a, div[class*="links"] a'
                )
                for link_el in link_els:
                    href = await link_el.get_attribute("href") or ""
                    if "linkedin.com" in href:
                        social_links["linkedin"] = href
                    elif "twitter.com" in href or "x.com" in href:
                        social_links["twitter"] = href
                    elif "github.com" in href:
                        social_links["github"] = href

                if not display_name:
                    return None

                lead = Lead(
                    full_name=display_name,
                    title=tagline if tagline else "Conference Speaker",
                    location=location,
                    bio=bio[:500] if bio else "",
                    source_platforms=["sessionize"],
                    tags=["events", "speaker", "conference-speaker"],
                )

                parts = display_name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                lead.add_profile("sessionize", profile_url, speaker_slug)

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

                lead.signals["sessionize_sessions"] = session_count

                # Tags from bio and tagline
                combined_lower = f"{bio} {tagline}".lower()
                for role in ROLE_KEYWORDS:
                    if role in combined_lower:
                        tag = role.replace(" ", "-")
                        if tag not in lead.tags:
                            lead.tags.append(tag)

                if any(kw in combined_lower for kw in [
                    "ai", "machine learning", "ml", "llm", "deep learning",
                ]):
                    if "ai-ml" not in lead.tags:
                        lead.tags.append("ai-ml")

                # Match company
                combined = f"{display_name} {bio} {tagline}".lower()
                for company in ctx.company_names:
                    if company.lower() in combined:
                        lead.company_name = company
                        break

                lead.set_scraped_now()
                return lead

        except Exception as e:
            logger.debug(f"Sessionize profile scrape failed for {speaker_slug}: {e}")
            return None

    # ------------------------------------------------------------------
    # Result parsing
    # ------------------------------------------------------------------

    def _parse_result(
        self,
        title: str,
        url: str,
        snippet: str,
        ctx: SearchContext,
        seen_speakers: set[str],
    ) -> Lead | None:
        """Parse a DuckDuckGo result pointing to a Sessionize profile."""
        if "sessionize.com" not in url:
            return None

        # Skip non-profile pages (API, schedule, etc.)
        if any(skip in url for skip in ["/api/", "/schedule/", "/event/", "/app/"]):
            return None

        match = SESSIONIZE_SPEAKER_RE.search(url)
        if not match:
            return None

        slug = match.group(1).lower()
        # Skip common non-profile slugs
        skip_slugs = {
            "login", "signup", "about", "pricing", "contact",
            "terms", "privacy", "faq", "blog",
        }
        if slug in skip_slugs or len(slug) < 2:
            return None

        if slug in seen_speakers:
            return None
        seen_speakers.add(slug)

        lead = Lead(
            source_platforms=["sessionize"],
            tags=["events", "speaker", "conference-speaker"],
        )

        # Extract name from title
        display_name = re.sub(
            r"\s*[-\u2013|/]\s*(?:Sessionize).*$", "", title, flags=re.I
        ).strip()
        display_name = re.sub(r"\s*\|\s*.*$", "", display_name).strip()

        if display_name:
            lead.full_name = display_name
            parts = display_name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

        lead.title = "Conference Speaker"
        lead.bio = snippet[:500] if snippet else ""

        profile_url = f"{SESSIONIZE_BASE}/{slug}"
        lead.add_profile("sessionize", profile_url, slug)

        # Match company
        combined = (title + " " + snippet).lower()
        for company in ctx.company_names:
            if company.lower() in combined:
                lead.company_name = company
                break

        # Tags from snippet
        snippet_lower = snippet.lower() if snippet else ""
        for role in ROLE_KEYWORDS:
            if role in snippet_lower:
                tag = role.replace(" ", "-")
                if tag not in lead.tags:
                    lead.tags.append(tag)

        lead.set_scraped_now()
        return lead

    # ------------------------------------------------------------------
    # Query construction
    # ------------------------------------------------------------------

    def _build_queries(self, ctx: SearchContext) -> list[str]:
        """Build DuckDuckGo dork queries for Sessionize profiles."""
        queries: list[str] = []

        for company in ctx.company_names[:10]:
            queries.append(f'site:sessionize.com "{company}"')

        for kw in ctx.keywords:
            queries.append(f'site:sessionize.com "{kw}"')

        # Add speaker-specific searches
        roles = ctx.target_roles or ["founder", "cto", "engineer"]
        for role in roles[:3]:
            queries.append(f'site:sessionize.com "{role}"')

        return queries
