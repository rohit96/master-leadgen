"""Maven Central scraper — finds Java/Kotlin artifact developers.

Uses the public Maven Central Search API (no auth required):
  - Search: https://search.maven.org/solrsearch/select?q={query}
  - POM metadata for developer info

Extracts developer name, email, organization, and artifact statistics.
"""
from __future__ import annotations

import logging
import re
from typing import AsyncIterator
from xml.etree import ElementTree

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch, fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

MAVEN_SEARCH_API = "https://search.maven.org/solrsearch/select"
MAVEN_CENTRAL_REPO = "https://repo1.maven.org/maven2"


class MavenCentralScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "maven_central"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.PACKAGE_REGISTRY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Maven Central search is generous
        return (20, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        seen_developers: set[str] = set()

        for kw in ctx.keywords:
            async for lead in self._search_artifacts(kw, limiter, seen_developers):
                yield lead

    async def _search_artifacts(
        self,
        query: str,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Search Maven Central artifacts and extract developer info."""
        try:
            data = await fetch_json(
                MAVEN_SEARCH_API,
                rate_limiter=limiter,
                params={
                    "q": query,
                    "rows": 30,
                    "wt": "json",
                },
            )

            if not isinstance(data, dict):
                return

            response = data.get("response", {})
            if not isinstance(response, dict):
                return

            docs = response.get("docs", [])
            if not isinstance(docs, list):
                return

            for doc in docs:
                if not isinstance(doc, dict):
                    continue

                group_id = doc.get("g", "") or ""
                artifact_id = doc.get("a", "") or ""
                latest_version = doc.get("latestVersion", "") or ""
                version_count = doc.get("versionCount", 0)

                if not group_id or not artifact_id:
                    continue

                # Fetch POM for developer info
                async for lead in self._fetch_pom_developers(
                    group_id=group_id,
                    artifact_id=artifact_id,
                    version=latest_version,
                    version_count=version_count,
                    limiter=limiter,
                    seen=seen,
                ):
                    yield lead

        except Exception as e:
            logger.debug(f"Maven Central search failed for '{query}': {e}")

    async def _fetch_pom_developers(
        self,
        group_id: str,
        artifact_id: str,
        version: str,
        version_count: int,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Fetch POM XML and extract developer information."""
        if not version:
            return

        # Build POM URL: group.id -> group/id in path
        group_path = group_id.replace(".", "/")
        pom_url = (
            f"{MAVEN_CENTRAL_REPO}/{group_path}/{artifact_id}"
            f"/{version}/{artifact_id}-{version}.pom"
        )

        try:
            resp = await fetch(
                pom_url,
                rate_limiter=limiter,
                headers={"Accept": "application/xml"},
            )
            pom_xml = resp.text

            if not pom_xml or "<project" not in pom_xml:
                return

            # Parse XML
            # Strip namespace for easier parsing
            pom_xml_clean = re.sub(r'\sxmlns="[^"]+"', "", pom_xml, count=1)
            root = ElementTree.fromstring(pom_xml_clean)

            # Extract project metadata
            description_el = root.find("description")
            description = (
                description_el.text.strip()
                if description_el is not None and description_el.text
                else ""
            )

            url_el = root.find("url")
            project_url = (
                url_el.text.strip()
                if url_el is not None and url_el.text
                else ""
            )

            # SCM (source control)
            scm = root.find("scm")
            scm_url = ""
            if scm is not None:
                scm_url_el = scm.find("url")
                if scm_url_el is not None and scm_url_el.text:
                    scm_url = scm_url_el.text.strip()

            # Organization
            org = root.find("organization")
            org_name = ""
            org_url = ""
            if org is not None:
                org_name_el = org.find("name")
                org_url_el = org.find("url")
                if org_name_el is not None and org_name_el.text:
                    org_name = org_name_el.text.strip()
                if org_url_el is not None and org_url_el.text:
                    org_url = org_url_el.text.strip()

            # License
            licenses_el = root.find("licenses")
            license_name = ""
            if licenses_el is not None:
                first_license = licenses_el.find("license")
                if first_license is not None:
                    lic_name_el = first_license.find("name")
                    if lic_name_el is not None and lic_name_el.text:
                        license_name = lic_name_el.text.strip()

            # Developers
            developers_el = root.find("developers")
            if developers_el is None:
                return

            for dev in developers_el.findall("developer"):
                dev_name_el = dev.find("name")
                dev_email_el = dev.find("email")
                dev_url_el = dev.find("url")
                dev_org_el = dev.find("organization")
                dev_org_url_el = dev.find("organizationUrl")
                dev_id_el = dev.find("id")
                dev_roles_el = dev.find("roles")

                dev_name = (
                    dev_name_el.text.strip()
                    if dev_name_el is not None and dev_name_el.text
                    else ""
                )
                dev_email = (
                    dev_email_el.text.strip()
                    if dev_email_el is not None and dev_email_el.text
                    else ""
                )
                dev_url = (
                    dev_url_el.text.strip()
                    if dev_url_el is not None and dev_url_el.text
                    else ""
                )
                dev_id = (
                    dev_id_el.text.strip()
                    if dev_id_el is not None and dev_id_el.text
                    else ""
                )
                dev_org_name = (
                    dev_org_el.text.strip()
                    if dev_org_el is not None and dev_org_el.text
                    else org_name
                )
                dev_org_url_val = (
                    dev_org_url_el.text.strip()
                    if dev_org_url_el is not None and dev_org_url_el.text
                    else org_url
                )

                # Roles
                roles: list[str] = []
                if dev_roles_el is not None:
                    for role_el in dev_roles_el.findall("role"):
                        if role_el.text:
                            roles.append(role_el.text.strip())

                if not dev_name:
                    continue

                dedup_key = (
                    f"{dev_name.lower()}|{dev_email.lower()}"
                    if dev_email
                    else dev_name.lower()
                )
                if dedup_key in seen:
                    continue
                seen.add(dedup_key)

                lead = Lead(
                    full_name=dev_name,
                    email=dev_email,
                    company_name=dev_org_name,
                    source_platforms=["maven_central"],
                    tags=["maven-developer", "java-developer"],
                )

                # Parse name
                parts = dev_name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                # Roles as title
                if roles:
                    lead.title = ", ".join(roles)

                # Maven Central package page
                lead.add_profile(
                    "maven_central",
                    f"https://search.maven.org/artifact/{group_id}/{artifact_id}",
                    f"{group_id}:{artifact_id}",
                )

                # Developer URL
                if dev_url:
                    if "github.com" in dev_url:
                        lead.add_profile("github", dev_url)
                        gh_match = re.search(
                            r"github\.com/([a-zA-Z0-9_-]+)", dev_url
                        )
                        if gh_match:
                            lead.add_profile(
                                "github",
                                f"https://github.com/{gh_match.group(1)}",
                                gh_match.group(1),
                            )
                    elif "twitter.com" in dev_url or "x.com" in dev_url:
                        lead.add_profile("twitter", dev_url)
                    elif "linkedin.com" in dev_url:
                        lead.add_profile("linkedin", dev_url)
                    else:
                        lead.company_domain = dev_url

                # GitHub from developer ID (common convention)
                if dev_id and not lead.get_profile("github"):
                    lead.add_profile(
                        "github",
                        f"https://github.com/{dev_id}",
                        dev_id,
                    )

                # SCM URL
                if scm_url and "github.com" in scm_url:
                    lead.add_profile("github", scm_url)

                # Organization URL
                if dev_org_url_val and not lead.company_domain:
                    lead.company_domain = dev_org_url_val

                # Signals
                lead.signals["maven_group_id"] = group_id
                lead.signals["maven_artifact_id"] = artifact_id
                lead.signals["maven_version_count"] = version_count
                lead.signals["maven_license"] = license_name

                if description:
                    lead.bio = description[:500]

                if version_count >= 50:
                    lead.tags.append("prolific-maintainer")
                elif version_count >= 10:
                    lead.tags.append("active-maintainer")

                lead.set_scraped_now()
                yield lead

        except ElementTree.ParseError as e:
            logger.debug(f"POM XML parse failed for {group_id}:{artifact_id}: {e}")
        except Exception as e:
            logger.debug(
                f"Maven Central POM fetch failed for {group_id}:{artifact_id}: {e}"
            )
