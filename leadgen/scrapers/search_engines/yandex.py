"""Yandex search — Russian search engine for broader coverage."""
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


class YandexScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "yandex"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.SEARCH_ENGINE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (3, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = []
        if ctx.company_names:
            roles = ctx.target_roles or ["founder", "ceo", "cto"]
            for company in ctx.company_names[:10]:
                role_str = " OR ".join(f'"{r}"' for r in roles)
                queries.append(f'"{company}" ({role_str})')
        queries.extend(ctx.keywords[:5])

        for query in queries:
            try:
                async with get_page() as page:
                    url = f"https://yandex.com/search/?text={quote_plus(query)}"
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(2)

                    results = await page.query_selector_all("li.serp-item, div.organic")
                    for result in results[:15]:
                        try:
                            title_el = await result.query_selector("h2 a, a.OrganicTitle-Link")
                            if not title_el:
                                continue
                            title = await title_el.inner_text()
                            href = await title_el.get_attribute("href") or ""

                            desc_el = await result.query_selector(
                                "div.OrganicText, span.OrganicTextContentSpan"
                            )
                            desc = await desc_el.inner_text() if desc_el else ""

                            lead = self._parse(title, href, desc, ctx)
                            if lead:
                                yield lead
                        except Exception:
                            continue
            except Exception as e:
                logger.debug(f"Yandex search failed: {e}")

    def _parse(self, title: str, url: str, desc: str, ctx: SearchContext) -> Lead | None:
        lead = Lead(bio=desc[:300], source_platforms=["yandex"])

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
        elif "twitter.com/" in url or "x.com/" in url:
            lead.add_profile("twitter", url)

        for company in ctx.company_names:
            if company.lower() in (title + desc).lower():
                lead.company_name = company
                break

        for role in ["founder", "co-founder", "ceo", "cto"]:
            if role in desc.lower():
                lead.tags.append(role)
                if not lead.title:
                    lead.title = role.title()

        if not lead.full_name and not lead.profiles:
            return None
        return lead
