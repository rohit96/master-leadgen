"""LinkedIn profile URL discoverer via search engine dorking.

SAFE: Never touches LinkedIn directly. Uses Google/Bing/DDG to find
LinkedIn profile URLs, which the user then feeds into Clay for enrichment.
Falls back to Playwright-based Google search when no API keys are set.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.net.captcha_detector import detect_captcha
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

GOOGLE_CSE_URL = "https://www.googleapis.com/customsearch/v1"
BING_SEARCH_URL = "https://api.bing.microsoft.com/v7.0/search"


class LinkedInDiscoverer(BaseScraper):

    @property
    def name(self) -> str:
        return "linkedin_discoverer"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.PROFESSIONAL

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.HYBRID

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        """Find LinkedIn URLs by dorking search engines with site:linkedin.com/in/."""
        queries = self._build_linkedin_queries(ctx)
        seen_urls: set[str] = set()
        yielded = 0

        has_google_api = bool(os.getenv("GOOGLE_API_KEY")) and bool(os.getenv("GOOGLE_CSE_ID"))
        has_bing_api = bool(os.getenv("BING_API_KEY"))

        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break

            if has_google_api:
                async for lead in self._search_google_api(query, ctx, seen_urls):
                    yield lead
                    yielded += 1
                    if yielded >= ctx.max_leads_per_scraper:
                        return
            elif has_bing_api:
                async for lead in self._search_bing_api(query, ctx, seen_urls):
                    yield lead
                    yielded += 1
                    if yielded >= ctx.max_leads_per_scraper:
                        return
            else:
                # Playwright-based Google search — no API key needed
                async for lead in self._search_google_browser(query, ctx, seen_urls):
                    yield lead
                    yielded += 1
                    if yielded >= ctx.max_leads_per_scraper:
                        return

    def _build_linkedin_queries(self, ctx: SearchContext) -> list[str]:
        queries: list[str] = []
        roles = ctx.target_roles or ["founder", "ceo", "cto", "co-founder"]

        if ctx.keywords and ctx.company_names:
            for name in ctx.keywords:
                for company in ctx.company_names[:5]:
                    queries.append(
                        f'site:linkedin.com/in/ "{name}" "{company}"'
                    )
        elif ctx.company_names:
            for company in ctx.company_names[:30]:
                for role in roles[:3]:
                    queries.append(
                        f'site:linkedin.com/in/ "{company}" "{role}"'
                    )
        elif ctx.keywords:
            for kw in ctx.keywords:
                queries.append(f'site:linkedin.com/in/ "{kw}"')

        return queries

    # ------------------------------------------------------------------
    # Playwright-based Google search (NO API KEY needed)
    # ------------------------------------------------------------------

    async def _search_google_browser(
        self, query: str, ctx: SearchContext, seen_urls: set[str]
    ) -> AsyncIterator[Lead]:
        """Search Google via Playwright browser — works without API keys."""
        search_url = f"https://www.google.com/search?q={quote_plus(query)}&num=10"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(2)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("Google CAPTCHA detected during LinkedIn discovery")
                    return

                # Extract all links from Google search results
                all_links = await page.query_selector_all("a[href]")
                for link_el in all_links:
                    try:
                        href = await link_el.get_attribute("href") or ""

                        # Extract LinkedIn profile URLs from Google result links
                        li_match = re.search(
                            r"(https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/[a-zA-Z0-9_-]+)",
                            href,
                        )
                        if not li_match:
                            continue

                        li_url = li_match.group(1)
                        if li_url in seen_urls:
                            continue
                        seen_urls.add(li_url)

                        # Get title text from the link
                        title = ""
                        try:
                            title = (await link_el.inner_text()).strip()
                        except Exception:
                            pass

                        # Get snippet from parent element
                        snippet = ""
                        try:
                            parent = await link_el.evaluate_handle(
                                "el => el.closest('div.g') || el.parentElement?.parentElement"
                            )
                            if parent:
                                snippet = await parent.evaluate("el => el.innerText || ''")
                        except Exception:
                            pass

                        lead = self._parse_linkedin_result(title, li_url, snippet, ctx, "google_browser")
                        if lead:
                            yield lead
                    except Exception:
                        continue

        except Exception as e:
            logger.warning(f"Google browser LinkedIn search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # API-based searches (require keys)
    # ------------------------------------------------------------------

    async def _search_google_api(
        self, query: str, ctx: SearchContext, seen_urls: set[str]
    ) -> AsyncIterator[Lead]:
        api_key = os.getenv("GOOGLE_API_KEY", "")
        cse_id = os.getenv("GOOGLE_CSE_ID", "")
        limiter = RateLimiter(10, 60.0)
        try:
            data = await fetch_json(
                GOOGLE_CSE_URL,
                params={"key": api_key, "cx": cse_id, "q": query, "num": 10},
                rate_limiter=limiter,
            )
            for item in data.get("items", []):
                url = item.get("link", "")
                if url in seen_urls:
                    continue
                seen_urls.add(url)
                lead = self._parse_linkedin_result(
                    item.get("title", ""), url, item.get("snippet", ""), ctx, "google_api",
                )
                if lead:
                    yield lead
        except Exception as e:
            logger.debug(f"Google API LinkedIn search failed: {e}")

    async def _search_bing_api(
        self, query: str, ctx: SearchContext, seen_urls: set[str]
    ) -> AsyncIterator[Lead]:
        api_key = os.getenv("BING_API_KEY", "")
        limiter = RateLimiter(3, 1.0)
        try:
            data = await fetch_json(
                BING_SEARCH_URL,
                params={"q": query, "count": 10},
                headers={"Ocp-Apim-Subscription-Key": api_key},
                rate_limiter=limiter,
            )
            for page_item in data.get("webPages", {}).get("value", []):
                url = page_item.get("url", "")
                if url in seen_urls:
                    continue
                seen_urls.add(url)
                lead = self._parse_linkedin_result(
                    page_item.get("name", ""), url, page_item.get("snippet", ""), ctx, "bing_api",
                )
                if lead:
                    yield lead
        except Exception as e:
            logger.debug(f"Bing API LinkedIn search failed: {e}")

    # ------------------------------------------------------------------
    # Result parsing
    # ------------------------------------------------------------------

    def _parse_linkedin_result(
        self, title: str, url: str, snippet: str, ctx: SearchContext, source: str
    ) -> Lead | None:
        if "linkedin.com/in/" not in url:
            return None

        lead = Lead(source_platforms=["linkedin_discoverer"])

        # Normalize LinkedIn URL
        li_match = re.search(
            r"(https?://(?:[a-z]{2,3}\.)?linkedin\.com/in/[a-zA-Z0-9_-]+)", url
        )
        if li_match:
            li_url = li_match.group(1)
            username_match = re.search(r"/in/([^/?#]+)", li_url)
            username = username_match.group(1) if username_match else ""
            lead.add_profile("linkedin", li_url, username)
        else:
            return None

        # Extract name from title: "John Smith - Founder - Company | LinkedIn"
        clean = re.sub(r"\s*[\|–\-]\s*LinkedIn.*$", "", title, flags=re.I)
        parts = re.split(r"\s*[\|–\-]\s*", clean)

        if parts:
            name_candidate = parts[0].strip()
            words = name_candidate.split()
            if 1 <= len(words) <= 5 and all(
                c.isalpha() or c in " .-'" for c in name_candidate
            ):
                lead.full_name = name_candidate
                if len(words) >= 2:
                    lead.first_name = words[0]
                    lead.last_name = " ".join(words[1:])

            if len(parts) > 1:
                lead.title = parts[1].strip()[:100]

            if len(parts) > 2:
                lead.company_name = parts[2].strip()[:100]

        # Match company from context
        if not lead.company_name:
            for company in ctx.company_names:
                if company.lower() in (title + " " + snippet).lower():
                    lead.company_name = company
                    break

        # Extract role tags
        text = (title + " " + snippet).lower()
        for role in ["founder", "co-founder", "ceo", "cto", "coo", "vp engineering", "director"]:
            if role in text:
                lead.tags.append(role)

        lead.bio = snippet[:500] if snippet else ""
        lead.signals["discovery_source"] = source

        if not lead.get_profile("linkedin"):
            return None

        lead.set_scraped_now()
        return lead
