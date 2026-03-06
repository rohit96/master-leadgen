"""Behance scraper — finds creative professionals (designers, artists, photographers).

Attempts the Behance API first (requires BEHANCE_API_KEY), then falls back
to browser-based scraping of the public search page.
"""
from __future__ import annotations

import asyncio
import logging
import os
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

BEHANCE_API = "https://www.behance.net/v2"
BEHANCE_WEB = "https://www.behance.net"


class BehanceScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "behance"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.CREATIVE

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (10, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    def _has_api_key(self) -> bool:
        return bool(os.getenv("BEHANCE_API_KEY"))

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        queries = list(ctx.keywords)
        for company in ctx.company_names:
            if company not in queries:
                queries.append(company)

        for query in queries[:15]:
            if self._has_api_key():
                try:
                    async for lead in self._search_api(query, limiter):
                        yield lead
                    continue  # API succeeded, skip browser fallback
                except Exception as e:
                    logger.info(f"Behance API failed, falling back to browser: {e}")

            # Browser fallback
            await limiter.wait()
            async for lead in self._search_browser(query):
                yield lead

    async def _search_api(
        self, query: str, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search Behance users via the official API."""
        api_key = os.getenv("BEHANCE_API_KEY", "")
        url = f"{BEHANCE_API}/users"
        params = {
            "q": query,
            "client_id": api_key,
            "per_page": 20,
        }

        try:
            data = await fetch_json(
                url,
                params=params,
                rate_limiter=limiter,
            )
        except Exception as e:
            logger.debug(f"Behance API request failed: {e}")
            raise

        users = data.get("users", []) if isinstance(data, dict) else []

        for user in users:
            lead = self._parse_api_user(user, query)
            if lead:
                yield lead

    def _parse_api_user(self, user: dict, query: str) -> Lead | None:
        """Parse a user object from the Behance API response."""
        first_name = user.get("first_name", "").strip()
        last_name = user.get("last_name", "").strip()
        display_name = user.get("display_name", "").strip()

        full_name = display_name or f"{first_name} {last_name}".strip()
        if not full_name or len(full_name) < 2:
            return None

        username = user.get("username", "")
        profile_url = user.get("url", "")
        if not profile_url and username:
            profile_url = f"{BEHANCE_WEB}/{username}"

        location = user.get("city", "")
        country = user.get("country", "")
        if country and location:
            location = f"{location}, {country}"
        elif country:
            location = country

        occupation = user.get("occupation", "") or ""
        company_name = user.get("company", "") or ""

        # Fields/skills
        fields = user.get("fields", []) or []
        field_names = []
        for f in fields:
            if isinstance(f, str):
                field_names.append(f)
            elif isinstance(f, dict):
                field_names.append(f.get("name", ""))

        # Stats
        stats = user.get("stats", {}) or {}
        followers = stats.get("followers", 0)
        following = stats.get("following", 0)
        appreciations = stats.get("appreciations", 0)
        views = stats.get("views", 0)
        project_views = stats.get("project_views", 0)

        # Social links
        social_links = user.get("social_links", []) or []

        lead = Lead(
            full_name=full_name,
            first_name=first_name or (full_name.split(None, 1)[0] if full_name else ""),
            last_name=last_name or (full_name.split(None, 1)[1] if len(full_name.split(None, 1)) > 1 else ""),
            title=occupation[:200] if occupation else "Designer",
            company_name=company_name,
            location=location,
            country=country,
            bio=occupation[:500],
            source_platforms=["behance"],
            tags=["creative", "designer"],
        )

        if profile_url:
            lead.add_profile("behance", profile_url, username)

        # Social links
        for link in social_links:
            if not isinstance(link, dict):
                continue
            link_url = link.get("url", "")
            service = link.get("service_name", "").lower()
            if not link_url:
                continue
            if "linkedin" in service or "linkedin.com" in link_url:
                lead.add_profile("linkedin", link_url)
            elif "twitter" in service or "twitter.com" in link_url or "x.com" in link_url:
                lead.add_profile("twitter", link_url)
            elif "dribbble" in service or "dribbble.com" in link_url:
                lead.add_profile("dribbble", link_url)
            elif "github" in service or "github.com" in link_url:
                lead.add_profile("github", link_url)
            elif "instagram" in service or "instagram.com" in link_url:
                lead.add_profile("instagram", link_url)
            else:
                if not lead.company_domain:
                    lead.company_domain = link_url

        # Signals
        lead.signals["behance_followers"] = followers
        lead.signals["behance_following"] = following
        lead.signals["behance_appreciations"] = appreciations
        lead.signals["behance_views"] = views
        lead.signals["behance_project_views"] = project_views

        if field_names:
            lead.signals["creative_fields"] = "; ".join(field_names)
            for field_name in field_names:
                lead.tags.append(f"field:{field_name.lower()}")

        lead.set_scraped_now()
        return lead

    async def _search_browser(self, query: str) -> AsyncIterator[Lead]:
        """Fallback: browser-based scraping of Behance user search."""
        search_url = f"{BEHANCE_WEB}/search/users?search={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(3)

                html = await page.content()

                # Check for access issues
                if "captcha" in html.lower() or "access denied" in html.lower():
                    logger.warning("Behance access denied / CAPTCHA")
                    return

                # User cards in search results
                # Behance uses various card structures
                user_cards = await page.query_selector_all(
                    'div[class*="UserCard"], '
                    'div[class*="user-card"], '
                    'a[class*="UserInfo"], '
                    'div[class*="SearchCard"]'
                )

                # Broader fallback
                if not user_cards:
                    user_cards = await page.query_selector_all(
                        'div[class*="ContentGrid"] > div'
                    )

                seen_names: set[str] = set()

                for card in user_cards[:20]:
                    try:
                        # Find name/link
                        link_el = await card.query_selector(
                            'a[href*="behance.net/"], a[class*="name"], h3 a, h2 a'
                        )
                        if not link_el:
                            link_el = await card.query_selector("a")
                        if not link_el:
                            continue

                        name = (await link_el.inner_text()).strip()
                        href = await link_el.get_attribute("href") or ""

                        if not name or len(name) < 2 or name in seen_names:
                            continue
                        # Skip non-name text
                        if name.lower() in (
                            "follow", "view", "more", "see all", "hire",
                        ):
                            continue
                        seen_names.add(name)

                        profile_url = (
                            f"{BEHANCE_WEB}{href}"
                            if href.startswith("/")
                            else href
                        )

                        # Try to get occupation/title
                        occupation = ""
                        occ_el = await card.query_selector(
                            'span[class*="occupation"], '
                            'p[class*="subtitle"], '
                            'span[class*="field"]'
                        )
                        if occ_el:
                            occupation = (await occ_el.inner_text()).strip()

                        # Location
                        location = ""
                        loc_el = await card.query_selector(
                            'span[class*="location"], p[class*="location"]'
                        )
                        if loc_el:
                            location = (await loc_el.inner_text()).strip()

                        lead = Lead(
                            full_name=name,
                            title=occupation[:200] if occupation else "Designer",
                            location=location,
                            source_platforms=["behance"],
                            tags=["creative", "designer"],
                        )

                        parts = name.split(None, 1)
                        lead.first_name = parts[0] if parts else ""
                        lead.last_name = parts[1] if len(parts) > 1 else ""

                        if profile_url and "behance.net" in profile_url:
                            username = ""
                            un_match = re.search(
                                r"behance\.net/([a-zA-Z0-9_-]+)", profile_url
                            )
                            if un_match:
                                username = un_match.group(1)
                            lead.add_profile("behance", profile_url, username)

                        if occupation:
                            lead.bio = occupation[:500]

                        lead.set_scraped_now()
                        yield lead

                    except Exception as e:
                        logger.debug(f"Failed to parse Behance user card: {e}")

        except Exception as e:
            logger.warning(f"Behance browser search failed for '{query}': {e}")
