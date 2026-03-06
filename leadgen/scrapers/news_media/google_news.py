"""Google News scraper — finds company mentions and people names via news search.

Uses Playwright to search Google News and extract article titles, dates,
company mentions, and people names from headlines and snippets.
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

GNEWS_BASE = "https://news.google.com/search"


class GoogleNewsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "google_news"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.NEWS_MEDIA

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (3, 60.0)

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
            async for lead in self._search_news(query, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    async def _search_news(
        self, query: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search Google News and extract results."""
        search_url = f"{GNEWS_BASE}?q={quote_plus(query)}&hl=en-US&gl=US&ceid=US:en"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=25000)
                await asyncio.sleep(4)

                # Handle consent screen if shown
                await self._handle_consent(page)

                # Scroll to load more articles
                for _ in range(3):
                    await page.evaluate("window.scrollBy(0, 800)")
                    await asyncio.sleep(1)

                html = await page.content()

                from bs4 import BeautifulSoup
                soup = BeautifulSoup(html, "lxml")

                articles = self._extract_articles(soup, page.url)

                seen_titles: set[str] = set()

                for article in articles[:30]:
                    title = article.get("title", "")
                    source = article.get("source", "")
                    url = article.get("url", "")
                    date = article.get("date", "")

                    if not title or title.lower() in seen_titles:
                        continue
                    seen_titles.add(title.lower())

                    # Extract people from the headline
                    people = self._extract_people_from_headline(title, query)

                    company_name = self._match_company(query, ctx)

                    if people:
                        for person_info in people:
                            lead = Lead(
                                full_name=person_info["name"],
                                title=person_info.get("title", ""),
                                company_name=company_name,
                                lead_type=LeadType.PERSON,
                                source_platforms=["google_news"],
                                tags=["news-mention"],
                            )

                            parts = lead.full_name.split(None, 1)
                            if parts:
                                lead.first_name = parts[0]
                                lead.last_name = parts[1] if len(parts) > 1 else ""

                            lead.signals["article_title"] = title
                            lead.signals["news_source"] = source
                            lead.signals["article_url"] = url
                            lead.signals["article_date"] = date

                            # Classify the article type
                            self._tag_article_type(lead, title)

                            lead.set_scraped_now()
                            yield lead
                    else:
                        # Yield a company-level lead for the mention
                        lead = Lead(
                            full_name=company_name,
                            company_name=company_name,
                            lead_type=LeadType.COMPANY,
                            source_platforms=["google_news"],
                            tags=["news-mention"],
                        )
                        lead.signals["article_title"] = title
                        lead.signals["news_source"] = source
                        lead.signals["article_url"] = url
                        lead.signals["article_date"] = date

                        self._tag_article_type(lead, title)

                        lead.set_scraped_now()
                        yield lead

        except Exception as e:
            logger.warning(f"Google News search failed for '{query}': {e}")

    @staticmethod
    async def _handle_consent(page) -> None:
        """Dismiss Google consent/cookie banners if they appear."""
        try:
            consent_selectors = [
                'button:has-text("Accept all")',
                'button:has-text("I agree")',
                'button:has-text("Accept")',
                'button[aria-label="Accept all"]',
                '#L2AGLb',  # Common Google consent button ID
            ]
            for selector in consent_selectors:
                btn = await page.query_selector(selector)
                if btn:
                    await btn.click()
                    await asyncio.sleep(1)
                    break
        except Exception:
            pass

    @staticmethod
    def _extract_articles(soup, page_url: str) -> list[dict]:
        """Extract article data from Google News HTML."""
        articles: list[dict] = []

        # Google News uses <article> tags or card-like containers
        article_elements = soup.select("article, c-wiz article, [jscontroller] article")

        for element in article_elements:
            # Title: usually the first/largest link text
            title_el = element.select_one(
                "a[href^='./articles/'], a[href^='./read/'], "
                "h3 a, h4 a, a[class*='JtKRv'], a[class*='DY5T1d'], "
                "a[class*='gPFEn']"
            )
            if not title_el:
                # Fallback: largest text link
                links = element.select("a")
                for link in links:
                    text = link.get_text(strip=True)
                    if text and len(text) > 15:
                        title_el = link
                        break

            if not title_el:
                continue

            title = title_el.get_text(strip=True)
            href = title_el.get("href", "")

            # Resolve relative URLs
            if href.startswith("./"):
                href = f"https://news.google.com/{href[2:]}"
            elif href.startswith("/"):
                href = f"https://news.google.com{href}"

            # Source name
            source_el = element.select_one(
                "a[data-n-tid], .vr1PYe, [class*='wEwyrc'], "
                "span[class*='publishing'], time + span, "
                "div[class*='source'], a[class*='source']"
            )
            source = source_el.get_text(strip=True) if source_el else ""

            # Date
            date_el = element.select_one("time, [datetime], [class*='WW6dff']")
            date = ""
            if date_el:
                date = date_el.get("datetime", "") or date_el.get_text(strip=True)

            if title and len(title) > 5:
                articles.append({
                    "title": title,
                    "url": href,
                    "source": source,
                    "date": date,
                })

        # Fallback: if no articles found via <article>, try other selectors
        if not articles:
            for link in soup.select("a"):
                text = link.get_text(strip=True)
                href = link.get("href", "")
                if (
                    text
                    and len(text) > 20
                    and ("articles/" in href or "read/" in href)
                ):
                    articles.append({
                        "title": text,
                        "url": href if href.startswith("http") else f"https://news.google.com/{href.lstrip('./')}",
                        "source": "",
                        "date": "",
                    })

        return articles

    @staticmethod
    def _extract_people_from_headline(title: str, query: str) -> list[dict]:
        """Extract people names from a news headline."""
        people: list[dict] = []
        seen: set[str] = set()

        # Pattern: "Name, Title" or "Title Name"
        patterns = [
            # "Firstname Lastname, CEO/Founder"
            re.compile(
                r"([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)\s*,\s*"
                r"((?:co-?)?(?:founder|ceo|cto|coo|cfo|president|chairman|"
                r"chief [\w]+ officer|director|head|vp))",
                re.IGNORECASE,
            ),
            # "CEO/Founder Firstname Lastname"
            re.compile(
                r"((?:co-?)?(?:founder|ceo|cto|coo|cfo|president|chairman))\s+"
                r"([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)",
                re.IGNORECASE,
            ),
            # "says/said Firstname Lastname"
            re.compile(
                r"(?:says|said|told)\s+([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)",
                re.IGNORECASE,
            ),
            # Bare names in quotes: 'Firstname Lastname' (2-3 words, capitalized)
            re.compile(
                r"\b([A-Z][a-z]{1,15} [A-Z][a-z]{1,15}(?:\s[A-Z][a-z]{1,15})?)\b"
            ),
        ]

        # Exclude the query itself and common words
        exclude_lower = {
            query.lower(), "united states", "new york", "wall street",
            "silicon valley", "san francisco", "los angeles", "hong kong",
            "google news", "the new", "the wall",
        }

        for pattern in patterns:
            for match in pattern.finditer(title):
                groups = match.groups()

                if len(groups) == 1:
                    name = groups[0].strip()
                    role = ""
                elif len(groups) == 2:
                    g0, g1 = groups[0].strip(), groups[1].strip()
                    role_keywords = {
                        "founder", "ceo", "cto", "coo", "cfo", "president",
                        "chief", "head", "vp", "director", "chairman",
                        "co-founder", "cofounder",
                    }
                    if any(kw in g0.lower() for kw in role_keywords):
                        role, name = g0, g1
                    else:
                        name, role = g0, g1
                else:
                    continue

                name_lower = name.lower()
                if (
                    name_lower not in seen
                    and name_lower not in exclude_lower
                    and len(name.split()) >= 2
                    and not any(c.isdigit() for c in name)
                ):
                    seen.add(name_lower)
                    people.append({"name": name, "title": role.title() if role else ""})

        return people

    @staticmethod
    def _tag_article_type(lead: Lead, title: str) -> None:
        """Add tags based on article headline content."""
        title_lower = title.lower()
        tag_map = [
            (["raises", "funding", "series a", "series b", "series c", "seed round"], "funding-news"),
            (["acquires", "acquired", "acquisition", "merger"], "acquisition-news"),
            (["shuts down", "shutting down", "closes", "winding down", "dissolved"], "shutdown-news"),
            (["layoff", "lays off", "laid off", "job cuts", "downsizing"], "layoff-news"),
            (["ipo", "goes public", "public offering"], "ipo-news"),
            (["launches", "unveils", "announces", "introduces"], "launch-news"),
            (["bankrupt", "bankruptcy", "chapter 11", "chapter 7"], "bankruptcy-news"),
            (["lawsuit", "sued", "suing", "litigation", "legal action"], "legal-news"),
        ]
        for keywords, tag in tag_map:
            if any(kw in title_lower for kw in keywords):
                if tag not in lead.tags:
                    lead.tags.append(tag)

    @staticmethod
    def _match_company(query: str, ctx: SearchContext) -> str:
        """Return the best matching company name from context."""
        for co in ctx.company_names:
            if query.lower() in co.lower() or co.lower() in query.lower():
                return co
        return query
