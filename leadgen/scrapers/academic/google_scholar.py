"""Google Scholar scraper — finds academic researchers and their publications.

Uses Playwright to search Google Scholar and extract author profiles
with name, affiliation, and citation counts.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

SCHOLAR_BASE = "https://scholar.google.com"


class GoogleScholarScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "google_scholar"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.ACADEMIC

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)  # Scholar is aggressive with rate limiting

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        queries = list(ctx.keywords)
        # Add company names as queries too (e.g. university/lab names)
        for company in ctx.company_names:
            if company not in queries:
                queries.append(company)

        for query in queries[:10]:
            await limiter.wait()
            async for lead in self._search_authors(query):
                yield lead

            await limiter.wait()
            async for lead in self._search_papers(query):
                yield lead

    async def _search_authors(self, query: str) -> AsyncIterator[Lead]:
        """Search Google Scholar author profiles."""
        search_url = (
            f"{SCHOLAR_BASE}/citations?view_op=search_authors"
            f"&mauthors={quote_plus(query)}"
        )

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(2)

                # Check for CAPTCHA
                html = await page.content()
                if "unusual traffic" in html.lower() or "captcha" in html.lower():
                    logger.warning("Google Scholar CAPTCHA detected, aborting")
                    return

                # Author profile cards: div.gsc_1usr
                author_cards = await page.query_selector_all("div.gsc_1usr")

                for card in author_cards[:20]:
                    try:
                        lead = await self._parse_author_card(card)
                        if lead:
                            yield lead
                    except Exception as e:
                        logger.debug(f"Failed to parse author card: {e}")

        except Exception as e:
            logger.warning(f"Google Scholar author search failed for '{query}': {e}")

    async def _parse_author_card(self, card) -> Lead | None:
        """Parse a single author card from the search results page."""
        # Author name: h3.gs_ai_name a
        name_el = await card.query_selector("h3.gs_ai_name a")
        if not name_el:
            return None

        name = (await name_el.inner_text()).strip()
        if not name or len(name) < 2:
            return None

        profile_href = await name_el.get_attribute("href") or ""
        profile_url = f"{SCHOLAR_BASE}{profile_href}" if profile_href.startswith("/") else profile_href

        # Affiliation: div.gs_ai_aff
        affiliation = ""
        aff_el = await card.query_selector("div.gs_ai_aff")
        if aff_el:
            affiliation = (await aff_el.inner_text()).strip()

        # Email domain: span.gs_ai_eml
        email_domain = ""
        email_el = await card.query_selector("span.gs_ai_eml")
        if email_el:
            email_text = (await email_el.inner_text()).strip()
            # Text is like "Verified email at mit.edu"
            domain_match = re.search(r"at\s+([\w.-]+\.\w+)", email_text)
            if domain_match:
                email_domain = domain_match.group(1)

        # Cited-by count: span.gs_ai_cby
        cited_by = 0
        cby_el = await card.query_selector("span.gs_ai_cby")
        if cby_el:
            cby_text = (await cby_el.inner_text()).strip()
            cby_match = re.search(r"(\d+)", cby_text.replace(",", ""))
            if cby_match:
                cited_by = int(cby_match.group(1))

        # Research interests: a.gs_ai_one_int
        interests = []
        int_els = await card.query_selector_all("a.gs_ai_one_int")
        for int_el in int_els:
            interest = (await int_el.inner_text()).strip()
            if interest:
                interests.append(interest)

        lead = Lead(
            full_name=name,
            company_name=affiliation,
            title="Researcher",
            source_platforms=["google_scholar"],
            tags=["academic", "researcher"],
        )

        # Parse name parts
        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Profile link
        if profile_url:
            lead.add_profile("google_scholar", profile_url)

        # Extract Scholar user ID from URL for dedup
        user_match = re.search(r"user=([^&]+)", profile_url)
        if user_match:
            lead.signals["scholar_user_id"] = user_match.group(1)

        if email_domain:
            lead.company_domain = email_domain
            lead.signals["email_domain"] = email_domain

        lead.signals["cited_by"] = cited_by
        lead.signals["h_index"] = 0  # Not available from search, needs profile visit

        if interests:
            lead.signals["research_interests"] = "; ".join(interests)
            lead.bio = f"Research interests: {', '.join(interests)}"
            for interest in interests:
                lead.tags.append(f"interest:{interest.lower()}")

        lead.set_scraped_now()
        return lead

    async def _search_papers(self, query: str) -> AsyncIterator[Lead]:
        """Search Google Scholar for papers and extract author info."""
        search_url = f"{SCHOLAR_BASE}/scholar?q={quote_plus(query)}&hl=en"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(2)

                html = await page.content()
                if "unusual traffic" in html.lower() or "captcha" in html.lower():
                    logger.warning("Google Scholar CAPTCHA detected on papers search")
                    return

                # Paper result blocks: div.gs_r.gs_or.gs_scl
                results = await page.query_selector_all("div.gs_r")
                seen_names: set[str] = set()

                for result in results[:15]:
                    try:
                        # Author line: div.gs_a
                        author_el = await result.query_selector("div.gs_a")
                        if not author_el:
                            continue

                        author_text = (await author_el.inner_text()).strip()
                        # Format: "A Name, B Name, C Name - Institution, Year - Publisher"
                        # or "A Name, B Name - Institution - Year"
                        parts = author_text.split(" - ")
                        if not parts:
                            continue

                        author_names_part = parts[0].strip()
                        institution = parts[1].strip() if len(parts) > 1 else ""

                        # Title of the paper
                        title_el = await result.query_selector("h3.gs_rt a")
                        paper_title = ""
                        if title_el:
                            paper_title = (await title_el.inner_text()).strip()

                        # Parse individual author names
                        author_names = [
                            a.strip() for a in author_names_part.split(",")
                            if a.strip() and len(a.strip()) > 2
                        ]

                        # Filter out non-name items (years, ellipsis, etc.)
                        author_names = [
                            a for a in author_names
                            if not re.match(r"^\d+$", a)
                            and a != "..."
                            and a != "\u2026"
                        ]

                        # Check for linked author profiles
                        author_links = await author_el.query_selector_all("a")
                        author_profile_map: dict[str, str] = {}
                        for link in author_links:
                            link_text = (await link.inner_text()).strip()
                            link_href = await link.get_attribute("href") or ""
                            if link_text and link_href:
                                full_href = (
                                    f"{SCHOLAR_BASE}{link_href}"
                                    if link_href.startswith("/")
                                    else link_href
                                )
                                author_profile_map[link_text] = full_href

                        for author_name in author_names[:3]:
                            # Clean name — remove trailing dots, initials-only
                            clean_name = re.sub(r"\u2026$", "", author_name).strip()
                            if len(clean_name) < 3:
                                continue
                            if clean_name in seen_names:
                                continue
                            seen_names.add(clean_name)

                            lead = Lead(
                                full_name=clean_name,
                                company_name=institution,
                                title="Researcher",
                                source_platforms=["google_scholar"],
                                tags=["academic", "researcher"],
                            )

                            name_parts = clean_name.split(None, 1)
                            lead.first_name = name_parts[0] if name_parts else ""
                            lead.last_name = name_parts[1] if len(name_parts) > 1 else ""

                            # Link profile if available
                            profile_url = author_profile_map.get(clean_name, "")
                            if profile_url and "citations" in profile_url:
                                lead.add_profile("google_scholar", profile_url)

                            if paper_title:
                                lead.signals["recent_paper"] = paper_title

                            lead.set_scraped_now()
                            yield lead

                    except Exception as e:
                        logger.debug(f"Failed to parse paper result: {e}")

        except Exception as e:
            logger.warning(f"Google Scholar papers search failed for '{query}': {e}")
