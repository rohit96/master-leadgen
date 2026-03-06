"""Figma Community scraper — discovers designers via public profile pages.

Figma Community profiles are at ``figma.com/@username``. This scraper uses
Playwright to:
1. Search DuckDuckGo for ``site:figma.com/@`` profiles matching keywords.
2. Visit discovered profile pages to extract name, bio, follower count,
   and linked social profiles.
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

FIGMA_BASE = "https://www.figma.com"

# Pattern to extract Figma usernames from URLs
FIGMA_PROFILE_RE = re.compile(
    r"(?:https?://)?(?:www\.)?figma\.com/@([a-zA-Z0-9_.-]+)"
)

# Person name pattern
NAME_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3}$")

# Design role keywords
DESIGN_ROLES = [
    "designer", "ux designer", "ui designer", "product designer",
    "graphic designer", "visual designer", "interaction designer",
    "design lead", "head of design", "design director",
    "creative director", "art director", "design engineer",
]

# General role keywords
ROLE_KEYWORDS = [
    "founder", "co-founder", "cofounder", "ceo", "cto", "coo",
    "vp", "director", "head of", "chief", "president",
    "entrepreneur", "freelance",
]


class FigmaCommunityScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "figma_community"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.CREATIVE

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
        seen_usernames: set[str] = set()

        # Strategy 1: DuckDuckGo site-search for Figma profiles
        for query in queries:
            async for lead in self._search_ddg(query, ctx, seen_usernames):
                yield lead

        # Strategy 2: Scrape discovered profiles for richer data
        profiles_to_enrich = list(seen_usernames)[:15]
        for username in profiles_to_enrich:
            lead = await self._scrape_profile(username, ctx)
            if lead:
                yield lead

    # ------------------------------------------------------------------
    # DuckDuckGo site-search
    # ------------------------------------------------------------------

    async def _search_ddg(
        self, query: str, ctx: SearchContext, seen_usernames: set[str]
    ) -> AsyncIterator[Lead]:
        """Search DuckDuckGo for Figma Community profiles."""
        url = f"https://duckduckgo.com/?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if "captcha" in html.lower() or "not a robot" in html.lower():
                    logger.warning("DuckDuckGo CAPTCHA during Figma search")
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
                            title, href, snippet, ctx, seen_usernames
                        )
                        if lead:
                            yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.warning(f"DDG Figma search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Profile page scraping
    # ------------------------------------------------------------------

    async def _scrape_profile(
        self, username: str, ctx: SearchContext
    ) -> Lead | None:
        """Visit a Figma Community profile page for detailed data."""
        profile_url = f"{FIGMA_BASE}/@{username}"

        try:
            async with get_page() as page:
                await page.goto(
                    profile_url, wait_until="domcontentloaded", timeout=20000
                )
                await asyncio.sleep(3)

                html = await page.content()

                # Extract display name
                display_name = ""
                name_el = await page.query_selector(
                    'h1, span[class*="profile_name"], '
                    'div[class*="profileHeader"] h1'
                )
                if name_el:
                    display_name = (await name_el.inner_text()).strip()

                # Bio / description
                bio = ""
                bio_el = await page.query_selector(
                    'p[class*="bio"], div[class*="bio"], '
                    'span[class*="description"], '
                    'meta[name="description"]'
                )
                if bio_el:
                    tag_name = await bio_el.evaluate("el => el.tagName")
                    if tag_name.lower() == "meta":
                        bio = await bio_el.get_attribute("content") or ""
                    else:
                        bio = (await bio_el.inner_text()).strip()

                # Location
                location = ""
                loc_el = await page.query_selector(
                    'span[class*="location"], div[class*="location"]'
                )
                if loc_el:
                    location = (await loc_el.inner_text()).strip()

                # Followers / following counts
                followers = 0
                following = 0
                stat_els = await page.query_selector_all(
                    'span[class*="stat"], span[class*="count"], '
                    'div[class*="follower"] span'
                )
                for stat_el in stat_els:
                    stat_text = (await stat_el.inner_text()).strip().lower()
                    num_match = re.search(r"([\d,]+)", stat_text.replace(",", ""))
                    if num_match:
                        num = int(num_match.group(1))
                        if "follower" in stat_text:
                            followers = num
                        elif "following" in stat_text:
                            following = num

                # File/plugin count
                files_count = 0
                files_el = await page.query_selector(
                    'span[class*="file"], div[class*="resource"] span'
                )
                if files_el:
                    files_text = (await files_el.inner_text()).strip()
                    num_match = re.search(r"([\d,]+)", files_text.replace(",", ""))
                    if num_match:
                        files_count = int(num_match.group(1))

                if not display_name:
                    return None

                lead = Lead(
                    full_name=display_name,
                    title="Designer",
                    location=location,
                    bio=bio[:500] if bio else "",
                    source_platforms=["figma_community"],
                    tags=["creative", "designer", "figma"],
                )

                parts = display_name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                lead.add_profile("figma", profile_url, username)

                lead.signals["figma_followers"] = followers
                lead.signals["figma_following"] = following
                lead.signals["figma_files"] = files_count

                # Tags from bio
                self._tag_from_bio(bio, lead)

                # Match company
                combined = f"{display_name} {bio}".lower()
                for company in ctx.company_names:
                    if company.lower() in combined:
                        lead.company_name = company
                        break

                # Extract links from bio
                self._extract_links(bio, lead)

                lead.set_scraped_now()
                return lead

        except Exception as e:
            logger.debug(f"Figma profile scrape failed for @{username}: {e}")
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
        seen_usernames: set[str],
    ) -> Lead | None:
        """Parse a DuckDuckGo result pointing to a Figma profile."""
        if "figma.com/@" not in url:
            return None

        handle_match = FIGMA_PROFILE_RE.search(url)
        if not handle_match:
            return None

        username = handle_match.group(1).lower()
        if username in seen_usernames or len(username) < 2:
            return None
        seen_usernames.add(username)

        lead = Lead(
            source_platforms=["figma_community"],
            tags=["creative", "designer", "figma"],
        )

        # Extract name from title
        display_name = re.sub(
            r"\s*[-\u2013|/]\s*(?:Figma|Figma Community).*$", "", title, flags=re.I
        ).strip()
        display_name = re.sub(r"\s*\(@?[\w.-]+\).*$", "", display_name).strip()

        if display_name:
            lead.full_name = display_name
            parts = display_name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

        lead.title = "Designer"
        lead.bio = snippet[:500] if snippet else ""

        profile_url = f"{FIGMA_BASE}/@{username}"
        lead.add_profile("figma", profile_url, username)

        # Match company
        combined = (title + " " + snippet).lower()
        for company in ctx.company_names:
            if company.lower() in combined:
                lead.company_name = company
                break

        self._tag_from_bio(snippet, lead)
        lead.set_scraped_now()
        return lead

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _tag_from_bio(bio: str, lead: Lead) -> None:
        """Add role/skill tags based on bio content."""
        if not bio:
            return
        bio_lower = bio.lower()

        # Design specializations
        specializations = [
            ("ui-ux", ["ui", "ux", "user interface", "user experience"]),
            ("product-design", ["product design", "product designer"]),
            ("branding", ["brand", "branding", "identity"]),
            ("illustration", ["illustrat"]),
            ("motion-design", ["motion", "animation"]),
            ("web-design", ["web design"]),
            ("mobile-design", ["mobile design", "app design"]),
            ("design-systems", ["design system"]),
            ("icon-design", ["icon"]),
        ]
        for tag, keywords in specializations:
            if any(kw in bio_lower for kw in keywords):
                if tag not in lead.tags:
                    lead.tags.append(tag)

        # General roles
        for role in ROLE_KEYWORDS:
            if role in bio_lower:
                tag = role.replace(" ", "-")
                if tag not in lead.tags:
                    lead.tags.append(tag)
                if not lead.title or lead.title == "Designer":
                    lead.title = role.replace("-", " ").title()

        # Specific design roles
        for role in DESIGN_ROLES:
            if role in bio_lower:
                if not lead.title or lead.title == "Designer":
                    lead.title = role.title()

        if "freelance" in bio_lower:
            if "freelance" not in lead.tags:
                lead.tags.append("freelance")
            if "available-for-hire" not in lead.tags:
                lead.tags.append("available-for-hire")

    @staticmethod
    def _extract_links(text: str, lead: Lead) -> None:
        """Extract social profile URLs from text."""
        if not text:
            return

        li_match = re.search(
            r"(?:https?://)?(?:www\.)?linkedin\.com/in/([a-zA-Z0-9_-]+)", text
        )
        if li_match:
            lead.add_profile(
                "linkedin",
                f"https://linkedin.com/in/{li_match.group(1)}",
                li_match.group(1),
            )

        gh_match = re.search(
            r"(?:https?://)?(?:www\.)?github\.com/([a-zA-Z0-9_-]+)", text
        )
        if gh_match:
            lead.add_profile(
                "github",
                f"https://github.com/{gh_match.group(1)}",
                gh_match.group(1),
            )

        tw_match = re.search(
            r"(?:https?://)?(?:www\.)?(?:twitter\.com|x\.com)/([a-zA-Z0-9_]+)", text
        )
        if tw_match:
            lead.add_profile(
                "twitter",
                f"https://x.com/{tw_match.group(1)}",
                tw_match.group(1),
            )

        dribbble_match = re.search(
            r"(?:https?://)?(?:www\.)?dribbble\.com/([a-zA-Z0-9_-]+)", text
        )
        if dribbble_match:
            lead.add_profile(
                "dribbble",
                f"https://dribbble.com/{dribbble_match.group(1)}",
                dribbble_match.group(1),
            )

        url_match = re.search(
            r"https?://(?!(?:figma|twitter|x|linkedin|github|dribbble)\.)"
            r"[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}",
            text,
        )
        if url_match and not lead.company_domain:
            lead.company_domain = url_match.group(0)

    # ------------------------------------------------------------------
    # Query construction
    # ------------------------------------------------------------------

    def _build_queries(self, ctx: SearchContext) -> list[str]:
        """Build DuckDuckGo dork queries for Figma profiles."""
        queries: list[str] = []

        for company in ctx.company_names[:10]:
            queries.append(f'site:figma.com/@ "{company}"')

        for kw in ctx.keywords:
            queries.append(f'site:figma.com/@ "{kw}"')

        # Add design-specific keywords
        for kw in ctx.keywords[:3]:
            queries.append(f'site:figma.com/@ "{kw}" designer')

        return queries
