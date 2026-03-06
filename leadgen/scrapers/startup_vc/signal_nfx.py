"""Signal by NFX scraper — startup founder discovery.

Uses Playwright to browse signal.nfx.com, which is a free founder
matching platform by NFX. Extracts founder names, LinkedIn URLs,
company info, and startup stage/status data.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.browser import get_page
from leadgen.net.captcha_detector import detect_captcha
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

SIGNAL_BASE = "https://signal.nfx.com"


class SignalNfxScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "signal_nfx"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.STARTUP_VC

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    # ------------------------------------------------------------------
    # Main entry
    # ------------------------------------------------------------------

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = list(ctx.keywords[:5])
        for company in ctx.company_names[:10]:
            if company not in queries:
                queries.append(company)

        yielded = 0
        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break
            async for lead in self._search_signal(query, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    # ------------------------------------------------------------------
    # Direct search on Signal
    # ------------------------------------------------------------------

    async def _search_signal(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search Signal by NFX for founder profiles matching query."""
        search_url = f"{SIGNAL_BASE}/search?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(3)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("Signal NFX CAPTCHA detected")
                    return

                # Scroll to load lazy content
                for _ in range(2):
                    await page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    await asyncio.sleep(1)

                # Try structured result cards first
                result_cards = await page.query_selector_all(
                    "[class*='result'], [class*='founder'], [class*='person'], "
                    "[class*='card'], [class*='profile']"
                )

                # Fallback to broader selectors
                if not result_cards:
                    result_cards = await page.query_selector_all(
                        "a[href*='/founder'], a[href*='/company'], "
                        "a[href*='/profile'], a[href*='/startup'], "
                        "tr, li"
                    )

                seen_names: set[str] = set()
                for card in result_cards[:20]:
                    async for lead in self._parse_result_card(card, query, seen_names, ctx):
                        yield lead

                # Fallback: extract from raw HTML
                if not seen_names:
                    async for lead in self._extract_from_html(html, query, ctx):
                        yield lead

        except Exception as e:
            logger.warning(f"Signal NFX search failed for '{query}': {e}")

        # Strategy 2: Google dork
        async for lead in self._google_dork_signal(query, ctx):
            yield lead

    # ------------------------------------------------------------------
    # Parse a single result card
    # ------------------------------------------------------------------

    async def _parse_result_card(
        self, card, query: str, seen_names: set[str], ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Extract founder data from a search result card element."""
        try:
            text = (await card.inner_text()).strip()
            if not text or len(text) < 5:
                return

            lines = [l.strip() for l in text.split("\n") if l.strip()]
            if not lines:
                return

            # First line is usually the name
            name = lines[0][:50]
            words = name.split()
            if len(words) < 2 or len(words) > 5:
                return
            if any(c.isdigit() for c in name):
                return
            if name in seen_names:
                return
            seen_names.add(name)

            title = lines[1] if len(lines) > 1 else ""

            # Company extraction
            company = ""
            for line in lines[1:]:
                # Look for "at Company" or "Founder of Company" patterns
                at_match = re.search(r"(?:at|of|@)\s+(.+?)(?:\s*[\|,\-]|$)", line)
                if at_match:
                    company = at_match.group(1).strip()
                    break
            if not company:
                for co in ctx.company_names:
                    if co.lower() in text.lower():
                        company = co
                        break
            if not company:
                company = query

            # Stage / sector from card text
            stage = ""
            for line in lines:
                for marker in ["Pre-Seed", "Seed", "Series A", "Series B",
                               "Series C", "Growth", "Late Stage"]:
                    if marker.lower() in line.lower():
                        stage = marker
                        break

            lead = Lead(
                full_name=name,
                title=title[:100] if title else "Founder",
                company_name=company,
                source_platforms=["signal_nfx"],
                tags=["founder"],
            )

            parts = name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

            # LinkedIn
            li_el = await card.query_selector("a[href*='linkedin.com/in/']")
            if li_el:
                li_url = await li_el.get_attribute("href") or ""
                if li_url:
                    lead.add_profile("linkedin", li_url)

            # Twitter / X
            tw_el = await card.query_selector("a[href*='twitter.com/'], a[href*='x.com/']")
            if tw_el:
                tw_url = await tw_el.get_attribute("href") or ""
                if tw_url:
                    lead.add_profile("twitter", tw_url)

            # Profile link on Signal
            profile_el = await card.query_selector("a[href]")
            if profile_el:
                href = await profile_el.get_attribute("href") or ""
                if "/founder" in href or "/profile" in href or "/startup" in href:
                    full_url = f"{SIGNAL_BASE}{href}" if href.startswith("/") else href
                    lead.add_profile("signal_nfx", full_url)

            if stage:
                lead.signals["startup_stage"] = stage
                lead.industry = stage

            # Tag by role from title text
            title_lower = (title or "").lower()
            for role in ["co-founder", "ceo", "cto", "coo", "cfo"]:
                if role in title_lower and role not in lead.tags:
                    lead.tags.append(role)

            lead.set_scraped_now()
            yield lead

        except Exception:
            pass

    # ------------------------------------------------------------------
    # HTML fallback extraction
    # ------------------------------------------------------------------

    async def _extract_from_html(
        self, html: str, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Fallback: extract founder data from raw HTML using regex patterns."""
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "lxml")
        text = soup.get_text(" ", strip=True)

        # LinkedIn URLs
        li_pattern = re.compile(
            r"https?://(?:www\.)?linkedin\.com/in/([a-zA-Z0-9_-]+)"
        )
        seen_urls: set[str] = set()
        for match in li_pattern.finditer(html):
            li_url = match.group(0)
            if li_url in seen_urls:
                continue
            seen_urls.add(li_url)

            lead = Lead(
                company_name=query,
                source_platforms=["signal_nfx"],
                tags=["founder"],
            )
            lead.add_profile("linkedin", li_url, match.group(1))
            lead.set_scraped_now()
            yield lead

        # Name-title patterns
        for pattern in [
            r"([A-Z][a-z]+ [A-Z][a-z]+)\s*[\-\u2013,]\s*((?:Co-?)?Founder|CEO|CTO|COO)",
            r"((?:Co-?)?Founder|CEO|CTO|COO)\s*[\-\u2013,:]\s*([A-Z][a-z]+ [A-Z][a-z]+)",
        ]:
            for m in re.finditer(pattern, text):
                groups = m.groups()
                if groups[0][0].isupper() and "Founder" not in groups[0] and "CEO" not in groups[0]:
                    pname, ptitle = groups[0], groups[1]
                else:
                    ptitle, pname = groups[0], groups[1]

                lead = Lead(
                    full_name=pname,
                    title=ptitle,
                    company_name=query,
                    source_platforms=["signal_nfx"],
                    tags=["founder"],
                )
                lead.set_scraped_now()
                yield lead

    # ------------------------------------------------------------------
    # Google dorking
    # ------------------------------------------------------------------

    async def _google_dork_signal(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Use Google to find Signal by NFX founder profiles."""
        dork = f'site:signal.nfx.com "{query}" founder'
        search_url = f"https://www.google.com/search?q={quote_plus(dork)}&num=10"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    return

                results = await page.query_selector_all("div.g a")
                for result in results[:10]:
                    try:
                        href = await result.get_attribute("href") or ""
                        if "signal.nfx.com" not in href:
                            continue

                        result_text = await result.inner_text()
                        # Parse: "Name - Founder of Company | Signal"
                        clean = re.sub(
                            r"\s*[\|\u2013\-]\s*Signal.*$", "", result_text, flags=re.I
                        )
                        parts = re.split(r"\s*[\|\u2013\-]\s*", clean)

                        name = parts[0].strip() if parts else ""
                        role_info = parts[1].strip() if len(parts) > 1 else ""

                        if not name or len(name) < 2 or len(name.split()) > 5:
                            continue

                        lead = Lead(
                            full_name=name,
                            title=role_info[:100] if role_info else "Founder",
                            company_name=query,
                            source_platforms=["signal_nfx"],
                            tags=["founder"],
                        )

                        name_parts = name.split(None, 1)
                        lead.first_name = name_parts[0] if name_parts else ""
                        lead.last_name = name_parts[1] if len(name_parts) > 1 else ""

                        lead.add_profile("signal_nfx", href)
                        lead.set_scraped_now()
                        yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.debug(f"Google dork for Signal NFX failed: {e}")
