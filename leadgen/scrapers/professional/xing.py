"""Xing profile scraper — European professional network discovery.

Uses Google dorking (site:xing.com/profile) via Playwright to find
Xing profiles for European founders, executives, and professionals.
Xing is the dominant professional network in Germany, Austria, and
Switzerland (DACH region).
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

XING_PROFILE_BASE = "https://www.xing.com/profile"


class XingScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "xing"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.PROFESSIONAL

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
        queries = self._build_dork_queries(ctx)

        yielded = 0
        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break
            async for lead in self._google_dork_xing(query, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    # ------------------------------------------------------------------
    # Query builder
    # ------------------------------------------------------------------

    def _build_dork_queries(self, ctx: SearchContext) -> list[str]:
        """Build Google dork queries targeting Xing profiles."""
        queries: list[str] = []
        roles = ctx.target_roles or ["founder", "ceo", "cto", "co-founder",
                                     "geschaeftsfuehrer", "gruender"]

        if ctx.company_names:
            for company in ctx.company_names[:10]:
                role_str = " OR ".join(f'"{r}"' for r in roles[:4])
                queries.append(
                    f'site:xing.com/profile "{company}" ({role_str})'
                )

        for kw in ctx.keywords[:5]:
            if kw not in (ctx.company_names or []):
                queries.append(f'site:xing.com/profile "{kw}"')

        # If we have locations targeting DACH, add location-based queries
        dach_terms = ["germany", "austria", "switzerland", "deutschland",
                      "berlin", "munich", "hamburg", "vienna", "zurich"]
        for loc in ctx.locations:
            if any(t in loc.lower() for t in dach_terms):
                for company in ctx.company_names[:5]:
                    queries.append(
                        f'site:xing.com/profile "{company}" "{loc}"'
                    )

        return queries

    # ------------------------------------------------------------------
    # Google dorking for Xing
    # ------------------------------------------------------------------

    async def _google_dork_xing(
        self, dork_query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Execute a Google dork for Xing profiles and parse results."""
        search_url = f"https://www.google.com/search?q={quote_plus(dork_query)}&num=10"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("Google CAPTCHA when dorking Xing profiles")
                    # Fallback to DuckDuckGo
                    async for lead in self._duckduckgo_dork_xing(dork_query, ctx):
                        yield lead
                    return

                # Parse Google results
                results = await page.query_selector_all("div.g")
                seen_urls: set[str] = set()

                for result in results[:15]:
                    async for lead in self._parse_search_result(
                        result, seen_urls, ctx, source="google"
                    ):
                        yield lead

        except Exception as e:
            logger.debug(f"Google Xing dork failed: {e}")

    # ------------------------------------------------------------------
    # DuckDuckGo fallback
    # ------------------------------------------------------------------

    async def _duckduckgo_dork_xing(
        self, dork_query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """DuckDuckGo fallback when Google blocks with CAPTCHA."""
        ddg_url = f"https://duckduckgo.com/?q={quote_plus(dork_query)}"

        try:
            async with get_page() as page:
                await page.goto(ddg_url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                results = await page.query_selector_all(
                    "article, .result, [data-result], .results .result__body"
                )
                seen_urls: set[str] = set()

                for result in results[:15]:
                    try:
                        link_el = await result.query_selector(
                            "a[href*='xing.com/profile']"
                        )
                        if not link_el:
                            continue

                        href = await link_el.get_attribute("href") or ""
                        title = (await link_el.inner_text()).strip()

                        if not href or href in seen_urls:
                            continue
                        seen_urls.add(href)

                        # Snippet
                        desc_el = await result.query_selector(
                            ".result__snippet, .snippet, p, span"
                        )
                        desc = ""
                        if desc_el:
                            desc = (await desc_el.inner_text()).strip()

                        lead = self._build_lead_from_search_result(
                            title, href, desc, ctx, "duckduckgo"
                        )
                        if lead:
                            yield lead

                    except Exception:
                        continue

        except Exception as e:
            logger.debug(f"DuckDuckGo Xing dork failed: {e}")

    # ------------------------------------------------------------------
    # Parse a Google search result element
    # ------------------------------------------------------------------

    async def _parse_search_result(
        self, result_el, seen_urls: set[str], ctx: SearchContext, source: str
    ) -> AsyncIterator[Lead]:
        """Parse a single Google search result element."""
        try:
            link_el = await result_el.query_selector("a")
            if not link_el:
                return

            href = await link_el.get_attribute("href") or ""

            # Extract Xing URL from Google's redirect
            xing_match = re.search(
                r"(https?://(?:www\.)?xing\.com/profile/[^&\s\"']+)", href
            )
            if not xing_match:
                return

            xing_url = xing_match.group(1)
            if xing_url in seen_urls:
                return
            seen_urls.add(xing_url)

            # Title text
            title_el = await result_el.query_selector("h3")
            title = ""
            if title_el:
                title = (await title_el.inner_text()).strip()

            # Snippet
            snippet_el = await result_el.query_selector(
                '[data-sncf], .VwiC3b, span:not(h3 span)'
            )
            snippet = ""
            if snippet_el:
                snippet = (await snippet_el.inner_text()).strip()

            lead = self._build_lead_from_search_result(
                title, xing_url, snippet, ctx, source
            )
            if lead:
                yield lead

        except Exception:
            pass

    # ------------------------------------------------------------------
    # Build lead from search result data
    # ------------------------------------------------------------------

    def _build_lead_from_search_result(
        self, title: str, xing_url: str, snippet: str, ctx: SearchContext,
        source: str,
    ) -> Lead | None:
        """Build a Lead from a search result's title, URL, and snippet."""
        # Extract name from title: "Max Mustermann - CEO - Company | XING"
        clean = re.sub(r"\s*[\|\u2013\-]\s*XING.*$", "", title, flags=re.I)
        parts = re.split(r"\s*[\|\u2013\-]\s*", clean)

        name = parts[0].strip()[:50] if parts else ""
        words = name.split()
        if len(words) < 2 or len(words) > 5:
            return None

        # Skip if name contains digits or obvious non-names
        if any(c.isdigit() for c in name):
            return None

        lead = Lead(
            full_name=name,
            source_platforms=["xing"],
        )

        name_parts = name.split(None, 1)
        lead.first_name = name_parts[0] if name_parts else ""
        lead.last_name = name_parts[1] if len(name_parts) > 1 else ""

        # Extract Xing username from URL
        username_match = re.search(r"/profile/([^/?#]+)", xing_url)
        username = username_match.group(1) if username_match else ""
        lead.add_profile("xing", xing_url, username)

        # Title/role from second part
        if len(parts) > 1:
            lead.title = parts[1].strip()[:100]

        # Company from third part or context match
        if len(parts) > 2:
            lead.company_name = parts[2].strip()

        if not lead.company_name:
            combined_text = f"{title} {snippet}".lower()
            for company in ctx.company_names:
                if company.lower() in combined_text:
                    lead.company_name = company
                    break

        # Bio from snippet
        lead.bio = snippet[:300]

        # Tag by role detection
        combined = f"{title} {snippet}".lower()
        role_map = {
            "founder": "founder",
            "co-founder": "co-founder",
            "gruender": "founder",
            "gruenderin": "founder",
            "mitgruender": "co-founder",
            "ceo": "ceo",
            "cto": "cto",
            "coo": "coo",
            "cfo": "cfo",
            "geschaeftsfuehrer": "ceo",
            "geschaeftsführer": "ceo",
            "geschäftsführer": "ceo",
            "vorstand": "board",
            "board member": "board",
            "investor": "investor",
            "advisor": "advisor",
            "director": "director",
            "managing director": "managing-director",
        }
        for keyword, tag in role_map.items():
            if keyword in combined and tag not in lead.tags:
                lead.tags.append(tag)
                if not lead.title:
                    lead.title = tag.replace("-", " ").title()

        if not lead.tags:
            lead.tags.append("professional")

        # Location hints from snippet
        for loc in ["Germany", "Deutschland", "Austria", "Switzerland",
                     "Berlin", "Munich", "Hamburg", "Frankfurt", "Vienna",
                     "Zurich", "Cologne", "Düsseldorf", "Stuttgart"]:
            if loc.lower() in combined:
                lead.location = loc
                lead.country = "Germany" if loc in ["Berlin", "Munich", "Hamburg",
                                                     "Frankfurt", "Cologne",
                                                     "Düsseldorf", "Stuttgart",
                                                     "Deutschland"] else loc
                break

        lead.signals["search_source"] = source
        lead.set_scraped_now()
        return lead
