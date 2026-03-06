"""HackerNoon scraper — discovers tech author profiles and bios.

HackerNoon (hackernoon.com) is a tech media platform where authors
publish articles. This scraper uses Playwright to search for authors
and extract profile information including name, bio, and social links.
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

HACKERNOON_BASE = "https://hackernoon.com"

# Pattern for HackerNoon author profile URLs
HACKERNOON_PROFILE_RE = re.compile(
    r"(?:https?://)?(?:www\.)?hackernoon\.com/u/([a-zA-Z0-9_-]+)"
)

# Person name pattern
NAME_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3}$")

# Role keywords for tagging
ROLE_KEYWORDS = [
    "founder", "co-founder", "cofounder", "ceo", "cto", "coo",
    "vp", "director", "head of", "chief", "president",
    "entrepreneur", "investor", "advisor", "engineer",
    "developer", "architect", "writer", "journalist",
]


class HackerNoonScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "hackernoon"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.NEWS_MEDIA

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        seen_authors: set[str] = set()

        # Strategy 1: Search HackerNoon for articles by keywords
        queries = list(ctx.keywords)
        for company in ctx.company_names:
            if company not in queries:
                queries.append(company)

        for query in queries[:10]:
            async for lead in self._search_articles(query, ctx, seen_authors):
                yield lead

        # Strategy 2: DuckDuckGo site-search for author profiles
        ddg_queries = self._build_ddg_queries(ctx)
        for query in ddg_queries:
            async for lead in self._search_ddg(query, ctx, seen_authors):
                yield lead

    # ------------------------------------------------------------------
    # HackerNoon search
    # ------------------------------------------------------------------

    async def _search_articles(
        self, query: str, ctx: SearchContext, seen_authors: set[str]
    ) -> AsyncIterator[Lead]:
        """Search HackerNoon for articles and extract author info."""
        search_url = f"{HACKERNOON_BASE}/search?query={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(
                    search_url, wait_until="domcontentloaded", timeout=25000
                )
                await asyncio.sleep(3)

                html = await page.content()
                if "captcha" in html.lower() or "access denied" in html.lower():
                    logger.warning("HackerNoon access issue detected")
                    return

                # Parse article results
                article_cards = await page.query_selector_all(
                    'article, div[class*="story-card"], '
                    'div[class*="post-card"], li[class*="story"]'
                )

                if not article_cards:
                    article_cards = await page.query_selector_all(
                        'div[class*="search-result"], '
                        'a[href*="hackernoon.com/"]'
                    )

                author_urls: list[str] = []

                for card in article_cards[:20]:
                    try:
                        # Find author link
                        author_el = await card.query_selector(
                            'a[href*="/u/"], a[class*="author"], '
                            'span[class*="author"] a'
                        )
                        if not author_el:
                            continue

                        author_name = (await author_el.inner_text()).strip()
                        author_href = await author_el.get_attribute("href") or ""

                        if not author_name or len(author_name) < 2:
                            continue

                        # Extract username
                        username = ""
                        if "/u/" in author_href:
                            match = re.search(r"/u/([a-zA-Z0-9_-]+)", author_href)
                            if match:
                                username = match.group(1)

                        dedup_key = (username or author_name).lower()
                        if dedup_key in seen_authors:
                            continue
                        seen_authors.add(dedup_key)

                        # Get article title for context
                        article_title = ""
                        title_el = await card.query_selector(
                            "h2 a, h3 a, a[class*='title']"
                        )
                        if title_el:
                            article_title = (await title_el.inner_text()).strip()

                        lead = Lead(
                            full_name=author_name,
                            title="Tech Writer",
                            source_platforms=["hackernoon"],
                            tags=["news-media", "tech-writer", "hackernoon"],
                        )

                        parts = author_name.split(None, 1)
                        lead.first_name = parts[0] if parts else ""
                        lead.last_name = parts[1] if len(parts) > 1 else ""

                        if username:
                            profile_url = f"{HACKERNOON_BASE}/u/{username}"
                            lead.add_profile("hackernoon", profile_url, username)
                            author_urls.append(username)

                        lead.signals["article_title"] = article_title
                        lead.signals["search_query"] = query

                        # Match company
                        combined = f"{author_name} {article_title}".lower()
                        for company in ctx.company_names:
                            if company.lower() in combined:
                                lead.company_name = company
                                break

                        lead.set_scraped_now()
                        yield lead

                    except Exception as e:
                        logger.debug(f"Failed to parse HackerNoon card: {e}")

                # Enrich top authors by visiting profiles
                for username in author_urls[:5]:
                    enriched = await self._scrape_profile(username, ctx)
                    if enriched:
                        yield enriched

        except Exception as e:
            logger.warning(f"HackerNoon search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # DuckDuckGo site-search for author profiles
    # ------------------------------------------------------------------

    async def _search_ddg(
        self, query: str, ctx: SearchContext, seen_authors: set[str]
    ) -> AsyncIterator[Lead]:
        """Search DuckDuckGo for HackerNoon author profiles."""
        url = f"https://duckduckgo.com/?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if "captcha" in html.lower() or "not a robot" in html.lower():
                    logger.warning("DuckDuckGo CAPTCHA during HackerNoon search")
                    return

                results = await page.query_selector_all("[data-result]")
                if not results:
                    results = await page.query_selector_all(
                        ".result__body, .results .result"
                    )

                for result in results[:15]:
                    try:
                        link_el = await result.query_selector("a[href]")
                        if not link_el:
                            continue

                        href = await link_el.get_attribute("href") or ""
                        title = await link_el.inner_text()

                        if "hackernoon.com/u/" not in href:
                            continue

                        match = HACKERNOON_PROFILE_RE.search(href)
                        if not match:
                            continue

                        username = match.group(1).lower()
                        if username in seen_authors:
                            continue
                        seen_authors.add(username)

                        snippet_el = await result.query_selector(
                            ".result__snippet, .result__body"
                        )
                        snippet = await snippet_el.inner_text() if snippet_el else ""

                        # Extract name from title
                        display_name = re.sub(
                            r"\s*[-\u2013|/]\s*(?:HackerNoon|Hacker Noon).*$",
                            "", title, flags=re.I,
                        ).strip()

                        lead = Lead(
                            full_name=display_name if display_name else username,
                            title="Tech Writer",
                            bio=snippet[:500] if snippet else "",
                            source_platforms=["hackernoon"],
                            tags=["news-media", "tech-writer", "hackernoon"],
                        )

                        parts = lead.full_name.split(None, 1)
                        lead.first_name = parts[0] if parts else ""
                        lead.last_name = parts[1] if len(parts) > 1 else ""

                        profile_url = f"{HACKERNOON_BASE}/u/{username}"
                        lead.add_profile("hackernoon", profile_url, username)

                        # Tags from snippet
                        self._tag_from_bio(snippet, lead)

                        lead.set_scraped_now()
                        yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.warning(f"DDG HackerNoon search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Profile page scraping
    # ------------------------------------------------------------------

    async def _scrape_profile(
        self, username: str, ctx: SearchContext
    ) -> Lead | None:
        """Scrape a HackerNoon author profile page."""
        profile_url = f"{HACKERNOON_BASE}/u/{username}"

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

                # Bio / description
                bio = ""
                bio_el = await page.query_selector(
                    'p[class*="bio"], div[class*="bio"], '
                    'p[class*="description"], span[class*="bio"]'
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

                # Story count
                story_count = 0
                stories_el = await page.query_selector(
                    'span[class*="stories"], span[class*="count"]'
                )
                if stories_el:
                    s_text = (await stories_el.inner_text()).strip()
                    s_match = re.search(r"(\d+)", s_text)
                    if s_match:
                        story_count = int(s_match.group(1))

                # Followers
                followers = 0
                followers_el = await page.query_selector(
                    'span[class*="followers"], div[class*="follower"] span'
                )
                if followers_el:
                    f_text = (await followers_el.inner_text()).strip()
                    f_match = re.search(r"([\d,]+)", f_text.replace(",", ""))
                    if f_match:
                        followers = int(f_match.group(1))

                # Social links
                social_links: dict[str, str] = {}
                link_els = await page.query_selector_all(
                    'a[href*="twitter.com"], a[href*="x.com"], '
                    'a[href*="linkedin.com"], a[href*="github.com"], '
                    'div[class*="social"] a, div[class*="links"] a'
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
                    display_name = username

                lead = Lead(
                    full_name=display_name,
                    title="Tech Writer",
                    location=location,
                    bio=bio[:500] if bio else "",
                    source_platforms=["hackernoon"],
                    tags=["news-media", "tech-writer", "hackernoon"],
                )

                parts = display_name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                lead.add_profile("hackernoon", profile_url, username)

                # Social profiles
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

                lead.signals["hackernoon_stories"] = story_count
                lead.signals["hackernoon_followers"] = followers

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
            logger.debug(f"HackerNoon profile scrape failed for {username}: {e}")
            return None

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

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
                if not lead.title or lead.title == "Tech Writer":
                    lead.title = role.replace("-", " ").title()

        if any(kw in bio_lower for kw in [
            "ai", "machine learning", "ml", "llm", "deep learning",
            "artificial intelligence",
        ]):
            if "ai-ml" not in lead.tags:
                lead.tags.append("ai-ml")

        # Tech specializations
        specializations = [
            ("blockchain", ["blockchain", "web3", "crypto", "defi"]),
            ("cloud", ["cloud", "aws", "azure", "gcp"]),
            ("devops", ["devops", "kubernetes", "docker"]),
            ("security", ["security", "cybersecurity", "infosec"]),
            ("data-science", ["data science", "data engineering"]),
            ("frontend", ["frontend", "front-end", "react", "vue"]),
            ("backend", ["backend", "back-end"]),
            ("mobile", ["mobile", "ios", "android", "flutter"]),
        ]
        for tag, keywords in specializations:
            if any(kw in bio_lower for kw in keywords):
                if tag not in lead.tags:
                    lead.tags.append(tag)

    # ------------------------------------------------------------------
    # Query construction
    # ------------------------------------------------------------------

    def _build_ddg_queries(self, ctx: SearchContext) -> list[str]:
        """Build DuckDuckGo dork queries for HackerNoon author profiles."""
        queries: list[str] = []

        for company in ctx.company_names[:10]:
            queries.append(f'site:hackernoon.com/u/ "{company}"')

        for kw in ctx.keywords[:5]:
            queries.append(f'site:hackernoon.com/u/ "{kw}"')

        return queries
