"""Threads by Meta scraper — discovers profiles via browser-based search.

Threads (threads.net) by Meta does not expose a public API for search.
This scraper uses Playwright to:
1. Search via DuckDuckGo ``site:threads.net`` dorking.
2. Visit discovered profile pages to extract bio, follower data, and links.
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

# Pattern for Threads profile URLs
THREADS_PROFILE_RE = re.compile(
    r"(?:https?://)?(?:www\.)?threads\.net/@([a-zA-Z0-9_.]+)"
)

# Person name pattern
NAME_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3}$")

# Role keywords for tagging
ROLE_KEYWORDS = [
    "founder", "co-founder", "cofounder", "ceo", "cto", "coo",
    "vp", "director", "head of", "chief", "president",
    "entrepreneur", "investor", "advisor",
]


class ThreadsMetaScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "threads_meta"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.SOCIAL

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = self._build_queries(ctx)
        seen_handles: set[str] = set()

        for query in queries:
            async for lead in self._search_ddg(query, ctx, seen_handles):
                yield lead

    # ------------------------------------------------------------------
    # DuckDuckGo site-search for Threads profiles
    # ------------------------------------------------------------------

    async def _search_ddg(
        self, query: str, ctx: SearchContext, seen_handles: set[str]
    ) -> AsyncIterator[Lead]:
        """Run a DuckDuckGo search targeting threads.net profiles."""
        url = f"https://duckduckgo.com/?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()

                # Check for CAPTCHA
                if "captcha" in html.lower() or "not a robot" in html.lower():
                    logger.warning("DuckDuckGo CAPTCHA during Threads search, skipping")
                    return

                # Parse result blocks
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
                            title, href, snippet, ctx, seen_handles
                        )
                        if lead:
                            yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.warning(f"DDG Threads search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Profile page scraping
    # ------------------------------------------------------------------

    async def _scrape_profile(
        self, handle: str, ctx: SearchContext
    ) -> Lead | None:
        """Visit a Threads profile page to extract detailed data."""
        profile_url = f"https://www.threads.net/@{handle}"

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
                    'h1, span[class*="ProfileName"], '
                    'div[class*="header"] span[dir="auto"]'
                )
                if name_el:
                    display_name = (await name_el.inner_text()).strip()

                # Extract bio
                bio = ""
                bio_el = await page.query_selector(
                    'div[class*="biographyText"], '
                    'span[class*="biography"], '
                    'meta[name="description"]'
                )
                if bio_el:
                    tag_name = await bio_el.evaluate("el => el.tagName")
                    if tag_name.lower() == "meta":
                        bio = await bio_el.get_attribute("content") or ""
                    else:
                        bio = (await bio_el.inner_text()).strip()

                # Followers count from meta or page text
                followers = 0
                followers_el = await page.query_selector(
                    'span[class*="followers"], '
                    'a[href*="followers"] span'
                )
                if followers_el:
                    ftext = (await followers_el.inner_text()).strip()
                    followers = self._parse_stat(ftext)

                if not display_name:
                    return None

                lead = Lead(source_platforms=["threads_meta"])
                lead.full_name = display_name
                lead.bio = bio[:500] if bio else ""
                lead.add_profile("threads", profile_url, handle)

                # Parse name
                if display_name:
                    parts = display_name.split(None, 1)
                    lead.first_name = parts[0] if parts else ""
                    lead.last_name = parts[1] if len(parts) > 1 else ""

                lead.signals["threads_followers"] = followers
                lead.signals["threads_handle"] = handle

                # Tags from bio
                self._tag_from_bio(bio, lead)

                # Match company
                combined = f"{display_name} {bio}".lower()
                for company in ctx.company_names:
                    if company.lower() in combined:
                        lead.company_name = company
                        break

                lead.set_scraped_now()
                return lead

        except Exception as e:
            logger.debug(f"Threads profile scrape failed for @{handle}: {e}")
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
        seen_handles: set[str],
    ) -> Lead | None:
        """Parse a DuckDuckGo result pointing to a Threads profile."""
        # Only keep threads.net profile URLs
        if "threads.net/@" not in url and "threads.net/" not in url:
            return None

        handle_match = THREADS_PROFILE_RE.search(url)
        if not handle_match:
            return None

        handle = handle_match.group(1).lower()

        # Skip non-profile pages
        skip_handles = {"login", "signup", "explore", "search", "settings", "about"}
        if handle in skip_handles or len(handle) < 2:
            return None

        if handle in seen_handles:
            return None
        seen_handles.add(handle)

        lead = Lead(source_platforms=["threads_meta"])

        # Extract name from title
        # Common patterns: "Name (@handle) on Threads", "Name • Threads"
        display_name = self._extract_name_from_title(title)
        if display_name:
            lead.full_name = display_name

        lead.bio = snippet[:500] if snippet else ""

        profile_url = f"https://www.threads.net/@{handle}"
        lead.add_profile("threads", profile_url, handle)

        # Parse first/last name
        if lead.full_name:
            parts = lead.full_name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

        # Match company
        combined_text = (title + " " + snippet).lower()
        for company in ctx.company_names:
            if company.lower() in combined_text:
                lead.company_name = company
                break

        # Tags
        self._tag_from_bio(snippet, lead)

        lead.signals["threads_handle"] = handle
        lead.set_scraped_now()
        return lead

    @staticmethod
    def _extract_name_from_title(title: str) -> str:
        """Pull a display name from a search result title."""
        # Remove trailing platform labels
        cleaned = re.sub(
            r"\s*[\(/]\s*@[\w.]+\s*[\)/]?\s*[/\-\u2013|]\s*(?:Threads).*$",
            "", title, flags=re.I,
        )
        cleaned = re.sub(r"\s+on\s+Threads.*$", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*[/\-\u2013\u2022|]\s*Threads.*$", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*\(@[\w.]+\).*$", "", cleaned)
        cleaned = cleaned.strip()

        if NAME_RE.match(cleaned):
            return cleaned

        # Try prefix before parenthetical
        parts = re.split(r"\s*[\(\[]", cleaned)
        candidate = parts[0].strip()
        if NAME_RE.match(candidate):
            return candidate

        return cleaned if len(cleaned.split()) <= 4 else ""

    @staticmethod
    def _tag_from_bio(bio: str, lead: Lead) -> None:
        """Add role tags based on bio content."""
        if not bio:
            return
        bio_lower = bio.lower()
        for role in ROLE_KEYWORDS:
            if role in bio_lower:
                tag = role.replace(" ", "-")
                if tag not in lead.tags:
                    lead.tags.append(tag)
                if not lead.title:
                    lead.title = role.replace("-", " ").title()

        if any(kw in bio_lower for kw in ["ai", "machine learning", "ml", "llm"]):
            if "ai-ml" not in lead.tags:
                lead.tags.append("ai-ml")

    @staticmethod
    def _parse_stat(text: str) -> int:
        """Parse stat strings like '1.2K', '350', '2.5M'."""
        text = text.strip().replace(",", "")
        multiplier = 1
        if text.upper().endswith("K"):
            multiplier = 1_000
            text = text[:-1]
        elif text.upper().endswith("M"):
            multiplier = 1_000_000
            text = text[:-1]
        try:
            return int(float(text) * multiplier)
        except ValueError:
            return 0

    # ------------------------------------------------------------------
    # Query construction
    # ------------------------------------------------------------------

    def _build_queries(self, ctx: SearchContext) -> list[str]:
        """Build DuckDuckGo dork queries targeting Threads profiles."""
        queries: list[str] = []
        roles = ctx.target_roles or ["founder", "ceo", "cto"]

        for company in ctx.company_names[:10]:
            for role in roles[:3]:
                queries.append(f'site:threads.net "{company}" "{role}"')

        for kw in ctx.keywords:
            queries.append(f'site:threads.net "{kw}"')

        return queries
