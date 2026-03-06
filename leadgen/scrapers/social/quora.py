"""Quora scraper — discovers leads via Google dorking for Quora profiles.

Quora profiles often reveal professional credentials, company affiliations,
and topical expertise.  Since Quora does not offer a public API and
aggressively gates content behind login walls, this scraper:

1. Uses Google dorking: ``site:quora.com/profile "{name}" "{company}"``
2. Visits discovered profile pages via Playwright to extract bio, credentials,
   and profile metadata.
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
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

# Pattern for plausible person names
NAME_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3}$")

# Pattern for Quora profile URLs
QUORA_PROFILE_RE = re.compile(
    r"(?:https?://)?(?:www\.)?quora\.com/profile/([A-Za-z0-9_-]+)"
)

# Role keywords
ROLE_KEYWORDS = [
    "founder", "co-founder", "cofounder", "ceo", "cto", "coo",
    "vp", "director", "head of", "chief", "president",
    "entrepreneur", "investor", "advisor", "partner",
]


class QuoraScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "quora"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.SOCIAL

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)  # Conservative: avoids Google and Quora rate limits

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = self._build_queries(ctx)
        seen_profiles: set[str] = set()

        for query in queries:
            async for lead in self._search_google(query, ctx, seen_profiles):
                yield lead

    # ------------------------------------------------------------------
    # Google dorking for Quora profiles
    # ------------------------------------------------------------------

    async def _search_google(
        self,
        query: str,
        ctx: SearchContext,
        seen_profiles: set[str],
    ) -> AsyncIterator[Lead]:
        """Run a Google search for Quora profile pages and extract results."""
        url = f"https://www.google.com/search?q={quote_plus(query)}&num=20"

        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("Google CAPTCHA during Quora search, skipping query")
                    return

                # Parse Google search results
                result_links = await page.query_selector_all("a[href]")

                profile_urls: list[str] = []
                for link in result_links:
                    href = await link.get_attribute("href") or ""
                    # Extract quora.com/profile/ URLs from Google results
                    if "quora.com/profile/" in href:
                        match = QUORA_PROFILE_RE.search(href)
                        if match:
                            profile_slug = match.group(1)
                            canonical = f"https://www.quora.com/profile/{profile_slug}"
                            if canonical not in seen_profiles:
                                seen_profiles.add(canonical)
                                profile_urls.append(canonical)

                # Also look in rendered result snippets for profile links
                result_blocks = await page.query_selector_all(
                    "#search .g, #rso .g, .tF2Cxc"
                )
                for block in result_blocks:
                    try:
                        link_el = await block.query_selector("a[href*='quora.com/profile']")
                        if not link_el:
                            continue
                        href = await link_el.get_attribute("href") or ""
                        match = QUORA_PROFILE_RE.search(href)
                        if match:
                            profile_slug = match.group(1)
                            canonical = f"https://www.quora.com/profile/{profile_slug}"
                            if canonical not in seen_profiles:
                                seen_profiles.add(canonical)
                                profile_urls.append(canonical)

                        # Try to extract a snippet-based lead even before visiting
                        title_el = await block.query_selector("h3")
                        title = await title_el.inner_text() if title_el else ""

                        snippet_el = await block.query_selector(
                            ".VwiC3b, .IsZvec, span.aCOpRe"
                        )
                        snippet = await snippet_el.inner_text() if snippet_el else ""

                        lead = self._parse_search_result(
                            title, canonical, snippet, ctx
                        )
                        if lead:
                            yield lead

                    except Exception:
                        continue

                # Visit discovered profile pages for richer data
                for profile_url in profile_urls[:10]:
                    lead = await self._scrape_profile_page(profile_url, ctx)
                    if lead:
                        yield lead

        except Exception as e:
            logger.warning(f"Google Quora search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Profile page scraping
    # ------------------------------------------------------------------

    async def _scrape_profile_page(
        self, profile_url: str, ctx: SearchContext
    ) -> Lead | None:
        """Visit a Quora profile page and extract lead data."""
        try:
            async with get_page() as page:
                await page.goto(
                    profile_url,
                    wait_until="domcontentloaded",
                    timeout=15000,
                )
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    logger.debug("Quora CAPTCHA on profile page")
                    return None

                # Check for login wall
                if self._is_login_walled(html):
                    # Try extracting from whatever is visible
                    return self._extract_from_partial_html(html, profile_url, ctx)

                # Extract profile data from the rendered page
                lead = await self._extract_profile_data(page, profile_url, ctx)
                return lead

        except Exception as e:
            logger.debug(f"Quora profile scrape failed for {profile_url}: {e}")
            return None

    async def _extract_profile_data(
        self, page, profile_url: str, ctx: SearchContext
    ) -> Lead | None:
        """Extract structured data from a fully rendered Quora profile page."""
        lead = Lead(source_platforms=["quora"])

        # Extract profile slug for username
        match = QUORA_PROFILE_RE.search(profile_url)
        username = match.group(1) if match else ""
        lead.add_profile("quora", profile_url, username)

        # --- Display name ---
        name = ""
        name_selectors = [
            ".ProfileNameAndSig .ui_qtext_bold",
            "h1",
            "[class*='ProfileName']",
            ".q-text.qu-bold",
            "span.qu-bold.qu-fontSize--larger",
        ]
        for selector in name_selectors:
            try:
                el = await page.query_selector(selector)
                if el:
                    candidate = await el.inner_text()
                    candidate = candidate.strip()
                    if candidate and len(candidate) > 1:
                        name = candidate
                        break
            except Exception:
                continue

        if not name:
            # Fallback: convert profile slug to name
            name = username.replace("-", " ").title() if username else ""

        lead.full_name = name

        # Parse first/last name
        if name:
            parts = name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

        # --- Credential / tagline ---
        credential = ""
        credential_selectors = [
            ".ProfileCredential .ui_qtext_rendered_qtext",
            "[class*='credential']",
            ".q-text.qu-color--gray",
            ".qu-fontSize--small.qu-color--gray_dark",
        ]
        for selector in credential_selectors:
            try:
                el = await page.query_selector(selector)
                if el:
                    candidate = await el.inner_text()
                    candidate = candidate.strip()
                    if candidate and len(candidate) > 2:
                        credential = candidate
                        break
            except Exception:
                continue

        # --- Bio / description ---
        bio = ""
        bio_selectors = [
            ".ProfileDescription",
            "[class*='description']",
            ".AnswerCount ~ div",
        ]
        for selector in bio_selectors:
            try:
                el = await page.query_selector(selector)
                if el:
                    candidate = await el.inner_text()
                    candidate = candidate.strip()
                    if candidate and len(candidate) > 5:
                        bio = candidate[:500]
                        break
            except Exception:
                continue

        # Combine credential + bio
        if credential and bio:
            lead.bio = f"{credential} | {bio}"
        elif credential:
            lead.bio = credential
        elif bio:
            lead.bio = bio

        # --- Follower / answer stats ---
        stat_selectors = [
            "[class*='FollowerCount']",
            ".stat",
            ".ProfileStat",
        ]
        for selector in stat_selectors:
            try:
                stats = await page.query_selector_all(selector)
                for stat in stats:
                    stat_text = await stat.inner_text()
                    stat_lower = stat_text.lower()
                    if "follower" in stat_lower:
                        count = self._parse_stat(stat_text)
                        lead.signals["quora_followers"] = count
                    elif "answer" in stat_lower:
                        count = self._parse_stat(stat_text)
                        lead.signals["quora_answers"] = count
            except Exception:
                continue

        # --- Topics / expertise ---
        topics: list[str] = []
        topic_selectors = [
            ".KnowledgeTopic",
            "[class*='topic']",
            ".TopicName",
        ]
        for selector in topic_selectors:
            try:
                topic_els = await page.query_selector_all(selector)
                for el in topic_els[:10]:
                    topic_text = await el.inner_text()
                    topic_text = topic_text.strip()
                    if topic_text:
                        topics.append(topic_text)
            except Exception:
                continue

        if topics:
            lead.signals["quora_topics"] = "; ".join(topics[:10])

        # --- Company and role detection from credential/bio ---
        combined_text = f"{credential} {bio} {name}".lower()

        for company in ctx.company_names:
            if company.lower() in combined_text:
                lead.company_name = company
                break

        for role in ROLE_KEYWORDS:
            if role in combined_text:
                tag = role.replace(" ", "-")
                if tag not in lead.tags:
                    lead.tags.append(tag)
                if not lead.title:
                    lead.title = role.replace("-", " ").title()

        # Attempt to extract company from credential text like "CEO at Acme"
        if credential and not lead.company_name:
            company_from_cred = self._extract_company_from_credential(credential)
            if company_from_cred:
                lead.company_name = company_from_cred

        if not lead.full_name and not username:
            return None

        return lead

    # ------------------------------------------------------------------
    # Fallback extraction (login-walled pages)
    # ------------------------------------------------------------------

    def _extract_from_partial_html(
        self, html: str, profile_url: str, ctx: SearchContext
    ) -> Lead | None:
        """Extract whatever data is available from a login-walled Quora page."""
        try:
            from bs4 import BeautifulSoup
        except ImportError:
            return None

        soup = BeautifulSoup(html, "lxml")

        # Try to get name from title tag or og:title
        title_tag = soup.find("title")
        title_text = title_tag.get_text(strip=True) if title_tag else ""

        og_title = soup.find("meta", property="og:title")
        og_text = og_title.get("content", "") if og_title else ""

        og_desc = soup.find("meta", property="og:description")
        description = og_desc.get("content", "") if og_desc else ""

        # Extract name from title patterns like "John Smith - Quora"
        name = ""
        for raw in [og_text, title_text]:
            cleaned = re.sub(r"\s*[-|]\s*Quora.*$", "", raw, flags=re.I).strip()
            if cleaned and NAME_RE.match(cleaned):
                name = cleaned
                break
            # Also try first segment
            parts = re.split(r"\s*[-|]\s*", cleaned)
            if parts and NAME_RE.match(parts[0].strip()):
                name = parts[0].strip()
                break

        if not name:
            # Try from profile URL slug
            match = QUORA_PROFILE_RE.search(profile_url)
            if match:
                name = match.group(1).replace("-", " ").title()

        if not name:
            return None

        lead = Lead(
            full_name=name,
            bio=description[:500] if description else "",
            source_platforms=["quora"],
        )

        match = QUORA_PROFILE_RE.search(profile_url)
        username = match.group(1) if match else ""
        lead.add_profile("quora", profile_url, username)

        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Match company from context
        combined = (name + " " + description).lower()
        for company in ctx.company_names:
            if company.lower() in combined:
                lead.company_name = company
                break

        for role in ROLE_KEYWORDS:
            if role in combined:
                tag = role.replace(" ", "-")
                if tag not in lead.tags:
                    lead.tags.append(tag)
                if not lead.title:
                    lead.title = role.replace("-", " ").title()

        return lead

    # ------------------------------------------------------------------
    # Search result parsing (before visiting profile)
    # ------------------------------------------------------------------

    def _parse_search_result(
        self,
        title: str,
        profile_url: str,
        snippet: str,
        ctx: SearchContext,
    ) -> Lead | None:
        """Create a lightweight Lead from a Google search result snippet."""
        # Extract name from Google result title
        # Typical: "John Smith - Quora" or "John Smith's Profile"
        cleaned = re.sub(
            r"\s*[-|]\s*Quora.*$", "", title, flags=re.I
        ).strip()
        cleaned = re.sub(r"'s\s+[Pp]rofile.*$", "", cleaned).strip()

        if not cleaned or not NAME_RE.match(cleaned):
            return None

        lead = Lead(
            full_name=cleaned,
            bio=snippet[:500] if snippet else "",
            source_platforms=["quora"],
        )

        match = QUORA_PROFILE_RE.search(profile_url)
        username = match.group(1) if match else ""
        lead.add_profile("quora", profile_url, username)

        parts = cleaned.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        combined = (title + " " + snippet).lower()
        for company in ctx.company_names:
            if company.lower() in combined:
                lead.company_name = company
                break

        for role in ROLE_KEYWORDS:
            if role in combined:
                tag = role.replace(" ", "-")
                if tag not in lead.tags:
                    lead.tags.append(tag)
                if not lead.title:
                    lead.title = role.replace("-", " ").title()

        return lead

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _is_login_walled(html: str) -> bool:
        """Detect Quora's login wall."""
        indicators = [
            "q-login-overlay",
            "LoginOrSignupForm",
            "By continuing you indicate that you agree",
            '"isLoginWall":true',
            "Continue with Google",
        ]
        html_lower = html[:10000].lower()
        matches = sum(
            1 for ind in indicators if ind.lower() in html_lower
        )
        return matches >= 2

    @staticmethod
    def _extract_company_from_credential(credential: str) -> str:
        """Extract company name from credential strings like 'CEO at Acme Corp'."""
        patterns = [
            r"(?:at|@)\s+([A-Z][A-Za-z0-9 &.]+)",
            r"(?:founder of|co-founder of|ceo of|cto of)\s+([A-Z][A-Za-z0-9 &.]+)",
        ]
        for pattern in patterns:
            m = re.search(pattern, credential, re.IGNORECASE)
            if m:
                company = m.group(1).strip().rstrip(".,;")
                # Skip if it looks like a generic phrase
                if len(company) > 1 and company.lower() not in (
                    "the", "a", "an", "my", "our", "this",
                ):
                    return company
        return ""

    @staticmethod
    def _parse_stat(text: str) -> int:
        """Parse stat strings like '1.2K followers', '350 answers'."""
        # Find the numeric part
        m = re.search(r"([\d,.]+)\s*([KkMm])?", text)
        if not m:
            return 0

        num_str = m.group(1).replace(",", "")
        multiplier = 1
        suffix = (m.group(2) or "").upper()
        if suffix == "K":
            multiplier = 1_000
        elif suffix == "M":
            multiplier = 1_000_000

        try:
            return int(float(num_str) * multiplier)
        except ValueError:
            return 0

    # ------------------------------------------------------------------
    # Query construction
    # ------------------------------------------------------------------

    def _build_queries(self, ctx: SearchContext) -> list[str]:
        """Build Google dork queries targeting Quora profiles."""
        queries: list[str] = []
        roles = ctx.target_roles or ["founder", "ceo", "cto"]

        # Company + role combinations
        for company in ctx.company_names[:10]:
            for role in roles[:3]:
                queries.append(
                    f'site:quora.com/profile "{company}" "{role}"'
                )

        # Company name only
        for company in ctx.company_names[:10]:
            queries.append(f'site:quora.com/profile "{company}"')

        # Keywords
        for kw in ctx.keywords[:5]:
            queries.append(f'site:quora.com/profile "{kw}"')

        return queries
