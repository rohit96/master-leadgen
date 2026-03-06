"""ResearchGate scraper — finds researchers via browser scraping.

Uses Playwright to search ResearchGate researcher profiles and extract
profile data including name, affiliation, research interests, publication
counts, and citation metrics.

ResearchGate has no public API, so this scraper uses browser-based access.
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

RG_BASE = "https://www.researchgate.net"


class ResearchGateScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "researchgate"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.ACADEMIC

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (4, 60.0)  # Conservative — ResearchGate blocks aggressively

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        queries = list(ctx.keywords)
        for company in ctx.company_names:
            if company not in queries:
                queries.append(company)

        for query in queries[:8]:
            await limiter.wait()
            async for lead in self._search_researchers(query, limiter):
                yield lead

    async def _search_researchers(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search ResearchGate for researcher profiles."""
        search_url = (
            f"{RG_BASE}/search/researcher?q={quote_plus(query)}"
        )

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=25000)
                await asyncio.sleep(3)

                html = await page.content()

                # Check for bot detection / login wall
                if any(
                    marker in html.lower()
                    for marker in [
                        "captcha", "access denied", "blocked",
                        "unusual activity", "please verify",
                    ]
                ):
                    logger.warning("ResearchGate bot detection triggered")
                    return

                # Researcher result cards
                profile_cards = await page.query_selector_all(
                    'div[class*="search-result"], '
                    'div[class*="researcher-item"], '
                    'div[class*="nova-legacy-v-person-list-item"], '
                    'div[class*="nova-v-person-list-item"], '
                    'div[class*="PersonListItem"]'
                )

                # Broader fallback
                if not profile_cards:
                    profile_cards = await page.query_selector_all(
                        'div[itemtype="http://schema.org/Person"], '
                        'a[href*="/profile/"]'
                    )

                seen_names: set[str] = set()

                for card in profile_cards[:20]:
                    try:
                        lead = await self._parse_profile_card(card, seen_names)
                        if lead:
                            yield lead
                    except Exception as e:
                        logger.debug(f"Failed to parse ResearchGate profile card: {e}")

        except Exception as e:
            logger.warning(f"ResearchGate search failed for '{query}': {e}")

    async def _parse_profile_card(
        self, card, seen_names: set[str]
    ) -> Lead | None:
        """Parse a single ResearchGate researcher profile card."""
        # Name
        name_el = await card.query_selector(
            'a[class*="display-name"], '
            'a[class*="PersonListItem__name"], '
            'a[class*="nova-legacy-e-link"], '
            'a[class*="nova-e-link"], '
            'a[href*="/profile/"] span, '
            'a[href*="/profile/"]'
        )
        if not name_el:
            return None

        name = (await name_el.inner_text()).strip()
        profile_href = await name_el.get_attribute("href") or ""

        if not name or len(name) < 2 or name.lower() in seen_names:
            return None
        seen_names.add(name.lower())

        profile_url = ""
        if profile_href:
            profile_url = (
                f"{RG_BASE}{profile_href}"
                if profile_href.startswith("/")
                else profile_href
            )

        # Institution / affiliation
        institution = ""
        inst_el = await card.query_selector(
            'span[class*="institution"], '
            'div[class*="institution"], '
            'a[class*="institution"], '
            'span[class*="PersonListItem__institution"], '
            'ul[class*="meta"] li'
        )
        if inst_el:
            institution = (await inst_el.inner_text()).strip()

        # Department
        department = ""
        dept_el = await card.query_selector(
            'span[class*="department"], '
            'div[class*="department"]'
        )
        if dept_el:
            department = (await dept_el.inner_text()).strip()

        # Research interests / skills
        interests: list[str] = []
        interest_els = await card.query_selector_all(
            'a[class*="research-interest"], '
            'span[class*="keyword"], '
            'a[class*="topic"]'
        )
        for int_el in interest_els[:10]:
            interest = (await int_el.inner_text()).strip()
            if interest and interest not in interests:
                interests.append(interest)

        # Stats (publications, citations, etc.)
        stats_text = ""
        stats_el = await card.query_selector(
            'div[class*="stats"], '
            'ul[class*="stats"], '
            'div[class*="PersonListItem__stats"]'
        )
        if stats_el:
            stats_text = (await stats_el.inner_text()).strip()

        publications = 0
        citations = 0

        if stats_text:
            pub_match = re.search(r"(\d[\d,]*)\s*(?:publication|paper)", stats_text, re.I)
            if pub_match:
                publications = int(pub_match.group(1).replace(",", ""))

            cite_match = re.search(r"(\d[\d,]*)\s*(?:citation|cited)", stats_text, re.I)
            if cite_match:
                citations = int(cite_match.group(1).replace(",", ""))

        lead = Lead(
            full_name=name,
            company_name=institution,
            title="Researcher",
            source_platforms=["researchgate"],
            tags=["academic", "researcher"],
        )

        # Parse name parts
        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Profile link
        if profile_url:
            # Extract username from URL: /profile/Name-Surname
            username = ""
            un_match = re.search(r"/profile/([^?/]+)", profile_url)
            if un_match:
                username = un_match.group(1)
            lead.add_profile("researchgate", profile_url, username)

        # Signals
        if publications:
            lead.signals["publication_count"] = publications
        if citations:
            lead.signals["citation_count"] = citations
        if department:
            lead.signals["department"] = department

        if interests:
            lead.signals["research_interests"] = "; ".join(interests)
            lead.bio = f"Research interests: {', '.join(interests)}"
            for interest in interests[:5]:
                lead.tags.append(f"interest:{interest.lower()}")

        # Tags based on metrics
        if citations >= 1000:
            lead.tags.append("highly-cited")
        if publications >= 50:
            lead.tags.append("prolific-author")

        # Tags from affiliation
        if institution:
            inst_lower = institution.lower()
            if any(kw in inst_lower for kw in ["university", "college", "institute"]):
                lead.tags.append("university")
            if any(kw in inst_lower for kw in ["hospital", "medical", "clinic"]):
                lead.tags.append("medical")

        lead.set_scraped_now()
        return lead
