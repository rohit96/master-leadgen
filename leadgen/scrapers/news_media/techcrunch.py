"""TechCrunch scraper — finds company mentions, founders, and executive names.

Uses Playwright to search TechCrunch's search engine and extract article
data including titles, dates, and mentions of founders/executives.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.browser import get_page
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

TC_SEARCH = "https://search.techcrunch.com/search"


class TechCrunchScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "techcrunch"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.NEWS_MEDIA

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Be gentle with browser-based scraping
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = list(ctx.company_names)
        for kw in ctx.keywords:
            if kw not in queries:
                queries.append(kw)

        yielded = 0
        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break
            async for lead in self._search_articles(query, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    async def _search_articles(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search TechCrunch and extract article data with people mentions."""
        search_url = f"{TC_SEARCH}?p={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=25000)
                await asyncio.sleep(3)

                # Wait for search results to render
                try:
                    await page.wait_for_selector(
                        ".compArticleList li, .searchCenterMiddle li, article",
                        timeout=10000,
                    )
                except Exception:
                    logger.debug(f"TechCrunch: no results container for '{query}'")

                html = await page.content()

                # Parse the search results
                from bs4 import BeautifulSoup
                soup = BeautifulSoup(html, "lxml")

                # TechCrunch search uses various layouts; handle them
                articles = self._extract_articles(soup)

                for article in articles[:20]:
                    title = article.get("title", "")
                    url = article.get("url", "")
                    date = article.get("date", "")
                    snippet = article.get("snippet", "")

                    if not title:
                        continue

                    # Extract people names from title and snippet
                    people = self._extract_people(title, snippet, query)

                    if people:
                        for person_info in people:
                            lead = Lead(
                                full_name=person_info["name"],
                                title=person_info.get("title", ""),
                                company_name=self._match_company(query, ctx),
                                lead_type=LeadType.PERSON,
                                source_platforms=["techcrunch"],
                                tags=["news-mention", "techcrunch"],
                            )

                            parts = lead.full_name.split(None, 1)
                            if parts:
                                lead.first_name = parts[0]
                                lead.last_name = parts[1] if len(parts) > 1 else ""

                            lead.signals["article_title"] = title
                            lead.signals["article_url"] = url
                            lead.signals["article_date"] = date

                            if url:
                                lead.add_profile("techcrunch", url)

                            # Tag based on article content
                            combined = f"{title} {snippet}".lower()
                            for tag_kw, tag in [
                                ("raises", "funding-news"),
                                ("funding", "funding-news"),
                                ("series", "funding-news"),
                                ("acquires", "acquisition-news"),
                                ("acquired", "acquisition-news"),
                                ("shuts down", "shutdown-news"),
                                ("shutting down", "shutdown-news"),
                                ("closes", "shutdown-news"),
                                ("layoff", "layoff-news"),
                                ("lays off", "layoff-news"),
                                ("ipo", "ipo-news"),
                                ("launches", "launch-news"),
                            ]:
                                if tag_kw in combined:
                                    lead.tags.append(tag)

                            lead.set_scraped_now()
                            yield lead
                    else:
                        # Yield article as a company-level lead even without people
                        lead = Lead(
                            full_name=self._match_company(query, ctx),
                            company_name=self._match_company(query, ctx),
                            lead_type=LeadType.COMPANY,
                            source_platforms=["techcrunch"],
                            tags=["news-mention", "techcrunch"],
                        )
                        lead.signals["article_title"] = title
                        lead.signals["article_url"] = url
                        lead.signals["article_date"] = date

                        if url:
                            lead.add_profile("techcrunch", url)

                        lead.set_scraped_now()
                        yield lead

                # Try loading more results if available
                try:
                    next_btn = await page.query_selector(
                        'a.next, a[rel="next"], .pagination .next'
                    )
                    if next_btn:
                        await next_btn.click()
                        await asyncio.sleep(3)

                        html2 = await page.content()
                        soup2 = BeautifulSoup(html2, "lxml")
                        extra_articles = self._extract_articles(soup2)

                        for article in extra_articles[:10]:
                            title = article.get("title", "")
                            snippet = article.get("snippet", "")
                            url = article.get("url", "")
                            date = article.get("date", "")

                            people = self._extract_people(title, snippet, query)
                            for person_info in people:
                                lead = Lead(
                                    full_name=person_info["name"],
                                    title=person_info.get("title", ""),
                                    company_name=self._match_company(query, ctx),
                                    lead_type=LeadType.PERSON,
                                    source_platforms=["techcrunch"],
                                    tags=["news-mention", "techcrunch"],
                                )
                                parts = lead.full_name.split(None, 1)
                                if parts:
                                    lead.first_name = parts[0]
                                    lead.last_name = parts[1] if len(parts) > 1 else ""
                                lead.signals["article_title"] = title
                                lead.signals["article_url"] = url
                                lead.signals["article_date"] = date
                                if url:
                                    lead.add_profile("techcrunch", url)
                                lead.set_scraped_now()
                                yield lead
                except Exception:
                    pass  # Pagination is best-effort

        except Exception as e:
            logger.warning(f"TechCrunch search failed for '{query}': {e}")

    @staticmethod
    def _extract_articles(soup) -> list[dict]:
        """Extract article data from TechCrunch search results HTML."""
        articles: list[dict] = []

        # Strategy 1: Standard search result items
        result_items = soup.select(
            ".compArticleList li, .searchCenterMiddle li, "
            "article, .post-block, .river .post-block"
        )

        for item in result_items:
            title_el = item.select_one(
                "h4 a, h3 a, h2 a, .post-block__title a, a.fz-20, a[class*='title']"
            )
            if not title_el:
                continue

            title = title_el.get_text(strip=True)
            url = title_el.get("href", "")

            # Get snippet text
            snippet_el = item.select_one(
                "p, .post-block__content, .compText, .s-desc"
            )
            snippet = snippet_el.get_text(strip=True) if snippet_el else ""

            # Get date
            date_el = item.select_one(
                "time, .post-block__meta time, span.s-time, .byline time"
            )
            date = ""
            if date_el:
                date = date_el.get("datetime", "") or date_el.get_text(strip=True)

            articles.append({
                "title": title,
                "url": url,
                "snippet": snippet,
                "date": date,
            })

        # Strategy 2: Fallback to generic link extraction if no structured results
        if not articles:
            for link in soup.select("a[href*='techcrunch.com/']"):
                href = link.get("href", "")
                text = link.get_text(strip=True)
                if (
                    text
                    and len(text) > 15
                    and "/tag/" not in href
                    and "/category/" not in href
                    and "/author/" not in href
                ):
                    articles.append({
                        "title": text,
                        "url": href,
                        "snippet": "",
                        "date": "",
                    })

        return articles

    @staticmethod
    def _extract_people(title: str, snippet: str, query: str) -> list[dict]:
        """Extract people names and roles from article text."""
        people: list[dict] = []
        combined = f"{title}. {snippet}"
        seen_names: set[str] = set()

        # Pattern: "Firstname Lastname, CEO/Founder/CTO of Company"
        role_patterns = [
            re.compile(
                r"([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)\s*,\s*"
                r"((?:co-?)?(?:founder|ceo|cto|coo|cfo|president|"
                r"chief [\w]+ officer|head|vp|director|partner|gm|"
                r"general manager|managing director))"
                r"(?:\s+(?:of|at|for)\s+\w+)?",
                re.IGNORECASE,
            ),
            # "CEO/Founder Firstname Lastname"
            re.compile(
                r"((?:co-?)?(?:founder|ceo|cto|coo|cfo|president))\s+"
                r"([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)",
                re.IGNORECASE,
            ),
            # "founded by Firstname Lastname"
            re.compile(
                r"(?:founded|co-founded|started|launched|created)\s+by\s+"
                r"([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+"
                r"(?:\s+and\s+[A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)?)",
                re.IGNORECASE,
            ),
            # "says Firstname Lastname" (quotes in articles)
            re.compile(
                r"(?:says|said|told|according to)\s+"
                r"([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)",
                re.IGNORECASE,
            ),
        ]

        for pattern in role_patterns:
            for match in pattern.finditer(combined):
                groups = match.groups()

                if len(groups) == 1:
                    # "founded by" pattern — may have "and" separator
                    raw = groups[0]
                    names = re.split(r"\s+and\s+", raw)
                    for name in names:
                        name = name.strip()
                        if name.lower() not in seen_names and len(name.split()) >= 2:
                            seen_names.add(name.lower())
                            people.append({"name": name, "title": "Founder"})
                elif len(groups) == 2:
                    # Determine which group is name and which is title
                    g0, g1 = groups[0].strip(), groups[1].strip()
                    role_keywords = {
                        "founder", "ceo", "cto", "coo", "cfo", "president",
                        "chief", "head", "vp", "director", "partner",
                        "co-founder", "cofounder",
                    }
                    if any(kw in g0.lower() for kw in role_keywords):
                        title_str, name = g0, g1
                    else:
                        name, title_str = g0, g1

                    if name.lower() not in seen_names and len(name.split()) >= 2:
                        seen_names.add(name.lower())
                        people.append({"name": name, "title": title_str.title()})

        return people

    @staticmethod
    def _match_company(query: str, ctx: SearchContext) -> str:
        """Return the best matching company name from context."""
        for co in ctx.company_names:
            if query.lower() in co.lower() or co.lower() in query.lower():
                return co
        return query
