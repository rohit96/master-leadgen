"""pkg.go.dev scraper — finds Go module authors via browser scraping.

Uses browser-based scraping of pkg.go.dev search results since
there is no public JSON API for search.

Extracts module author info, repository links, and module metadata.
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

GO_PKG_BASE = "https://pkg.go.dev"


class GoPkgScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "go_pkg"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.PACKAGE_REGISTRY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Browser-based: be conservative
        return (5, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        seen_modules: set[str] = set()

        for kw in ctx.keywords:
            await limiter.wait()
            async for lead in self._search_modules(kw, seen_modules):
                yield lead

    async def _search_modules(
        self,
        query: str,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Scrape pkg.go.dev search results for module authors."""
        search_url = f"{GO_PKG_BASE}/search?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(
                    search_url, wait_until="domcontentloaded", timeout=25000
                )
                await asyncio.sleep(3)

                html = await page.content()

                # Check for access issues
                if "captcha" in html.lower() or "access denied" in html.lower():
                    logger.warning("pkg.go.dev access denied / CAPTCHA")
                    return

                # Search result cards
                result_cards = await page.query_selector_all(
                    'div.SearchSnippet, '
                    'div[class*="SearchSnippet"], '
                    'div.LegacySearchSnippet'
                )

                # Broader fallback
                if not result_cards:
                    result_cards = await page.query_selector_all(
                        'div[data-test-id="snippet"]'
                    )

                for card in result_cards[:25]:
                    try:
                        lead = await self._parse_search_card(card, seen)
                        if lead:
                            yield lead
                    except Exception as e:
                        logger.debug(f"Failed to parse Go package card: {e}")

        except Exception as e:
            logger.warning(f"pkg.go.dev browser search failed for '{query}': {e}")

    async def _parse_search_card(self, card, seen: set[str]) -> Lead | None:
        """Parse a single search result card into a Lead."""
        # Module path / link
        link_el = await card.query_selector(
            'a[href*="/"], h2 a, a.SearchSnippet-headerLink'
        )
        if not link_el:
            return None

        module_path = (await link_el.inner_text()).strip()
        href = await link_el.get_attribute("href") or ""

        if not module_path:
            return None

        # Deduplicate by module path
        dedup_key = module_path.lower()
        if dedup_key in seen:
            return None
        seen.add(dedup_key)

        # Full URL
        module_url = (
            f"{GO_PKG_BASE}{href}" if href.startswith("/") else href
        )

        # Synopsis / description
        synopsis = ""
        synopsis_el = await card.query_selector(
            'p.SearchSnippet-synopsis, '
            'p[class*="synopsis"], '
            'div[class*="synopsis"]'
        )
        if synopsis_el:
            synopsis = (await synopsis_el.inner_text()).strip()

        # Version info
        version = ""
        version_el = await card.query_selector(
            'span.SearchSnippet-version, '
            'span[class*="version"]'
        )
        if version_el:
            version = (await version_el.inner_text()).strip()

        # Published date
        published = ""
        published_el = await card.query_selector(
            'span.SearchSnippet-published, '
            'span[class*="published"]'
        )
        if published_el:
            published = (await published_el.inner_text()).strip()

        # Import count
        import_count = ""
        import_el = await card.query_selector(
            'span.SearchSnippet-importedBy, '
            'span[class*="imported"], '
            'a[href*="importedby"]'
        )
        if import_el:
            import_count = (await import_el.inner_text()).strip()

        # License
        license_info = ""
        license_el = await card.query_selector(
            'span.SearchSnippet-license, '
            'span[class*="license"]'
        )
        if license_el:
            license_info = (await license_el.inner_text()).strip()

        # Extract GitHub username from module path
        # e.g., github.com/username/repo
        github_username = ""
        github_url = ""
        gh_match = re.match(
            r"github\.com/([a-zA-Z0-9_-]+)(/[a-zA-Z0-9_.-]+)?",
            module_path,
        )
        if gh_match:
            github_username = gh_match.group(1)
            github_url = f"https://github.com/{github_username}"

        # Build the lead using the GitHub username or module path as identity
        lead_name = github_username or module_path.split("/")[-1]

        lead = Lead(
            full_name=lead_name,
            source_platforms=["go_pkg"],
            tags=["go-pkg-author", "go-developer"],
        )

        # Module profile
        if module_url:
            lead.add_profile("go_pkg", module_url, module_path)

        # GitHub profile
        if github_username:
            lead.add_profile("github", github_url, github_username)

        # Full repo URL
        if "github.com" in module_path:
            full_repo = f"https://{module_path}"
            lead.add_profile("github", full_repo)

        # Signals
        lead.signals["go_module_path"] = module_path
        if version:
            lead.signals["go_latest_version"] = version
        if published:
            lead.signals["go_published"] = published
        if import_count:
            # Parse import count (e.g., "Imported by 1,234")
            count_match = re.search(r"[\d,]+", import_count)
            if count_match:
                count_val = int(count_match.group().replace(",", ""))
                lead.signals["go_import_count"] = count_val
                if count_val >= 1000:
                    lead.tags.append("popular-package")
        if license_info:
            lead.signals["go_license"] = license_info

        if synopsis:
            lead.bio = synopsis[:500]

        lead.set_scraped_now()
        return lead
