"""DuckDuckGo dorking — no API key needed, uses HTML scraping via Playwright.

DDG has no official API with full results, so we use Playwright to
render the search page and parse results.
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


class DuckDuckGoDorker(BaseScraper):

    @property
    def name(self) -> str:
        return "duckduckgo_dorker"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.SEARCH_ENGINE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)  # Conservative

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = self._build_queries(ctx)
        seen_urls: set[str] = set()
        yielded = 0

        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break

            # Use the HTML-only version of DDG for easier parsing
            url = f"https://html.duckduckgo.com/html/?q={quote_plus(query)}"
            try:
                async with get_page() as page:
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(2)

                    html = await page.content()
                    if detect_captcha(html):
                        logger.warning("DuckDuckGo CAPTCHA detected, skipping")
                        continue

                    # DDG HTML version uses .result class with .result__a links
                    results = await page.query_selector_all(".result")
                    if not results:
                        # Fallback: try other selectors
                        results = await page.query_selector_all(
                            ".web-result, [data-result], article"
                        )

                    for result in results[:20]:
                        try:
                            link_el = await result.query_selector(
                                ".result__a, a.result__url, a[href*='linkedin'], a[href]"
                            )
                            if not link_el:
                                continue
                            href = await link_el.get_attribute("href") or ""
                            title = (await link_el.inner_text()).strip()

                            # DDG HTML wraps actual URLs in redirect — extract real URL
                            real_url = href
                            url_match = re.search(r"uddg=([^&]+)", href)
                            if url_match:
                                from urllib.parse import unquote
                                real_url = unquote(url_match.group(1))

                            if real_url in seen_urls:
                                continue
                            seen_urls.add(real_url)

                            snippet_el = await result.query_selector(
                                ".result__snippet, .result__body, .snippet"
                            )
                            snippet = ""
                            if snippet_el:
                                snippet = (await snippet_el.inner_text()).strip()

                            lead = self._parse_result(title, real_url, snippet, ctx)
                            if lead:
                                yield lead
                                yielded += 1
                                if yielded >= ctx.max_leads_per_scraper:
                                    return
                        except Exception:
                            continue

            except Exception as e:
                logger.warning(f"DDG search failed for '{query}': {e}")

    def _build_queries(self, ctx: SearchContext) -> list[str]:
        queries = []
        if ctx.company_names:
            roles = ctx.target_roles or ["founder", "ceo", "cto"]
            for company in ctx.company_names[:10]:
                for role in roles[:2]:
                    queries.append(f'site:linkedin.com/in/ "{company}" "{role}"')
        for kw in ctx.keywords:
            queries.append(kw)
        return queries

    def _parse_result(self, title: str, url: str, snippet: str, ctx: SearchContext) -> Lead | None:
        lead = Lead(bio=snippet, source_platforms=["duckduckgo_dorker"])

        clean = re.sub(r"\s*[\|–\-]\s*(LinkedIn|Twitter|GitHub).*$", "", title, flags=re.I)
        parts = re.split(r"\s*[\|–\-]\s*", clean)
        if parts:
            candidate = parts[0].strip()
            words = candidate.split()
            if 1 <= len(words) <= 5:
                lead.full_name = candidate

        if "linkedin.com/in/" in url:
            lead.add_profile("linkedin", url)
        elif "github.com/" in url:
            lead.add_profile("github", url)

        for company in ctx.company_names:
            if company.lower() in (title + snippet).lower():
                lead.company_name = company
                break

        for role in ["founder", "co-founder", "ceo", "cto"]:
            if role in snippet.lower():
                lead.tags.append(role)
                if not lead.title:
                    lead.title = role.title()

        if not lead.full_name and not lead.profiles:
            return None
        return lead
