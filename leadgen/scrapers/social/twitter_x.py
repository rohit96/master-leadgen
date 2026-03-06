"""Twitter/X scraper — discovers people via DuckDuckGo dorking and Nitter proxies.

Twitter requires login for most interactions, so this scraper uses two
bypass strategies:
1. DuckDuckGo site-search: ``site:twitter.com "{company}" "{role}"``
2. Nitter instances: public Twitter mirrors that expose profiles without auth.

Both paths avoid direct Twitter API calls and authentication requirements.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.net.captcha_detector import detect_captcha
from leadgen.net.http_client import fetch
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

# Nitter instances to try (public Twitter mirrors, checked in order)
NITTER_INSTANCES = [
    "https://nitter.privacydev.net",
    "https://nitter.poast.org",
    "https://nitter.hostux.net",
    "https://nitter.woodland.cafe",
]

# Pattern to extract Twitter handles from URLs
TWITTER_HANDLE_RE = re.compile(
    r"(?:twitter\.com|x\.com)/(@?[A-Za-z0-9_]{1,15})(?:\?|/|$)"
)

# Pattern to detect likely person names (2-4 capitalized words)
NAME_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3}$")


class TwitterXScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "twitter_x"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.SOCIAL

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)  # Conservative: 5 searches per minute

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = self._build_queries(ctx)
        seen_handles: set[str] = set()

        # --- Strategy 1: DuckDuckGo site-search ---
        for query in queries:
            async for lead in self._search_ddg(query, ctx, seen_handles):
                yield lead

        # --- Strategy 2: Nitter profile lookups for discovered handles ---
        handles_to_enrich = list(seen_handles)[:20]  # Cap enrichment volume
        limiter = RateLimiter(10, 60.0)
        for handle in handles_to_enrich:
            lead = await self._fetch_nitter_profile(handle, ctx, limiter)
            if lead:
                yield lead

    # ------------------------------------------------------------------
    # DuckDuckGo site-search
    # ------------------------------------------------------------------

    async def _search_ddg(
        self, query: str, ctx: SearchContext, seen_handles: set[str]
    ) -> AsyncIterator[Lead]:
        """Run a DuckDuckGo search and parse Twitter profile results."""
        url = f"https://duckduckgo.com/?q={quote_plus(query)}"
        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("DuckDuckGo CAPTCHA during Twitter search, skipping")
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

                        lead = self._parse_ddg_result(
                            title, href, snippet, ctx, seen_handles
                        )
                        if lead:
                            yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.warning(f"DDG Twitter search failed for '{query}': {e}")

    def _parse_ddg_result(
        self,
        title: str,
        url: str,
        snippet: str,
        ctx: SearchContext,
        seen_handles: set[str],
    ) -> Lead | None:
        """Extract a Lead from a single DuckDuckGo search result pointing to Twitter."""
        # Only keep results that are actual twitter/x profile URLs
        is_twitter = any(
            domain in url
            for domain in ("twitter.com/", "x.com/")
        )
        if not is_twitter:
            return None

        # Skip non-profile pages (status, hashtag, explore, etc.)
        if re.search(r"/(status|hashtag|explore|search|i/)\b", url):
            return None

        handle_match = TWITTER_HANDLE_RE.search(url)
        if not handle_match:
            return None

        handle = handle_match.group(1).lstrip("@").lower()

        # Skip obvious non-person accounts
        skip_handles = {
            "home", "login", "signup", "explore", "search",
            "settings", "notifications", "messages", "i",
        }
        if handle in skip_handles or len(handle) < 2:
            return None

        if handle in seen_handles:
            return None
        seen_handles.add(handle)

        lead = Lead(source_platforms=["twitter_x"])

        # Extract display name from title (often "Display Name (@handle)")
        name_from_title = self._extract_name_from_title(title)
        if name_from_title:
            lead.full_name = name_from_title

        lead.bio = snippet[:500] if snippet else ""

        # Profile URL — normalise to x.com
        profile_url = f"https://x.com/{handle}"
        lead.add_profile("twitter", profile_url, handle)

        # Parse first/last name
        if lead.full_name:
            parts = lead.full_name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

        # Match company from context
        combined_text = (title + " " + snippet).lower()
        for company in ctx.company_names:
            if company.lower() in combined_text:
                lead.company_name = company
                break

        # Detect roles from snippet/title
        for role in ["founder", "co-founder", "ceo", "cto", "coo", "vp", "director"]:
            if role in combined_text:
                lead.tags.append(role)
                if not lead.title:
                    lead.title = role.replace("-", " ").title()

        # Must have at least a handle to be useful
        if not handle:
            return None

        return lead

    @staticmethod
    def _extract_name_from_title(title: str) -> str:
        """Pull a display name from a DDG result title.

        Common patterns:
        - "John Smith (@johnsmith) / X"
        - "John Smith (@johnsmith) - X"
        - "John Smith on X"
        """
        # Remove trailing platform labels
        cleaned = re.sub(
            r"\s*[\(/]\s*@\w+\s*[\)/]?\s*[/\-–|]\s*(?:X|Twitter).*$",
            "",
            title,
            flags=re.I,
        )
        cleaned = re.sub(r"\s+on\s+(?:X|Twitter).*$", "", cleaned, flags=re.I)
        cleaned = re.sub(r"\s*[/\-–|]\s*(?:X|Twitter).*$", "", cleaned, flags=re.I)
        cleaned = cleaned.strip()

        # Validate that what remains looks like a person name
        if NAME_RE.match(cleaned):
            return cleaned

        # Try extracting just the parenthetical-free prefix
        parts = re.split(r"\s*[\(\[]", cleaned)
        candidate = parts[0].strip()
        if NAME_RE.match(candidate):
            return candidate

        return cleaned if len(cleaned.split()) <= 4 else ""

    # ------------------------------------------------------------------
    # Nitter enrichment
    # ------------------------------------------------------------------

    async def _fetch_nitter_profile(
        self, handle: str, ctx: SearchContext, limiter: RateLimiter
    ) -> Lead | None:
        """Try public Nitter instances to fetch a Twitter profile without auth."""
        for instance in NITTER_INSTANCES:
            url = f"{instance}/{handle}"
            try:
                resp = await fetch(url, rate_limiter=limiter, max_retries=1)
                if resp.status_code != 200:
                    continue

                html = resp.text
                lead = self._parse_nitter_html(html, handle, ctx)
                if lead:
                    return lead

            except Exception:
                continue  # Try next instance

        return None

    def _parse_nitter_html(
        self, html: str, handle: str, ctx: SearchContext
    ) -> Lead | None:
        """Parse a Nitter profile page for lead data."""
        try:
            from bs4 import BeautifulSoup
        except ImportError:
            logger.debug("BeautifulSoup not available for Nitter parsing")
            return None

        soup = BeautifulSoup(html, "lxml")

        # Display name
        name_el = soup.select_one(".profile-card-fullname, .profile-card .fullname")
        display_name = name_el.get_text(strip=True) if name_el else ""

        # Bio
        bio_el = soup.select_one(".profile-card-bio, .profile-bio p")
        bio = bio_el.get_text(strip=True) if bio_el else ""

        # Location
        loc_el = soup.select_one(".profile-location, .profile-card-extra .location")
        location = loc_el.get_text(strip=True) if loc_el else ""

        # Website
        website_el = soup.select_one(".profile-website a, .profile-card-extra .website a")
        website = ""
        if website_el:
            website = website_el.get("href", "") or website_el.get_text(strip=True)

        # Stats
        followers = 0
        following = 0
        stat_items = soup.select(".profile-stat-num, .profile-statlist .stat-num")
        if len(stat_items) >= 3:
            # Order is typically: tweets, following, followers
            try:
                following = self._parse_stat(stat_items[1].get_text(strip=True))
                followers = self._parse_stat(stat_items[2].get_text(strip=True))
            except (ValueError, IndexError):
                pass

        if not display_name:
            return None

        lead = Lead(
            full_name=display_name,
            bio=bio[:500],
            location=location,
            source_platforms=["twitter_x"],
        )

        profile_url = f"https://x.com/{handle}"
        lead.add_profile("twitter", profile_url, handle)

        # Parse name parts
        parts = display_name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Website as domain
        if website:
            lead.company_domain = website
            if "linkedin.com/in/" in website:
                lead.add_profile("linkedin", website)

        # Signals
        lead.signals["twitter_followers"] = followers
        lead.signals["twitter_following"] = following

        # Match company
        combined = (display_name + " " + bio).lower()
        for company in ctx.company_names:
            if company.lower() in combined:
                lead.company_name = company
                break

        # Tags from bio
        bio_lower = bio.lower()
        for tag in ["founder", "co-founder", "ceo", "cto", "coo", "investor",
                     "entrepreneur", "advisor"]:
            if tag in bio_lower:
                lead.tags.append(tag)
                if not lead.title:
                    lead.title = tag.replace("-", " ").title()

        if any(kw in bio_lower for kw in ["ai", "machine learning", "ml", "llm"]):
            lead.tags.append("ai-ml")

        return lead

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
        """Build DuckDuckGo dork queries targeting Twitter profiles."""
        queries: list[str] = []
        roles = ctx.target_roles or ["founder", "ceo", "cto"]

        for company in ctx.company_names[:10]:
            for role in roles[:3]:
                queries.append(
                    f'site:twitter.com "{company}" "{role}"'
                )
                queries.append(
                    f'site:x.com "{company}" "{role}"'
                )

        for kw in ctx.keywords:
            queries.append(f'site:twitter.com "{kw}"')
            queries.append(f'site:x.com "{kw}"')

        return queries
