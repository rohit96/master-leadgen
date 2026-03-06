"""ORCID scraper — finds researchers via the ORCID public API.

ORCID (Open Researcher and Contributor ID) provides a free public API
for searching researcher profiles. No API key required for the public API.
"""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

ORCID_API = "https://pub.orcid.org/v3.0"


class OrcidScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "orcid"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.ACADEMIC

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (24, 60.0)  # Public API allows ~24 req/s but we pace conservatively

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        headers = {"Accept": "application/json"}

        queries = list(ctx.keywords)
        for company in ctx.company_names:
            if company not in queries:
                queries.append(company)

        for query in queries[:15]:
            try:
                async for lead in self._search_researchers(query, headers, limiter):
                    yield lead
            except Exception as e:
                logger.warning(f"ORCID search failed for '{query}': {e}")

    async def _search_researchers(
        self, query: str, headers: dict, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search ORCID for researchers matching the query."""
        # ORCID search supports Solr-style queries
        search_url = f"{ORCID_API}/search/"
        params = {
            "q": query,
            "rows": 50,
            "start": 0,
        }

        try:
            data = await fetch_json(
                search_url,
                headers=headers,
                params=params,
                rate_limiter=limiter,
            )
        except Exception as e:
            logger.debug(f"ORCID search request failed: {e}")
            return

        results = data.get("result", [])
        if not results:
            return

        for result in results:
            orcid_id = result.get("orcid-identifier", {}).get("path", "")
            if not orcid_id:
                continue

            try:
                lead = await self._fetch_profile(orcid_id, headers, limiter)
                if lead:
                    yield lead
            except Exception as e:
                logger.debug(f"ORCID profile fetch failed for {orcid_id}: {e}")

    async def _fetch_profile(
        self, orcid_id: str, headers: dict, limiter: RateLimiter
    ) -> Lead | None:
        """Fetch a full ORCID profile by ORCID ID."""
        profile_url = f"{ORCID_API}/{orcid_id}/record"

        try:
            data = await fetch_json(
                profile_url,
                headers=headers,
                rate_limiter=limiter,
            )
        except Exception:
            return None

        # Extract person details
        person = data.get("person", {})
        if not person:
            return None

        # Name
        name_data = person.get("name", {})
        if not name_data:
            return None

        given_name = ""
        family_name = ""

        given_names_obj = name_data.get("given-names", {})
        if isinstance(given_names_obj, dict):
            given_name = given_names_obj.get("value", "")
        elif isinstance(given_names_obj, str):
            given_name = given_names_obj

        family_name_obj = name_data.get("family-name", {})
        if isinstance(family_name_obj, dict):
            family_name = family_name_obj.get("value", "")
        elif isinstance(family_name_obj, str):
            family_name = family_name_obj

        if not given_name and not family_name:
            return None

        full_name = f"{given_name} {family_name}".strip()

        # Biography
        bio = ""
        bio_obj = person.get("biography", {})
        if isinstance(bio_obj, dict):
            bio = bio_obj.get("content", "") or ""

        # Email
        email = ""
        emails_data = person.get("emails", {})
        email_list = emails_data.get("email", []) if isinstance(emails_data, dict) else []
        for email_entry in email_list:
            if isinstance(email_entry, dict):
                email = email_entry.get("email", "")
                if email:
                    break

        # URLs / websites
        urls_data = person.get("researcher-urls", {})
        url_list = urls_data.get("researcher-url", []) if isinstance(urls_data, dict) else []

        # Affiliations
        activities = data.get("activities-summary", {})
        affiliations = self._extract_affiliations(activities)
        current_affiliation = affiliations[0] if affiliations else ""

        # Works count
        works_summary = activities.get("works", {})
        works_group = works_summary.get("group", []) if isinstance(works_summary, dict) else []
        works_count = len(works_group)

        # External identifiers (links to other systems)
        external_ids = person.get("external-identifiers", {})
        ext_id_list = (
            external_ids.get("external-identifier", [])
            if isinstance(external_ids, dict)
            else []
        )

        lead = Lead(
            full_name=full_name,
            first_name=given_name,
            last_name=family_name,
            email=email,
            bio=bio[:500] if bio else "",
            company_name=current_affiliation,
            title="Researcher",
            source_platforms=["orcid"],
            tags=["academic", "researcher"],
        )

        # ORCID profile link
        lead.add_profile(
            "orcid",
            f"https://orcid.org/{orcid_id}",
            orcid_id,
        )

        # Add researcher URLs as profiles
        for url_entry in url_list:
            if not isinstance(url_entry, dict):
                continue
            url_name = url_entry.get("url-name", "") or ""
            url_value = url_entry.get("url", {})
            if isinstance(url_value, dict):
                url_str = url_value.get("value", "")
            else:
                url_str = str(url_value) if url_value else ""

            if not url_str:
                continue

            url_lower = url_str.lower()
            if "linkedin.com" in url_lower:
                lead.add_profile("linkedin", url_str)
            elif "github.com" in url_lower:
                lead.add_profile("github", url_str)
            elif "twitter.com" in url_lower or "x.com" in url_lower:
                lead.add_profile("twitter", url_str)
            elif "researchgate.net" in url_lower:
                lead.add_profile("researchgate", url_str)
            else:
                lead.add_profile("website", url_str)
                if not lead.company_domain:
                    lead.company_domain = url_str

        # External identifiers (e.g. Scopus, ResearcherID)
        for ext_id in ext_id_list:
            if not isinstance(ext_id, dict):
                continue
            id_type = ext_id.get("external-id-type", "")
            id_value = ext_id.get("external-id-value", "")
            id_url_obj = ext_id.get("external-id-url", {})
            id_url = ""
            if isinstance(id_url_obj, dict):
                id_url = id_url_obj.get("value", "")

            if id_type and id_value:
                lead.signals[f"ext_id_{id_type}"] = id_value
                if id_url:
                    lead.add_profile(id_type.lower().replace(" ", "_"), id_url)

        # Signals
        lead.signals["orcid_id"] = orcid_id
        lead.signals["works_count"] = works_count
        if affiliations:
            lead.signals["affiliations"] = "; ".join(affiliations[:5])

        # Tags from affiliation keywords
        for aff in affiliations:
            aff_lower = aff.lower()
            if any(kw in aff_lower for kw in ["university", "college", "institute"]):
                if "university" not in lead.tags:
                    lead.tags.append("university")
            if any(kw in aff_lower for kw in ["hospital", "medical", "clinic"]):
                if "medical" not in lead.tags:
                    lead.tags.append("medical")

        lead.set_scraped_now()
        return lead

    def _extract_affiliations(self, activities: dict) -> list[str]:
        """Extract affiliation names from activities summary."""
        affiliations: list[str] = []

        for section_key in ["employments", "educations"]:
            section = activities.get(section_key, {})
            if not isinstance(section, dict):
                continue

            # Handle both "affiliation-group" and "employment-summary" structures
            groups = section.get("affiliation-group", [])
            if not isinstance(groups, list):
                continue

            for group in groups:
                if not isinstance(group, dict):
                    continue
                summaries = group.get("summaries", [])
                if not isinstance(summaries, list):
                    continue
                for summary_wrapper in summaries:
                    if not isinstance(summary_wrapper, dict):
                        continue
                    # The key varies: "employment-summary", "education-summary", etc.
                    for key, summary in summary_wrapper.items():
                        if not isinstance(summary, dict):
                            continue
                        org = summary.get("organization", {})
                        if isinstance(org, dict):
                            org_name = org.get("name", "")
                            if org_name and org_name not in affiliations:
                                affiliations.append(org_name)

        return affiliations
