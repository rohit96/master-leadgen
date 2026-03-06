"""VentureBeat scraper — finds startup founders and executives in tech articles.

Uses Playwright to search VentureBeat's search engine and extract
article data including founder/executive mentions from titles and snippets.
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

VB_SEARCH = "https://venturebeat.com/"


class VentureBeatScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "venturebeat"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.NEWS_MEDIA

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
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

    # ------------------------------------------------------------------
    # Article search
    # ------------------------------------------------------------------

    async def _search_articles(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search VentureBeat and extract article data with people mentions."""
        search_url = f"{VB_SEARCH}?s={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(
                    search_url, wait_until="domcontentloaded", timeout=25000
                )
                await asyncio.sleep(3)

                # Wait for results
                try:
                    await page.wait_for_selector(
                        "article, .SearchResults, .archive-item, .post",
                        timeout=10000,
                    )
                except Exception:
                    logger.debug(f"VentureBeat: no results container for '{query}'")

                html = await page.content()

                from bs4 import BeautifulSoup

                soup = BeautifulSoup(html, "lxml")
                articles = self._extract_articles(soup)

                for article in articles[:20]:
                    title = article.get("title", "")
                    url = article.get("url", "")
                    date = article.get("date", "")
                    snippet = article.get("snippet", "")
                    author = article.get("author", "")

                    if not title:
                        continue

                    # Extract people from title and snippet
                    people = self._extract_people(title, snippet, query)

                    if people:
                        for person_info in people:
                            lead = Lead(
                                full_name=person_info["name"],
                                title=person_info.get("title", ""),
                                company_name=self._match_company(query, ctx),
                                lead_type=LeadType.PERSON,
                                source_platforms=["venturebeat"],
                                tags=["news-mention", "venturebeat"],
                            )

                            parts = lead.full_name.split(None, 1)
                            if parts:
                                lead.first_name = parts[0]
                                lead.last_name = parts[1] if len(parts) > 1 else ""

                            lead.signals["article_title"] = title
                            lead.signals["article_url"] = url
                            lead.signals["article_date"] = date
                            if author:
                                lead.signals["article_author"] = author

                            if url:
                                lead.add_profile("venturebeat", url)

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
                                ("layoff", "layoff-news"),
                                ("lays off", "layoff-news"),
                                ("launches", "launch-news"),
                                ("ai", "ai-news"),
                                ("machine learning", "ai-news"),
                                ("llm", "ai-news"),
                                ("ipo", "ipo-news"),
                            ]:
                                if tag_kw in combined and tag not in lead.tags:
                                    lead.tags.append(tag)

                            lead.set_scraped_now()
                            yield lead
                    else:
                        # Yield as company mention even without person names
                        lead = Lead(
                            full_name=self._match_company(query, ctx),
                            company_name=self._match_company(query, ctx),
                            lead_type=LeadType.COMPANY,
                            source_platforms=["venturebeat"],
                            tags=["news-mention", "venturebeat"],
                        )
                        lead.signals["article_title"] = title
                        lead.signals["article_url"] = url
                        lead.signals["article_date"] = date
                        if author:
                            lead.signals["article_author"] = author
                        if url:
                            lead.add_profile("venturebeat", url)
                        lead.set_scraped_now()
                        yield lead

        except Exception as e:
            logger.warning(f"VentureBeat search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Article extraction
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_articles(soup) -> list[dict]:
        """Extract article data from VentureBeat search results HTML."""
        articles: list[dict] = []

        # Strategy 1: article elements
        result_items = soup.select(
            "article, .archive-item, .SearchResults li, "
            ".post-listing article, .river-post"
        )

        for item in result_items:
            title_el = item.select_one(
                "h2 a, h3 a, h1 a, a.article-title, "
                "a[class*='title'], .post-title a"
            )
            if not title_el:
                continue

            title = title_el.get_text(strip=True)
            url = title_el.get("href", "")

            # Snippet
            snippet_el = item.select_one(
                "p, .post-excerpt, .article-excerpt, "
                ".entry-content p, .description"
            )
            snippet = snippet_el.get_text(strip=True) if snippet_el else ""

            # Date
            date_el = item.select_one(
                "time, .post-date, span[class*='date'], .byline time"
            )
            date = ""
            if date_el:
                date = date_el.get("datetime", "") or date_el.get_text(strip=True)

            # Author
            author = ""
            author_el = item.select_one(
                "a[class*='author'], span[class*='author'], "
                ".byline a, .post-author a"
            )
            if author_el:
                author = author_el.get_text(strip=True)

            articles.append({
                "title": title,
                "url": url,
                "snippet": snippet,
                "date": date,
                "author": author,
            })

        # Strategy 2: Fallback to generic link extraction
        if not articles:
            for link in soup.select("a[href*='venturebeat.com/']"):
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
                        "author": "",
                    })

        return articles

    # ------------------------------------------------------------------
    # People extraction
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_people(title: str, snippet: str, query: str) -> list[dict]:
        """Extract people names and roles from article text."""
        people: list[dict] = []
        combined = f"{title}. {snippet}"
        seen_names: set[str] = set()

        role_patterns = [
            # "Firstname Lastname, CEO/Founder of Company"
            re.compile(
                r"([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)\s*,\s*"
                r"((?:co-?)?(?:founder|ceo|cto|coo|cfo|president|"
                r"chief [\w]+ officer|head|vp|director|partner|gm|"
                r"general manager|managing director))"
                r"(?:\s+(?:of|at|for)\s+\w+)?",
                re.IGNORECASE,
            ),
            # "CEO Firstname Lastname"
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
            # "says Firstname Lastname"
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
                    raw = groups[0]
                    names = re.split(r"\s+and\s+", raw)
                    for name in names:
                        name = name.strip()
                        if name.lower() not in seen_names and len(name.split()) >= 2:
                            seen_names.add(name.lower())
                            people.append({"name": name, "title": "Founder"})
                elif len(groups) == 2:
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
