"""Healthgrades scraper — finds healthcare providers via browser scraping.

Uses Playwright to search Healthgrades.com for healthcare provider profiles
and extract data including name, specialty, practice/hospital affiliation,
ratings, patient reviews, and contact information.

Healthgrades uses JS-heavy rendering, so browser-based access is required.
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

HG_BASE = "https://www.healthgrades.com"


class HealthgradesScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "healthgrades"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.HEALTHCARE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (4, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return "healthcare" in ctx.target_industries or any(
            kw in " ".join(ctx.keywords).lower()
            for kw in [
                "doctor", "physician", "surgeon", "dentist", "therapist",
                "healthcare", "medical", "nurse practitioner", "specialist",
            ]
        )

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        queries: list[str] = []
        for kw in ctx.keywords:
            queries.append(kw)

        # Combine keywords with locations for more targeted searches
        if ctx.locations and ctx.keywords:
            for kw in ctx.keywords[:3]:
                for loc in ctx.locations[:3]:
                    combined = f"{kw} in {loc}"
                    if combined not in queries:
                        queries.append(combined)

        for query in queries[:8]:
            await limiter.wait()
            async for lead in self._search_providers(query, limiter):
                yield lead

    async def _search_providers(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search Healthgrades for healthcare provider profiles."""
        search_url = f"{HG_BASE}/find-a-doctor?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=30000)
                await asyncio.sleep(4)

                html = await page.content()

                # Check for bot detection
                if any(
                    marker in html.lower()
                    for marker in [
                        "captcha", "access denied", "blocked",
                        "unusual activity", "verify you are human",
                        "just a moment",
                    ]
                ):
                    logger.warning("Healthgrades bot detection triggered")
                    return

                # Provider result cards
                provider_cards = await page.query_selector_all(
                    'div[data-testid="provider-card"], '
                    'div[class*="ProviderCard"], '
                    'div[class*="provider-card"], '
                    'div[class*="doctor-card"], '
                    'li[class*="search-result"]'
                )

                # Broader fallback
                if not provider_cards:
                    provider_cards = await page.query_selector_all(
                        'div[class*="result-card"], '
                        'article[class*="provider"], '
                        'a[href*="/physician/dr-"]'
                    )

                seen_names: set[str] = set()

                for card in provider_cards[:25]:
                    try:
                        lead = await self._parse_provider_card(card, seen_names)
                        if lead:
                            yield lead
                    except Exception as e:
                        logger.debug(f"Failed to parse Healthgrades provider card: {e}")

        except Exception as e:
            logger.warning(f"Healthgrades search failed for '{query}': {e}")

    async def _parse_provider_card(
        self, card, seen_names: set[str]
    ) -> Lead | None:
        """Parse a single Healthgrades provider card."""
        # Provider name
        name_el = await card.query_selector(
            'a[data-testid="provider-name"], '
            'a[class*="provider-name"], '
            'h2[class*="provider-name"] a, '
            'a[class*="ProviderName"], '
            'a[href*="/physician/"]'
        )
        if not name_el:
            name_el = await card.query_selector("h2 a, h3 a")
        if not name_el:
            return None

        raw_name = (await name_el.inner_text()).strip()
        profile_href = await name_el.get_attribute("href") or ""

        # Clean name — remove "Dr." prefix and credential suffixes
        name = re.sub(r"^Dr\.?\s*", "", raw_name).strip()
        # Remove trailing credentials like ", MD", ", DO", ", DDS"
        credential = ""
        cred_match = re.search(r",\s*([A-Z]{2,}(?:\s*,\s*[A-Z]{2,})*)$", name)
        if cred_match:
            credential = cred_match.group(1).strip()
            name = name[:cred_match.start()].strip()

        if not name or len(name) < 2 or name.lower() in seen_names:
            return None
        seen_names.add(name.lower())

        profile_url = ""
        if profile_href:
            profile_url = (
                f"{HG_BASE}{profile_href}"
                if profile_href.startswith("/")
                else profile_href
            )

        # Specialty
        specialty = ""
        spec_el = await card.query_selector(
            'span[data-testid="provider-specialty"], '
            'div[class*="specialty"], '
            'span[class*="Specialty"], '
            'p[class*="specialty"]'
        )
        if spec_el:
            specialty = (await spec_el.inner_text()).strip()

        # Practice / hospital name
        practice = ""
        practice_el = await card.query_selector(
            'span[data-testid="practice-name"], '
            'div[class*="practice"], '
            'span[class*="PracticeName"], '
            'a[class*="practice"]'
        )
        if practice_el:
            practice = (await practice_el.inner_text()).strip()

        # Location / address
        location = ""
        loc_el = await card.query_selector(
            'span[data-testid="provider-location"], '
            'div[class*="address"], '
            'span[class*="Location"], '
            'p[class*="location"]'
        )
        if loc_el:
            location = (await loc_el.inner_text()).strip()

        # Phone
        phone = ""
        phone_el = await card.query_selector(
            'a[href^="tel:"], '
            'span[class*="phone"], '
            'span[data-testid="phone"]'
        )
        if phone_el:
            phone_text = (await phone_el.inner_text()).strip()
            phone_match = re.search(r"[\d()\-.\s+]{7,}", phone_text)
            if phone_match:
                phone = phone_match.group(0).strip()

        # Rating
        rating = ""
        rating_el = await card.query_selector(
            'span[data-testid="star-rating"], '
            'span[class*="rating-num"], '
            'div[class*="StarRating"] span, '
            'span[class*="overall-rating"]'
        )
        if rating_el:
            rating_text = (await rating_el.inner_text()).strip()
            rating_match = re.search(r"([\d.]+)", rating_text)
            if rating_match:
                rating = rating_match.group(1)

        # Review count
        review_count = ""
        review_el = await card.query_selector(
            'span[data-testid="review-count"], '
            'span[class*="review-count"], '
            'a[class*="reviews"]'
        )
        if review_el:
            review_text = (await review_el.inner_text()).strip()
            review_match = re.search(r"(\d+)", review_text)
            if review_match:
                review_count = review_match.group(1)

        # Years of experience
        experience = ""
        exp_el = await card.query_selector(
            'span[data-testid="experience"], '
            'span[class*="experience"], '
            'div[class*="experience"]'
        )
        if exp_el:
            exp_text = (await exp_el.inner_text()).strip()
            exp_match = re.search(r"(\d+)", exp_text)
            if exp_match:
                experience = exp_match.group(1)

        # Accepting new patients
        accepting_patients = False
        accepting_el = await card.query_selector(
            'span[class*="accepting"], '
            'div[class*="accepting"], '
            'span[data-testid="accepting-patients"]'
        )
        if accepting_el:
            accepting_text = (await accepting_el.inner_text()).strip().lower()
            if "accepting" in accepting_text and "not" not in accepting_text:
                accepting_patients = True

        # Build title
        title = credential if credential else "Healthcare Provider"
        if specialty:
            title = f"{specialty}" if not credential else f"{specialty}, {credential}"

        lead = Lead(
            full_name=name,
            title=title,
            company_name=practice,
            phone=phone,
            location=location,
            industry=specialty or "healthcare",
            source_platforms=["healthgrades"],
            tags=["healthcare"],
        )

        # Parse name parts
        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        # Parse location into components
        if location:
            loc_parts = [p.strip() for p in location.split(",")]
            if len(loc_parts) >= 2:
                lead.city = loc_parts[0]
                # Try to extract state from last part
                state_match = re.search(r"([A-Z]{2})", loc_parts[-1])
                if state_match:
                    lead.state = state_match.group(1)

        # Profile link
        if profile_url:
            lead.add_profile("healthgrades", profile_url)

        # Signals
        if credential:
            lead.signals["credential"] = credential
        if specialty:
            lead.signals["specialty"] = specialty
            lead.tags.append(f"specialty:{specialty.lower().replace(' ', '-')}")
        if rating:
            lead.signals["rating"] = float(rating)
        if review_count:
            lead.signals["review_count"] = int(review_count)
        if experience:
            lead.signals["years_experience"] = int(experience)
        if accepting_patients:
            lead.signals["accepting_new_patients"] = True
            lead.tags.append("accepting-patients")

        # Tags based on credentials
        if credential:
            cred_upper = credential.upper()
            if "MD" in cred_upper:
                lead.tags.append("physician")
            if "DO" in cred_upper:
                lead.tags.append("osteopathic")
            if "DDS" in cred_upper or "DMD" in cred_upper:
                lead.tags.append("dentist")
            if "NP" in cred_upper:
                lead.tags.append("nurse-practitioner")
            if "PA" in cred_upper:
                lead.tags.append("physician-assistant")

        # Tags based on metrics
        try:
            if rating and float(rating) >= 4.5:
                lead.tags.append("top-rated")
            if review_count and int(review_count) >= 50:
                lead.tags.append("highly-reviewed")
            if experience and int(experience) >= 20:
                lead.tags.append("veteran-provider")
        except ValueError:
            pass

        lead.set_scraped_now()
        return lead
