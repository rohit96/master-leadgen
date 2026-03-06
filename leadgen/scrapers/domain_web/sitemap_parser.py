"""Sitemap XML parser — discovers team/about pages and extracts people info.

Fetches /sitemap.xml from target domains, identifies team/about/leadership
pages from the URL list, then scrapes those pages for names, titles, and
contact info. Uses HTTP strategy for the sitemap fetch and browser for
individual page scraping when needed.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator
from xml.etree import ElementTree

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.browser import get_page
from leadgen.net.http_client import fetch
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

# URL path patterns that commonly point to team/about/leadership pages
TEAM_URL_PATTERNS = re.compile(
    r"/(team|about|about-us|our-team|leadership|people|staff|founders|"
    r"management|executives|who-we-are|company|meet-the-team|"
    r"board|advisors|partners)(/|$)",
    re.IGNORECASE,
)

# Patterns for extracting person names and titles from page text
NAME_TITLE_PATTERN = re.compile(
    r"(?P<name>[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3})\s*[-\u2013|,]\s*"
    r"(?P<title>(?:(?:Co-)?(?:Founder|CEO|CTO|COO|CFO|CMO|CPO|CRO|"
    r"VP|Director|Head|Manager|Lead|Principal|Partner|President|"
    r"Chief|SVP|EVP|Chairman|Chairwoman)[\w\s,&/]*?))"
    r"(?:\.|$|\n)",
    re.MULTILINE,
)

# XML namespace for sitemaps
SITEMAP_NS = {"sm": "http://www.sitemaps.org/schemas/sitemap/0.9"}


class SitemapParserScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "sitemap_parser"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DOMAIN_WEB

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.HTTP

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (10, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.domain_names or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        # Build domain list from context
        domains = list(ctx.domain_names)
        for company in ctx.company_names:
            slug = re.sub(r"[^a-z0-9]", "", company.lower())
            domains.extend([f"{slug}.com", f"{slug}.io", f"{slug}.co"])

        seen_domains: set[str] = set()

        for domain in domains[:20]:
            domain = domain.strip().lower()
            if domain in seen_domains:
                continue
            seen_domains.add(domain)

            async for lead in self._process_domain(domain, ctx, limiter):
                yield lead

    async def _process_domain(
        self, domain: str, ctx: SearchContext, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Fetch sitemap.xml and process team-related pages."""
        sitemap_urls = await self._fetch_sitemap_urls(domain, limiter)

        if not sitemap_urls:
            logger.debug(f"No sitemap found for {domain}")
            return

        # Filter for team/about pages
        team_urls = [
            url for url in sitemap_urls if TEAM_URL_PATTERNS.search(url)
        ]

        if not team_urls:
            logger.debug(f"No team pages found in sitemap for {domain}")
            return

        logger.info(
            f"Found {len(team_urls)} team/about pages in {domain} sitemap"
        )

        seen_names: set[str] = set()
        for url in team_urls[:10]:
            async for lead in self._scrape_team_page(
                url, domain, ctx, seen_names, limiter
            ):
                yield lead

    async def _fetch_sitemap_urls(
        self, domain: str, limiter: RateLimiter
    ) -> list[str]:
        """Fetch and parse sitemap.xml, returning all URLs found."""
        all_urls: list[str] = []

        # Try common sitemap locations
        sitemap_paths = [
            f"https://{domain}/sitemap.xml",
            f"https://www.{domain}/sitemap.xml",
            f"https://{domain}/sitemap_index.xml",
        ]

        for sitemap_url in sitemap_paths:
            try:
                resp = await fetch(sitemap_url, rate_limiter=limiter)
                if resp.status_code != 200:
                    continue

                xml_text = resp.text
                urls = self._parse_sitemap_xml(xml_text, domain)
                all_urls.extend(urls)

                if all_urls:
                    break  # Found a valid sitemap

            except Exception as e:
                logger.debug(f"Sitemap fetch failed for {sitemap_url}: {e}")
                continue

        return all_urls

    def _parse_sitemap_xml(self, xml_text: str, domain: str) -> list[str]:
        """Parse sitemap XML and extract URLs."""
        urls: list[str] = []

        try:
            root = ElementTree.fromstring(xml_text)

            # Handle sitemap index (contains links to other sitemaps)
            sitemapindex_els = root.findall(
                ".//sm:sitemap/sm:loc", SITEMAP_NS
            )
            if sitemapindex_els:
                # This is a sitemap index; collect referenced sitemap URLs
                # We won't recurse into them for efficiency, but return
                # them so team patterns can be matched on sitemap URLs too
                for el in sitemapindex_els:
                    if el.text:
                        urls.append(el.text.strip())
                return urls

            # Handle regular sitemap (contains page URLs)
            url_els = root.findall(".//sm:url/sm:loc", SITEMAP_NS)
            for el in url_els:
                if el.text:
                    urls.append(el.text.strip())

            # Try without namespace (some sitemaps don't use it)
            if not urls:
                url_els = root.findall(".//url/loc")
                for el in url_els:
                    if el.text:
                        urls.append(el.text.strip())

                # Also try finding loc elements directly
                if not urls:
                    loc_els = root.findall(".//loc")
                    for el in loc_els:
                        if el.text:
                            urls.append(el.text.strip())

        except ElementTree.ParseError as e:
            logger.debug(f"XML parse error for {domain} sitemap: {e}")

            # Fallback: regex extraction of URLs from malformed XML
            url_matches = re.findall(
                r"<loc>\s*(https?://[^<]+)\s*</loc>", xml_text
            )
            urls.extend(url_matches)

        return urls

    async def _scrape_team_page(
        self,
        url: str,
        domain: str,
        ctx: SearchContext,
        seen_names: set[str],
        limiter: RateLimiter,
    ) -> AsyncIterator[Lead]:
        """Scrape a team/about page for person names and titles.

        First tries HTTP fetch with regex extraction; falls back to browser
        rendering for JS-heavy pages.
        """
        # --- Attempt 1: plain HTTP fetch + regex ---
        try:
            resp = await fetch(url, rate_limiter=limiter)
            if resp.status_code == 200:
                html = resp.text

                # Extract names from common HTML patterns
                name_patterns = [
                    r'<h[23][^>]*>\s*([A-Z][a-z]+ [A-Z][a-z]+(?:\s[A-Z][a-z]+)?)\s*</h[23]>',
                    r'"name"\s*:\s*"([A-Z][a-z]+ [A-Z][a-z]+(?:\s[A-Z][a-z]+)?)"',
                    r'itemprop="name"[^>]*>\s*([A-Z][a-z]+ [A-Z][a-z]+(?:\s[A-Z][a-z]+)?)\s*<',
                    r'class="[^"]*name[^"]*"[^>]*>\s*([A-Z][a-z]+ [A-Z][a-z]+(?:\s[A-Z][a-z]+)?)\s*<',
                ]

                for pat in name_patterns:
                    for match in re.finditer(pat, html):
                        person_name = match.group(1).strip()

                        name_key = person_name.lower()
                        if name_key in seen_names:
                            continue

                        if not self._is_valid_name(person_name):
                            continue

                        seen_names.add(name_key)

                        name_parts = person_name.split()
                        first_name = name_parts[0] if name_parts else ""
                        last_name = (
                            name_parts[-1] if len(name_parts) > 1 else ""
                        )

                        lead = Lead(
                            full_name=person_name,
                            first_name=first_name,
                            last_name=last_name,
                            company_domain=domain,
                            lead_type=LeadType.PERSON,
                            source_platforms=["sitemap_parser"],
                            tags=["team-page"],
                        )

                        # Match company name from context
                        for company in ctx.company_names:
                            if company.lower() in domain.lower():
                                lead.company_name = company
                                break
                        if not lead.company_name:
                            lead.company_name = domain.split(".")[0].title()

                        lead.signals["sitemap_source_url"] = url

                        # Look for LinkedIn URLs near the name
                        name_pos = html.find(person_name)
                        if name_pos >= 0:
                            snippet = html[
                                max(0, name_pos - 200) : name_pos + 500
                            ]
                            li_match = re.search(
                                r'https?://(?:www\.)?linkedin\.com/in/[a-zA-Z0-9_-]+',
                                snippet,
                            )
                            if li_match:
                                lead.add_profile("linkedin", li_match.group(0))

                        lead.set_scraped_now()
                        yield lead

                # If we found names via HTTP, we're done with this page
                if seen_names:
                    return

        except Exception as e:
            logger.debug(f"HTTP team page fetch failed for {url}: {e}")

        # --- Attempt 2: browser rendering for JS-heavy pages ---
        try:
            async with get_page() as page:
                await page.goto(
                    url, wait_until="domcontentloaded", timeout=15000
                )
                await asyncio.sleep(2)

                body = await page.query_selector("body")
                if not body:
                    return

                page_text = (await body.inner_text()).strip()
                if not page_text:
                    return

                # Extract names + titles using regex patterns
                for match in NAME_TITLE_PATTERN.finditer(page_text):
                    person_name = match.group("name").strip()
                    person_title = match.group("title").strip()

                    name_key = person_name.lower()
                    if name_key in seen_names:
                        continue

                    if not self._is_valid_name(person_name):
                        continue

                    seen_names.add(name_key)

                    name_parts = person_name.split()
                    first_name = name_parts[0] if name_parts else ""
                    last_name = (
                        name_parts[-1] if len(name_parts) > 1 else ""
                    )

                    lead = Lead(
                        full_name=person_name,
                        first_name=first_name,
                        last_name=last_name,
                        title=person_title[:100],
                        company_domain=domain,
                        lead_type=LeadType.PERSON,
                        source_platforms=["sitemap_parser"],
                        tags=["team-page"],
                    )

                    for company in ctx.company_names:
                        if company.lower() in domain.lower():
                            lead.company_name = company
                            break
                    if not lead.company_name:
                        lead.company_name = domain.split(".")[0].title()

                    lead.signals["sitemap_source_url"] = url
                    lead.set_scraped_now()
                    yield lead

                # Also look for structured team member elements
                async for lead in self._extract_structured_team(
                    page, url, domain, ctx, seen_names
                ):
                    yield lead

        except Exception as e:
            logger.debug(f"Browser team page scrape failed for {url}: {e}")

    async def _extract_structured_team(
        self,
        page,
        url: str,
        domain: str,
        ctx: SearchContext,
        seen_names: set[str],
    ) -> AsyncIterator[Lead]:
        """Extract team members from structured HTML elements."""
        try:
            # Common patterns for team member cards
            member_els = await page.query_selector_all(
                '[class*="team-member"], '
                '[class*="person"], '
                '[class*="staff"], '
                '[class*="leadership"], '
                '[class*="bio-card"], '
                '[class*="member-card"], '
                '[class*="executive"]'
            )

            for el in member_els[:30]:
                name_el = await el.query_selector(
                    'h2, h3, h4, h5, '
                    '[class*="name"], '
                    'strong, '
                    '[class*="title-name"]'
                )
                title_el = await el.query_selector(
                    '[class*="title"], '
                    '[class*="position"], '
                    '[class*="role"], '
                    'p, span'
                )

                if not name_el:
                    continue

                person_name = (await name_el.inner_text()).strip()
                person_title = ""
                if title_el:
                    person_title = (await title_el.inner_text()).strip()

                if not person_name or len(person_name) < 3:
                    continue

                name_key = person_name.lower()
                if name_key in seen_names:
                    continue

                if not self._is_valid_name(person_name):
                    continue

                seen_names.add(name_key)

                name_parts = person_name.split()
                first_name = name_parts[0] if name_parts else ""
                last_name = name_parts[-1] if len(name_parts) > 1 else ""

                lead = Lead(
                    full_name=person_name,
                    first_name=first_name,
                    last_name=last_name,
                    title=person_title[:100],
                    company_domain=domain,
                    lead_type=LeadType.PERSON,
                    source_platforms=["sitemap_parser"],
                    tags=["team-page"],
                )

                for company in ctx.company_names:
                    if company.lower() in domain.lower():
                        lead.company_name = company
                        break
                if not lead.company_name:
                    lead.company_name = domain.split(".")[0].title()

                # Check for LinkedIn links within the card
                li_el = await el.query_selector('a[href*="linkedin.com"]')
                if li_el:
                    li_url = await li_el.get_attribute("href") or ""
                    if li_url:
                        lead.add_profile("linkedin", li_url)

                # Check for Twitter links
                tw_el = await el.query_selector(
                    'a[href*="twitter.com"], a[href*="x.com"]'
                )
                if tw_el:
                    tw_url = await tw_el.get_attribute("href") or ""
                    if tw_url:
                        lead.add_profile("twitter", tw_url)

                # Check for email links
                email_el = await el.query_selector('a[href^="mailto:"]')
                if email_el:
                    mailto = await email_el.get_attribute("href") or ""
                    email = mailto.replace("mailto:", "").split("?")[0].strip()
                    if email and "@" in email:
                        lead.email = email

                lead.signals["sitemap_source_url"] = url
                lead.set_scraped_now()
                yield lead

        except Exception as e:
            logger.debug(f"Structured team extraction failed for {url}: {e}")

    @staticmethod
    def _is_valid_name(name: str) -> bool:
        """Check if a string looks like a valid person name."""
        # Must have at least 2 parts (first + last)
        parts = name.split()
        if len(parts) < 2 or len(parts) > 5:
            return False

        # Each part should start with uppercase
        for part in parts:
            if not part[0].isupper():
                return False

        # Filter out common non-name strings
        skip_words = {
            "read", "more", "learn", "view", "click", "here",
            "about", "our", "the", "and", "team", "meet",
            "contact", "join", "see", "all", "new", "get",
            "privacy", "policy", "terms", "service", "copyright",
        }
        if any(p.lower() in skip_words for p in parts):
            return False

        # Name should be reasonable length
        if len(name) < 4 or len(name) > 60:
            return False

        return True
