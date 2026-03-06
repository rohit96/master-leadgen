"""PR Newswire scraper — discovers executives from press releases.

PR Newswire (prnewswire.com) publishes corporate press releases that
frequently mention executives, founders, and company officers. This
scraper uses Playwright to search for press releases and extract
people names and titles from the content.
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

PRN_SEARCH = "https://www.prnewswire.com/search/news/"


class PRNewswireScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "pr_newswire"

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
            async for lead in self._search_releases(query, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    # ------------------------------------------------------------------
    # Press release search
    # ------------------------------------------------------------------

    async def _search_releases(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search PR Newswire for press releases mentioning the query."""
        search_url = f"{PRN_SEARCH}?keyword={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(
                    search_url, wait_until="domcontentloaded", timeout=25000
                )
                await asyncio.sleep(3)

                # Wait for search results
                try:
                    await page.wait_for_selector(
                        ".row.newsCards, .card, article, .search-result",
                        timeout=10000,
                    )
                except Exception:
                    logger.debug(f"PR Newswire: no results for '{query}'")

                html = await page.content()

                from bs4 import BeautifulSoup

                soup = BeautifulSoup(html, "lxml")
                releases = self._extract_releases(soup)

                seen_names: set[str] = set()

                for release in releases[:15]:
                    title = release.get("title", "")
                    url = release.get("url", "")
                    date = release.get("date", "")
                    snippet = release.get("snippet", "")

                    if not title:
                        continue

                    # Extract people from press release text
                    people = self._extract_people(title, snippet, query)

                    for person_info in people:
                        person_name = person_info["name"]
                        if person_name.lower() in seen_names:
                            continue
                        seen_names.add(person_name.lower())

                        lead = Lead(
                            full_name=person_name,
                            title=person_info.get("title", ""),
                            company_name=self._match_company(query, ctx),
                            lead_type=LeadType.PERSON,
                            source_platforms=["pr_newswire"],
                            tags=["news-mention", "press-release", "pr-newswire"],
                        )

                        parts = lead.full_name.split(None, 1)
                        if parts:
                            lead.first_name = parts[0]
                            lead.last_name = parts[1] if len(parts) > 1 else ""

                        lead.signals["article_title"] = title
                        lead.signals["article_url"] = url
                        lead.signals["article_date"] = date

                        if url:
                            lead.add_profile("pr_newswire", url)

                        # Tag based on content
                        combined = f"{title} {snippet}".lower()
                        for tag_kw, tag in [
                            ("appoints", "appointment-news"),
                            ("appointed", "appointment-news"),
                            ("named", "appointment-news"),
                            ("joins", "appointment-news"),
                            ("raises", "funding-news"),
                            ("funding", "funding-news"),
                            ("series", "funding-news"),
                            ("acquires", "acquisition-news"),
                            ("acquisition", "acquisition-news"),
                            ("merger", "merger-news"),
                            ("partnership", "partnership-news"),
                            ("launch", "launch-news"),
                            ("expands", "expansion-news"),
                            ("ipo", "ipo-news"),
                        ]:
                            if tag_kw in combined and tag not in lead.tags:
                                lead.tags.append(tag)

                        lead.set_scraped_now()
                        yield lead

                # Try to visit individual press releases for richer extraction
                release_urls = [r["url"] for r in releases[:5] if r.get("url")]
                for rel_url in release_urls:
                    async for lead in self._scrape_release_page(
                        rel_url, ctx, seen_names
                    ):
                        yield lead

        except Exception as e:
            logger.warning(f"PR Newswire search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Individual release page
    # ------------------------------------------------------------------

    async def _scrape_release_page(
        self, release_url: str, ctx: SearchContext, seen_names: set[str]
    ) -> AsyncIterator[Lead]:
        """Scrape an individual PR Newswire press release for executive names."""
        try:
            async with get_page() as page:
                await page.goto(
                    release_url, wait_until="domcontentloaded", timeout=20000
                )
                await asyncio.sleep(2)

                # Get the full article body
                body_el = await page.query_selector(
                    'section[class*="release-body"], '
                    'div[class*="release-body"], '
                    'div[class*="article-body"], '
                    'article'
                )
                if not body_el:
                    return

                body_text = (await body_el.inner_text()).strip()

                # Title
                title = ""
                title_el = await page.query_selector("h1")
                if title_el:
                    title = (await title_el.inner_text()).strip()

                # Date
                date = ""
                date_el = await page.query_selector(
                    "time, span[class*='date'], p[class*='date']"
                )
                if date_el:
                    date = (
                        await date_el.get_attribute("datetime")
                        or (await date_el.inner_text()).strip()
                    )

                # Extract people with roles from body
                people = self._extract_people_from_body(body_text)

                for person_info in people:
                    person_name = person_info["name"]
                    if person_name.lower() in seen_names:
                        continue
                    seen_names.add(person_name.lower())

                    lead = Lead(
                        full_name=person_name,
                        title=person_info.get("title", ""),
                        company_name=self._match_company(
                            person_info.get("company", ""), ctx
                        ) or self._match_company(title, ctx),
                        lead_type=LeadType.PERSON,
                        source_platforms=["pr_newswire"],
                        tags=["news-mention", "press-release", "pr-newswire"],
                    )

                    parts = lead.full_name.split(None, 1)
                    if parts:
                        lead.first_name = parts[0]
                        lead.last_name = parts[1] if len(parts) > 1 else ""

                    lead.signals["article_title"] = title
                    lead.signals["article_url"] = release_url
                    lead.signals["article_date"] = date

                    lead.add_profile("pr_newswire", release_url)
                    lead.set_scraped_now()
                    yield lead

        except Exception as e:
            logger.debug(f"PR Newswire release scrape failed for {release_url}: {e}")

    # ------------------------------------------------------------------
    # Release extraction
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_releases(soup) -> list[dict]:
        """Extract press release data from PR Newswire search HTML."""
        releases: list[dict] = []

        result_items = soup.select(
            ".card, .newsCard, article, .search-result-item, "
            ".row.newsCards .col, div[class*='news-release']"
        )

        for item in result_items:
            title_el = item.select_one(
                "h3 a, h2 a, h4 a, a[class*='title'], "
                "a[class*='news-release'], .card-title a"
            )
            if not title_el:
                continue

            title = title_el.get_text(strip=True)
            url = title_el.get("href", "")
            if url and not url.startswith("http"):
                url = f"https://www.prnewswire.com{url}"

            # Snippet
            snippet_el = item.select_one(
                "p, .card-description, .card-text, "
                "div[class*='description'], span[class*='text']"
            )
            snippet = snippet_el.get_text(strip=True) if snippet_el else ""

            # Date
            date_el = item.select_one(
                "time, span[class*='date'], small[class*='date'], "
                ".card-date"
            )
            date = ""
            if date_el:
                date = date_el.get("datetime", "") or date_el.get_text(strip=True)

            releases.append({
                "title": title,
                "url": url,
                "snippet": snippet,
                "date": date,
            })

        # Fallback
        if not releases:
            for link in soup.select("a[href*='/news-releases/']"):
                href = link.get("href", "")
                text = link.get_text(strip=True)
                if text and len(text) > 20:
                    if not href.startswith("http"):
                        href = f"https://www.prnewswire.com{href}"
                    releases.append({
                        "title": text,
                        "url": href,
                        "snippet": "",
                        "date": "",
                    })

        return releases

    # ------------------------------------------------------------------
    # People extraction
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_people(title: str, snippet: str, query: str) -> list[dict]:
        """Extract people names and roles from press release text."""
        people: list[dict] = []
        combined = f"{title}. {snippet}"
        seen_names: set[str] = set()

        patterns = [
            # "Firstname Lastname, CEO/Founder/CTO of Company"
            re.compile(
                r"([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)\s*,\s*"
                r"((?:co-?)?(?:founder|ceo|cto|coo|cfo|president|"
                r"chief [\w]+ officer|head|vp|vice president|"
                r"director|partner|svp|evp|"
                r"general manager|managing director|chairman))"
                r"(?:\s+(?:of|at|for)\s+[\w\s]+)?",
                re.IGNORECASE,
            ),
            # "appoints/names Firstname Lastname as Title"
            re.compile(
                r"(?:appoints|names|named|promotes|appointed)\s+"
                r"([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)\s+"
                r"(?:as\s+)?"
                r"((?:co-?)?(?:founder|ceo|cto|coo|cfo|president|"
                r"chief [\w]+ officer|head|vp|vice president|"
                r"director|svp|evp|chairman))",
                re.IGNORECASE,
            ),
            # "CEO Firstname Lastname"
            re.compile(
                r"((?:co-?)?(?:founder|ceo|cto|coo|cfo|president))\s+"
                r"([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)",
                re.IGNORECASE,
            ),
        ]

        for pattern in patterns:
            for match in pattern.finditer(combined):
                groups = match.groups()
                if len(groups) == 2:
                    g0, g1 = groups[0].strip(), groups[1].strip()
                    role_keywords = {
                        "founder", "ceo", "cto", "coo", "cfo", "president",
                        "chief", "head", "vp", "vice", "director", "partner",
                        "co-founder", "cofounder", "svp", "evp", "chairman",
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
    def _extract_people_from_body(body_text: str) -> list[dict]:
        """Extract people from a full press release body text.

        Press releases often include a section with executive quotes
        and a contact section with names and titles.
        """
        people: list[dict] = []
        seen_names: set[str] = set()

        # Quote attribution: "said Firstname Lastname, Title"
        quote_pattern = re.compile(
            r'["\u201d]\s*(?:said|says|stated|commented|noted|added|explained)\s+'
            r"([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)\s*,\s*"
            r"((?:co-?)?(?:founder|ceo|cto|coo|cfo|president|"
            r"chief [\w]+ officer|head|vp|vice president|"
            r"director|partner|svp|evp|chairman)"
            r"(?:\s+(?:of|at)\s+[\w\s,]+)?)",
            re.IGNORECASE,
        )

        for match in quote_pattern.finditer(body_text):
            name = match.group(1).strip()
            title = match.group(2).strip()
            if name.lower() not in seen_names and len(name.split()) >= 2:
                seen_names.add(name.lower())
                people.append({"name": name, "title": title.title()})

        # "Firstname Lastname, Title at/of Company"
        role_pattern = re.compile(
            r"([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)\s*,\s*"
            r"((?:co-?)?(?:founder|ceo|cto|coo|cfo|president|"
            r"chief [\w]+ officer|head|vp|vice president|"
            r"director|partner|svp|evp|chairman|managing director))"
            r"(?:\s+(?:of|at)\s+([\w\s]+?))?(?:\.|,|$)",
            re.IGNORECASE,
        )

        for match in role_pattern.finditer(body_text):
            name = match.group(1).strip()
            title = match.group(2).strip()
            company = (match.group(3) or "").strip()
            if name.lower() not in seen_names and len(name.split()) >= 2:
                seen_names.add(name.lower())
                people.append({
                    "name": name,
                    "title": title.title(),
                    "company": company,
                })

        return people

    @staticmethod
    def _match_company(query: str, ctx: SearchContext) -> str:
        """Return the best matching company name from context."""
        for co in ctx.company_names:
            if query.lower() in co.lower() or co.lower() in query.lower():
                return co
        return query
