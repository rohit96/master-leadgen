"""BusinessWire — press release scraper for executive names."""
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


class BusinessWireScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "businesswire"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.NEWS_MEDIA

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (3, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = []
        for company in ctx.company_names[:15]:
            queries.append(company)
        queries.extend(ctx.keywords[:5])

        seen = set()
        for query in queries:
            try:
                async with get_page() as page:
                    url = f"https://www.businesswire.com/portal/site/home/search/?searchType=all&searchTerm={quote_plus(query)}"
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(2)

                    results = await page.query_selector_all(
                        ".bw-news-list li, .search-result, article"
                    )
                    for result in results[:10]:
                        try:
                            title_el = await result.query_selector("a, h3 a")
                            if not title_el:
                                continue
                            title = (await title_el.inner_text()).strip()
                            href = await title_el.get_attribute("href") or ""

                            desc_el = await result.query_selector("p, .description")
                            desc = ""
                            if desc_el:
                                desc = (await desc_el.inner_text()).strip()

                            text = f"{title} {desc}"

                            patterns = [
                                r"(\w+\s+\w+),?\s+(?:CEO|CTO|CFO|COO|founder|president|VP|director)",
                                r"(?:CEO|CTO|founder|president)\s+(\w+\s+\w+)",
                                r"appointed\s+(\w+\s+\w+)\s+as",
                                r"\"([A-Z]\w+\s+[A-Z]\w+)\"\s+said",
                            ]
                            for pat in patterns:
                                for match in re.finditer(pat, text, re.I):
                                    name = match.group(1).strip()
                                    if name in seen or len(name) < 4 or len(name) > 40:
                                        continue
                                    seen.add(name)

                                    lead = Lead(
                                        full_name=name,
                                        bio=desc[:300],
                                        source_platforms=["businesswire"],
                                        tags=["press-release"],
                                    )
                                    lead.signals["article_url"] = href

                                    for role in ["ceo", "cto", "cfo", "founder", "co-founder", "president"]:
                                        if role in text.lower():
                                            lead.tags.append(role)
                                            if not lead.title:
                                                lead.title = role.upper() if len(role) <= 3 else role.title()

                                    for company in ctx.company_names:
                                        if company.lower() in text.lower():
                                            lead.company_name = company
                                            break

                                    yield lead
                        except Exception:
                            continue
            except Exception as e:
                logger.debug(f"BusinessWire search failed: {e}")
