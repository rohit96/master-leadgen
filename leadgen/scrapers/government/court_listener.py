"""CourtListener scraper — free legal opinion and party search.

Uses the CourtListener REST API (courtlistener.com) to search court opinions,
dockets, and parties. Free API with optional token for higher rate limits.
Docs: https://www.courtlistener.com/api/rest-info/
"""
from __future__ import annotations

import logging
import os
from typing import AsyncIterator

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

CL_API = "https://www.courtlistener.com/api/rest/v3"


class CourtListenerScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "court_listener"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.GOVERNMENT

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Free tier: ~5000/day. Stay conservative.
        return (15, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    def _auth_headers(self) -> dict[str, str]:
        """Build auth headers if token is available."""
        token = os.getenv("COURTLISTENER_TOKEN", "")
        if token:
            return {"Authorization": f"Token {token}"}
        return {}

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        headers = self._auth_headers()

        queries = list(ctx.company_names)
        for kw in ctx.keywords:
            if kw not in queries:
                queries.append(kw)

        yielded = 0
        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break

            # Search opinions
            async for lead in self._search_opinions(query, headers, limiter):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

            if yielded >= ctx.max_leads_per_scraper:
                break

            # Search dockets/parties
            async for lead in self._search_parties(query, headers, limiter):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    async def _search_opinions(
        self, query: str, headers: dict, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search court opinions by text query."""
        try:
            data = await fetch_json(
                f"{CL_API}/search/",
                params={
                    "q": query,
                    "type": "o",  # opinions
                    "order_by": "dateFiled desc",
                    "page_size": 20,
                },
                headers=headers,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.warning(f"CourtListener opinion search failed for '{query}': {e}")
            return

        results = data.get("results", [])
        if not results:
            logger.debug(f"CourtListener opinions: no results for '{query}'")
            return

        for result in results:
            case_name = result.get("caseName", "") or result.get("case_name", "")
            court = result.get("court", "") or result.get("court_id", "")
            date_filed = result.get("dateFiled", "") or result.get("date_filed", "")
            docket_number = result.get("docketNumber", "") or result.get("docket_number", "")
            absolute_url = result.get("absolute_url", "")
            snippet = result.get("snippet", "") or ""
            judge = result.get("judge", "") or ""

            if not case_name:
                continue

            # Parse parties from case name (e.g. "Smith v. Jones Corp.")
            parties = self._parse_case_parties(case_name)

            for party_name, party_role in parties:
                if not party_name or len(party_name) < 2:
                    continue

                is_person = self._is_person_name(party_name)

                lead = Lead(
                    full_name=party_name,
                    company_name="" if is_person else party_name,
                    lead_type=LeadType.PERSON if is_person else LeadType.COMPANY,
                    source_platforms=["court_listener"],
                    tags=["court-party", party_role],
                )

                if is_person:
                    parts = party_name.split(None, 1)
                    if parts:
                        lead.first_name = parts[0]
                        lead.last_name = parts[1] if len(parts) > 1 else ""

                lead.signals["case_name"] = case_name
                lead.signals["court"] = court
                lead.signals["date_filed"] = date_filed
                lead.signals["party_role"] = party_role

                if docket_number:
                    lead.signals["docket_number"] = docket_number
                if snippet:
                    lead.bio = snippet[:500]

                if absolute_url:
                    full_url = f"https://www.courtlistener.com{absolute_url}"
                    lead.add_profile("court_listener", full_url)

                lead.set_scraped_now()
                yield lead

            # Yield judge as a lead if available
            if judge and len(judge) > 2:
                judge_lead = Lead(
                    full_name=judge.strip(),
                    title="Judge",
                    lead_type=LeadType.PERSON,
                    source_platforms=["court_listener"],
                    tags=["judge", "court-official"],
                )

                parts = judge.strip().split(None, 1)
                if parts:
                    judge_lead.first_name = parts[0]
                    judge_lead.last_name = parts[1] if len(parts) > 1 else ""

                judge_lead.signals["case_name"] = case_name
                judge_lead.signals["court"] = court
                judge_lead.signals["date_filed"] = date_filed

                if absolute_url:
                    judge_lead.add_profile(
                        "court_listener",
                        f"https://www.courtlistener.com{absolute_url}",
                    )

                judge_lead.set_scraped_now()
                yield judge_lead

    async def _search_parties(
        self, query: str, headers: dict, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Search dockets for party information."""
        try:
            data = await fetch_json(
                f"{CL_API}/dockets/",
                params={
                    "q": query,
                    "order_by": "-date_filed",
                    "page_size": 20,
                },
                headers=headers,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.warning(f"CourtListener docket search failed for '{query}': {e}")
            return

        results = data.get("results", [])
        if not results:
            return

        seen_parties: set[str] = set()

        for docket in results:
            case_name = docket.get("case_name", "")
            court = docket.get("court", "")
            date_filed = docket.get("date_filed", "")
            docket_number = docket.get("docket_number", "")
            absolute_url = docket.get("absolute_url", "")
            source = docket.get("source", "")

            # Extract parties if available in the API response
            parties_data = docket.get("parties", [])
            if parties_data:
                for party in parties_data:
                    party_name = ""
                    party_type = ""

                    if isinstance(party, dict):
                        party_name = party.get("name", "").strip()
                        party_type = party.get("type", "").strip()
                    elif isinstance(party, str):
                        party_name = party.strip()

                    if not party_name or len(party_name) < 2:
                        continue

                    dedup_key = party_name.lower()
                    if dedup_key in seen_parties:
                        continue
                    seen_parties.add(dedup_key)

                    is_person = self._is_person_name(party_name)
                    role_tag = self._normalize_party_type(party_type) if party_type else "party"

                    lead = Lead(
                        full_name=party_name,
                        company_name="" if is_person else party_name,
                        lead_type=LeadType.PERSON if is_person else LeadType.COMPANY,
                        source_platforms=["court_listener"],
                        tags=["court-party", role_tag],
                    )

                    if is_person:
                        parts = party_name.split(None, 1)
                        if parts:
                            lead.first_name = parts[0]
                            lead.last_name = parts[1] if len(parts) > 1 else ""

                    lead.signals["case_name"] = case_name
                    lead.signals["court"] = court
                    lead.signals["date_filed"] = date_filed
                    lead.signals["docket_number"] = docket_number
                    lead.signals["party_type"] = party_type

                    if absolute_url:
                        lead.add_profile(
                            "court_listener",
                            f"https://www.courtlistener.com{absolute_url}",
                        )

                    lead.set_scraped_now()
                    yield lead
            else:
                # Fall back to parsing case name for parties
                parties = self._parse_case_parties(case_name)
                for party_name, party_role in parties:
                    if not party_name or len(party_name) < 2:
                        continue

                    dedup_key = party_name.lower()
                    if dedup_key in seen_parties:
                        continue
                    seen_parties.add(dedup_key)

                    is_person = self._is_person_name(party_name)

                    lead = Lead(
                        full_name=party_name,
                        company_name="" if is_person else party_name,
                        lead_type=LeadType.PERSON if is_person else LeadType.COMPANY,
                        source_platforms=["court_listener"],
                        tags=["court-party", party_role],
                    )

                    if is_person:
                        parts = party_name.split(None, 1)
                        if parts:
                            lead.first_name = parts[0]
                            lead.last_name = parts[1] if len(parts) > 1 else ""

                    lead.signals["case_name"] = case_name
                    lead.signals["court"] = court
                    lead.signals["date_filed"] = date_filed

                    if absolute_url:
                        lead.add_profile(
                            "court_listener",
                            f"https://www.courtlistener.com{absolute_url}",
                        )

                    lead.set_scraped_now()
                    yield lead

    @staticmethod
    def _parse_case_parties(case_name: str) -> list[tuple[str, str]]:
        """Parse case name to extract party names and roles.

        Handles patterns like:
        - "Smith v. Jones"
        - "United States v. Google LLC"
        - "In re: Bankruptcy of Acme Corp"
        """
        parties: list[tuple[str, str]] = []
        if not case_name:
            return parties

        # "In re:" cases
        in_re_match = __import__("re").match(
            r"(?:In re|In the matter of)[:\s]+(.+)",
            case_name,
            __import__("re").IGNORECASE,
        )
        if in_re_match:
            party = in_re_match.group(1).strip().rstrip(".")
            parties.append((party, "subject"))
            return parties

        # "X v. Y" pattern
        v_pattern = __import__("re").split(
            r"\s+v\.?\s+",
            case_name,
            flags=__import__("re").IGNORECASE,
        )
        if len(v_pattern) >= 2:
            plaintiff = v_pattern[0].strip().rstrip(",")
            defendant = v_pattern[1].strip().rstrip(".")

            # Handle "et al." and multiple parties
            plaintiff = __import__("re").sub(
                r"\s*,?\s*et\.?\s*al\.?", "", plaintiff
            ).strip()
            defendant = __import__("re").sub(
                r"\s*,?\s*et\.?\s*al\.?", "", defendant
            ).strip()

            if plaintiff:
                parties.append((plaintiff, "plaintiff"))
            if defendant:
                parties.append((defendant, "defendant"))
        else:
            # Single party or unknown format
            parties.append((case_name.strip(), "party"))

        return parties

    @staticmethod
    def _is_person_name(name: str) -> bool:
        """Heuristic: determine if name is a person vs. an organization."""
        corporate_markers = [
            " inc", " llc", " ltd", " corp", " co.", " company",
            " corporation", " limited", " plc", " gmbh", " lp",
            " llp", " association", " foundation", " university",
            " department", " bureau", " commission", " authority",
            "united states", "state of", "city of", "county of",
        ]
        name_lower = name.lower()
        if any(marker in name_lower for marker in corporate_markers):
            return False
        words = name.split()
        return 2 <= len(words) <= 4

    @staticmethod
    def _normalize_party_type(party_type: str) -> str:
        """Normalize party type to a consistent tag."""
        type_map = {
            "plaintiff": "plaintiff",
            "defendant": "defendant",
            "petitioner": "petitioner",
            "respondent": "respondent",
            "appellant": "appellant",
            "appellee": "appellee",
            "debtor": "debtor",
            "creditor": "creditor",
            "trustee": "trustee",
        }
        return type_map.get(party_type.lower(), "party")
