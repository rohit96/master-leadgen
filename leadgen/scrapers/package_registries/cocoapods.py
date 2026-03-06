"""CocoaPods scraper — finds iOS/macOS library authors via browser scraping.

Uses browser-based scraping of cocoapods.org since there is no public
JSON search API. Individual pod specs can be fetched from the CDN.

Extracts author info, podspec metadata, and GitHub profiles.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

COCOAPODS_WEB = "https://cocoapods.org"
COCOAPODS_CDN = "https://cdn.cocoapods.org"
COCOAPODS_SPECS_API = "https://trunk.cocoapods.org/api/v1/pods"


class CocoaPodsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "cocoapods"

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
        seen_authors: set[str] = set()

        for kw in ctx.keywords:
            await limiter.wait()
            async for lead in self._search_pods(kw, limiter, seen_authors):
                yield lead

    async def _search_pods(
        self,
        query: str,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Scrape CocoaPods search results for pod authors."""
        search_url = f"{COCOAPODS_WEB}/?q={quote_plus(query)}"

        try:
            async with get_page() as page:
                await page.goto(
                    search_url, wait_until="domcontentloaded", timeout=25000
                )
                # Wait for search results to load (JS-rendered)
                await asyncio.sleep(4)

                html = await page.content()

                # Check for access issues
                if "captcha" in html.lower() or "access denied" in html.lower():
                    logger.warning("CocoaPods access denied / CAPTCHA")
                    return

                # Pod result cards
                pod_cards = await page.query_selector_all(
                    'div.pod_list_item, '
                    'li.pod_list_item, '
                    'div[class*="pod-list"], '
                    'div[class*="search-result"]'
                )

                # Broader fallback
                if not pod_cards:
                    pod_cards = await page.query_selector_all(
                        'div.container a[href*="/pods/"]'
                    )

                pod_names: list[str] = []

                for card in pod_cards[:20]:
                    try:
                        # Extract pod name from link
                        link_el = await card.query_selector(
                            'a[href*="/pods/"], h2 a, a.pod-title'
                        )
                        if not link_el:
                            link_el = await card.query_selector("a")
                        if not link_el:
                            continue

                        pod_text = (await link_el.inner_text()).strip()
                        href = await link_el.get_attribute("href") or ""

                        # Extract pod name
                        pod_name = ""
                        if "/pods/" in href:
                            pod_name = href.split("/pods/")[-1].strip("/")
                        elif pod_text and len(pod_text) < 100:
                            pod_name = pod_text

                        if pod_name and pod_name not in pod_names:
                            pod_names.append(pod_name)

                    except Exception as e:
                        logger.debug(f"Failed to parse CocoaPods card: {e}")

            # Now fetch pod details via the trunk API for each pod
            for pod_name in pod_names[:15]:
                async for lead in self._fetch_pod_detail(
                    pod_name, limiter, seen
                ):
                    yield lead

        except Exception as e:
            logger.warning(f"CocoaPods browser search failed for '{query}': {e}")

    async def _fetch_pod_detail(
        self,
        pod_name: str,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Fetch pod spec from trunk API and extract author info."""
        try:
            data = await fetch_json(
                f"{COCOAPODS_SPECS_API}/{quote_plus(pod_name)}",
                rate_limiter=limiter,
            )

            if not isinstance(data, dict):
                return

            # Owners (people who can push new versions)
            owners = data.get("owners", []) or []

            # Latest version spec
            versions = data.get("versions", []) or []
            latest_spec: dict = {}
            if versions:
                # Versions are usually newest first
                latest_version = versions[0] if isinstance(versions[0], dict) else {}
                spec = latest_version.get("spec", {}) or {}
                if isinstance(spec, dict):
                    latest_spec = spec

            # Spec metadata
            description = latest_spec.get("summary", "") or latest_spec.get("description", "") or ""
            homepage = latest_spec.get("homepage", "") or ""
            source = latest_spec.get("source", {}) or {}
            license_info = latest_spec.get("license", "") or ""
            if isinstance(license_info, dict):
                license_info = license_info.get("type", "")

            # Source repo
            source_url = ""
            if isinstance(source, dict):
                source_url = source.get("git", "") or source.get("http", "") or ""
            elif isinstance(source, str):
                source_url = source

            # Authors from spec (can be string or dict)
            spec_authors = latest_spec.get("authors", latest_spec.get("author", "")) or ""

            author_entries: list[dict[str, str]] = []
            if isinstance(spec_authors, dict):
                for name, email in spec_authors.items():
                    author_entries.append({
                        "name": name,
                        "email": email if isinstance(email, str) else "",
                    })
            elif isinstance(spec_authors, str) and spec_authors:
                # Could be "Name" or "Name <email>"
                match = re.match(r"^(.+?)\s*<([^>]+)>$", spec_authors.strip())
                if match:
                    author_entries.append({
                        "name": match.group(1).strip(),
                        "email": match.group(2).strip(),
                    })
                else:
                    author_entries.append({
                        "name": spec_authors.strip(),
                        "email": "",
                    })
            elif isinstance(spec_authors, list):
                for a in spec_authors:
                    if isinstance(a, str):
                        author_entries.append({"name": a.strip(), "email": ""})
                    elif isinstance(a, dict):
                        author_entries.append({
                            "name": a.get("name", ""),
                            "email": a.get("email", ""),
                        })

            # Add owners if not already represented
            for owner in owners:
                if not isinstance(owner, dict):
                    continue
                owner_name = owner.get("name", "") or ""
                owner_email = owner.get("email", "") or ""
                if owner_name or owner_email:
                    # Check if already in author_entries
                    already_present = any(
                        e.get("name", "").lower() == owner_name.lower()
                        or (
                            owner_email
                            and e.get("email", "").lower() == owner_email.lower()
                        )
                        for e in author_entries
                    )
                    if not already_present:
                        author_entries.append({
                            "name": owner_name or owner_email.split("@")[0],
                            "email": owner_email,
                        })

            # Version count
            version_count = len(versions)

            for entry in author_entries:
                name = entry.get("name", "")
                email = entry.get("email", "")

                if not name:
                    continue

                dedup_key = (
                    f"{name.lower()}|{email.lower()}"
                    if email
                    else name.lower()
                )
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                lead = Lead(
                    full_name=name,
                    email=email,
                    source_platforms=["cocoapods"],
                    tags=["cocoapods-author", "ios-developer"],
                )

                # Parse name
                parts = name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                # CocoaPods pod page
                lead.add_profile(
                    "cocoapods",
                    f"{COCOAPODS_WEB}/pods/{pod_name}",
                    pod_name,
                )

                # Source repository
                if source_url:
                    clean_url = source_url.replace(".git", "")
                    if "github.com" in clean_url:
                        lead.add_profile("github", clean_url)
                        gh_match = re.search(
                            r"github\.com/([a-zA-Z0-9_-]+)", clean_url
                        )
                        if gh_match:
                            gh_user = gh_match.group(1)
                            lead.add_profile(
                                "github",
                                f"https://github.com/{gh_user}",
                                gh_user,
                            )
                    elif "bitbucket.org" in clean_url:
                        lead.add_profile("bitbucket", clean_url)

                # Homepage
                if homepage:
                    if "github.com" in homepage:
                        lead.add_profile("github", homepage)
                    else:
                        lead.company_domain = homepage

                # Signals
                lead.signals["cocoapods_pod"] = pod_name
                lead.signals["cocoapods_version_count"] = version_count
                lead.signals["cocoapods_license"] = license_info

                if description:
                    lead.bio = description[:500]

                # Platform tags
                platforms = latest_spec.get("platforms", {}) or {}
                if isinstance(platforms, dict):
                    if "ios" in platforms:
                        lead.tags.append("ios")
                    if "osx" in platforms or "macos" in platforms:
                        lead.tags.append("macos")
                    if "tvos" in platforms:
                        lead.tags.append("tvos")
                    if "watchos" in platforms:
                        lead.tags.append("watchos")

                if version_count >= 30:
                    lead.tags.append("prolific-maintainer")
                elif version_count >= 10:
                    lead.tags.append("active-maintainer")

                lead.set_scraped_now()
                yield lead

        except Exception as e:
            logger.debug(f"CocoaPods pod detail failed for '{pod_name}': {e}")
