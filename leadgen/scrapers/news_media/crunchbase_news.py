"""Crunchbase News — startup news and founder mentions."""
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


class CrunchbaseNewsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "crunchbase_news"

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
            queries.append(f"{company} shutdown OR closed OR founder")
        queries.extend(ctx.keywords[:5])

        seen = set()
        for query in queries:
            try:
                async with get_page() as page:
                    url = f"https://news.crunchbase.com/?s={quote_plus(query)}"
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(2)

                    articles = await page.query_selector_all("article, .post, .search-result")
                    for article in articles[:10]:
                        try:
                            title_el = await article.query_selector("h2 a, h3 a, .entry-title a")
                            if not title_el:
                                continue
                            title = (await title_el.inner_text()).strip()
                            href = await title_el.get_attribute("href") or ""

                            excerpt_el = await article.query_selector(
                                ".entry-summary, .excerpt, p"
                            )
                            excerpt = ""
                            if excerpt_el:
                                excerpt = (await excerpt_el.inner_text()).strip()

                            text = f"{title} {excerpt}"

                            # Extract person names from article text
                            patterns = [
                                r"(?:founder|CEO|CTO|co-founder)\s+(\w+\s+\w+)",
                                r"(\w+\s+\w+),?\s+(?:founder|CEO|CTO|co-founder)",
                                r"founded by\s+(\w+\s+\w+)",
                            ]
                            for pat in patterns:
                                for match in re.finditer(pat, text, re.I):
                                    name = match.group(1).strip()
                                    if name in seen or len(name) < 4 or len(name) > 40:
                                        continue
                                    seen.add(name)

                                    lead = Lead(
                                        full_name=name,
                                        bio=excerpt[:300],
                                        source_platforms=["crunchbase_news"],
                                        tags=["news-mention"],
                                    )
                                    lead.signals["article_url"] = href
                                    lead.signals["article_title"] = title

                                    for role in ["founder", "co-founder", "ceo", "cto"]:
                                        if role in text.lower():
                                            lead.tags.append(role)
                                            if not lead.title:
                                                lead.title = role.title()

                                    for company in ctx.company_names:
                                        if company.lower() in text.lower():
                                            lead.company_name = company
                                            break

                                    yield lead
                        except Exception:
                            continue
            except Exception as e:
                logger.debug(f"Crunchbase News search failed: {e}")
