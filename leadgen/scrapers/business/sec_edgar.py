"""SEC EDGAR scraper — finds company officers from SEC filings.

Uses the SEC EDGAR full-text search system (EFTS) and company filings API.
A custom User-Agent header is required per SEC fair-access policy.
Docs: https://www.sec.gov/search#/q=&dateRange=custom
EFTS: https://efts.sec.gov/LATEST/search-index
"""
from __future__ import annotations

import logging
import os
import re
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.http_client import fetch, fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

EFTS_BASE = "https://efts.sec.gov/LATEST"
EDGAR_BASE = "https://www.sec.gov/cgi-bin/browse-edgar"
EDGAR_DATA = "https://data.sec.gov"


class SECEdgarScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "sec_edgar"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.BUSINESS

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # SEC fair-access: max 10 requests per second
        return (10, 1.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    def _sec_headers(self) -> dict[str, str]:
        """Build headers with required User-Agent for SEC EDGAR access.

        SEC requires: 'CompanyName AdminEmail' format.
        Falls back to a sensible default if env vars are not set.
        """
        company = os.getenv("SEC_COMPANY_NAME", "LeadGenEngine")
        email = os.getenv("SEC_ADMIN_EMAIL", "admin@leadgenengine.com")
        return {
            "User-Agent": f"{company} {email}",
            "Accept": "application/json",
        }

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        headers = self._sec_headers()

        queries = list(ctx.company_names)
        for kw in ctx.keywords:
            if kw not in queries:
                queries.append(kw)

        yielded = 0
        for query in queries:
            if yielded >= ctx.max_leads_per_scraper:
                break

            # First try the EFTS full-text search
            async for lead in self._search_efts(query, headers, limiter, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

            if yielded >= ctx.max_leads_per_scraper:
                break

            # Also try the company search for CIK-based lookups
            async for lead in self._search_company(query, headers, limiter, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    async def _search_efts(
        self, query: str, headers: dict, limiter: RateLimiter, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search SEC EDGAR full-text search system for filings mentioning the query."""
        params: dict = {
            "q": f'"{query}"',
            "dateRange": "custom",
            "startdt": "2015-01-01",
            "forms": "10-K,10-Q,8-K,DEF 14A,S-1",
        }

        # Apply date range from context if provided
        if ctx.date_range:
            params["startdt"] = ctx.date_range[0]
            params["enddt"] = ctx.date_range[1]

        try:
            data = await fetch_json(
                f"{EFTS_BASE}/search-index",
                params=params,
                headers=headers,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.warning(f"SEC EFTS search failed for '{query}': {e}")
            return

        hits = data.get("hits", {})
        filings = hits.get("hits", [])

        if not filings:
            logger.debug(f"SEC EFTS: no results for '{query}'")
            return

        seen_ciks: set[str] = set()

        for filing in filings[:20]:
            source = filing.get("_source", {})
            entity_name = source.get("entity_name", "")
            cik = str(source.get("entity_id", ""))
            form_type = source.get("form_type", "")
            file_date = source.get("file_date", "")
            file_num = source.get("file_num", "")
            display_names = source.get("display_names", [])
            file_description = source.get("file_description", "")

            if not entity_name:
                continue

            # Yield company lead
            company_lead = Lead(
                full_name=entity_name,
                company_name=entity_name,
                country="United States",
                lead_type=LeadType.COMPANY,
                source_platforms=["sec_edgar"],
                tags=["sec-filing", "company-record"],
            )
            company_lead.signals["cik"] = cik
            company_lead.signals["form_type"] = form_type
            company_lead.signals["file_date"] = file_date
            company_lead.signals["file_number"] = file_num

            if cik:
                edgar_url = f"https://www.sec.gov/cgi-bin/browse-edgar?action=getcompany&CIK={cik}"
                company_lead.add_profile("sec_edgar", edgar_url)

            company_lead.set_scraped_now()
            yield company_lead

            # Extract people from display names (often lists officers in headers)
            for display_name in display_names:
                if self._looks_like_person_name(display_name):
                    person_lead = Lead(
                        full_name=display_name.strip(),
                        company_name=entity_name,
                        country="United States",
                        lead_type=LeadType.PERSON,
                        source_platforms=["sec_edgar"],
                        tags=["sec-filing-mention"],
                    )
                    parts = person_lead.full_name.split(None, 1)
                    if parts:
                        person_lead.first_name = parts[0]
                        person_lead.last_name = parts[1] if len(parts) > 1 else ""
                    person_lead.signals["cik"] = cik
                    person_lead.signals["form_type"] = form_type
                    person_lead.set_scraped_now()
                    yield person_lead

            # For proxy statements (DEF 14A), try to fetch officer details
            if cik and cik not in seen_ciks and form_type in ("DEF 14A", "10-K"):
                seen_ciks.add(cik)
                async for lead in self._fetch_company_officers(
                    cik, entity_name, headers, limiter
                ):
                    yield lead

    async def _search_company(
        self, query: str, headers: dict, limiter: RateLimiter, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Search the EDGAR company submissions endpoint for CIK-based data."""
        # Use the submissions search
        search_url = f"{EDGAR_DATA}/submissions"
        try:
            # Try the company tickers JSON for quick lookup
            tickers_data = await fetch_json(
                f"{EDGAR_DATA}/company_tickers.json",
                headers=headers,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.debug(f"SEC company tickers fetch failed: {e}")
            return

        # Search through tickers for matching companies
        query_lower = query.lower()
        matched_ciks: list[tuple[str, str]] = []

        if isinstance(tickers_data, dict):
            for _key, entry in tickers_data.items():
                title = entry.get("title", "")
                cik = str(entry.get("cik_str", ""))
                if query_lower in title.lower():
                    matched_ciks.append((cik, title))
                    if len(matched_ciks) >= 5:
                        break

        for cik, company_name in matched_ciks:
            async for lead in self._fetch_company_officers(
                cik, company_name, headers, limiter
            ):
                yield lead

    async def _fetch_company_officers(
        self, cik: str, company_name: str, headers: dict, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Fetch officers from a company's SEC submissions."""
        # Pad CIK to 10 digits
        cik_padded = cik.zfill(10)

        try:
            data = await fetch_json(
                f"{EDGAR_DATA}/submissions/CIK{cik_padded}.json",
                headers=headers,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.debug(f"SEC submissions fetch failed for CIK {cik}: {e}")
            return

        # Extract company metadata
        company_name_official = data.get("name", company_name)
        sic = data.get("sic", "")
        sic_description = data.get("sicDescription", "")
        state_of_incorp = data.get("stateOfIncorporation", "")
        fiscal_year_end = data.get("fiscalYearEnd", "")
        tickers = data.get("tickers", [])
        exchanges = data.get("exchanges", [])

        # Extract officers from the 'formerNames' might hint at history,
        # but real officer data comes from filings. The submission JSON
        # sometimes includes officer data in the filing headers.
        filings = data.get("filings", {})
        recent = filings.get("recent", {})

        # Get the most recent DEF 14A or 10-K filing for officer info
        form_types = recent.get("form", [])
        accession_numbers = recent.get("accessionNumber", [])
        filing_dates = recent.get("filingDate", [])
        primary_docs = recent.get("primaryDocument", [])

        target_forms = {"DEF 14A", "10-K", "10-K/A"}
        for i, form_type in enumerate(form_types):
            if form_type in target_forms and i < len(accession_numbers):
                accession = accession_numbers[i].replace("-", "")
                doc = primary_docs[i] if i < len(primary_docs) else ""

                if doc:
                    filing_url = (
                        f"https://www.sec.gov/Archives/edgar/data/"
                        f"{cik_padded}/{accession}/{doc}"
                    )
                    async for lead in self._extract_officers_from_filing(
                        filing_url, company_name_official, cik, headers, limiter
                    ):
                        yield lead
                    break  # One filing is enough

    async def _extract_officers_from_filing(
        self,
        filing_url: str,
        company_name: str,
        cik: str,
        headers: dict,
        limiter: RateLimiter,
    ) -> AsyncIterator[Lead]:
        """Extract officer names from an SEC filing document."""
        try:
            resp = await fetch(
                filing_url,
                headers=headers,
                rate_limiter=limiter,
                rotate_ua=False,
            )
            text = resp.text[:200_000]  # Limit to first 200KB for parsing
        except Exception as e:
            logger.debug(f"SEC filing fetch failed: {e}")
            return

        # Extract officer names using common patterns in SEC filings
        officer_patterns = [
            # "Name, Title" in officer tables
            re.compile(
                r"(?:executive officer|director|officer)\b.*?"
                r"([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)\s*"
                r"(?:,|\s{2,}|\.{2,})\s*"
                r"((?:Chief |Senior |Executive |Vice )?(?:Executive|Financial|Operating|Technology|"
                r"Marketing|Revenue|Information|Strategy|Legal|Product|People|Human)"
                r" Officer|President|Director|Secretary|Treasurer|"
                r"Chairman|Founder|CEO|CFO|CTO|COO|CIO|CMO|CLO|CPO|CHRO|General Counsel)",
                re.IGNORECASE,
            ),
            # Signature blocks: "/s/ Firstname Lastname"
            re.compile(
                r"/s/\s+([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)",
            ),
            # "By: Firstname Lastname, Title"
            re.compile(
                r"By:\s*([A-Z][a-z]+ (?:[A-Z]\.? )?[A-Z][a-z]+)\s*,"
                r"\s*((?:Chief |Senior )?(?:Executive|Financial|Operating|Technology) Officer|"
                r"President|Director|Secretary|CEO|CFO|CTO|COO)",
                re.IGNORECASE,
            ),
        ]

        seen_names: set[str] = set()

        for pattern in officer_patterns:
            for match in pattern.finditer(text):
                name = match.group(1).strip()
                title = match.group(2).strip() if match.lastindex and match.lastindex >= 2 else ""

                if not name or len(name) < 3:
                    continue

                name_key = name.lower()
                if name_key in seen_names:
                    continue
                seen_names.add(name_key)

                # Filter out common false positives
                if self._is_false_positive(name):
                    continue

                lead = Lead(
                    full_name=name,
                    title=title,
                    company_name=company_name,
                    country="United States",
                    lead_type=LeadType.PERSON,
                    source_platforms=["sec_edgar"],
                    tags=["sec-officer"],
                )

                parts = name.split(None, 1)
                if parts:
                    lead.first_name = parts[0]
                    lead.last_name = parts[1] if len(parts) > 1 else ""

                lead.signals["cik"] = cik
                lead.signals["filing_url"] = filing_url

                # Infer tags from title
                title_lower = title.lower()
                for role_keyword, tag in [
                    ("chief executive", "ceo"), ("ceo", "ceo"),
                    ("chief financial", "cfo"), ("cfo", "cfo"),
                    ("chief technology", "cto"), ("cto", "cto"),
                    ("chief operating", "coo"), ("coo", "coo"),
                    ("president", "president"), ("director", "director"),
                    ("secretary", "secretary"), ("founder", "founder"),
                    ("chairman", "chairman"), ("treasurer", "treasurer"),
                    ("general counsel", "general-counsel"),
                ]:
                    if role_keyword in title_lower:
                        lead.tags.append(tag)
                        break

                lead.set_scraped_now()
                yield lead

    @staticmethod
    def _looks_like_person_name(text: str) -> bool:
        """Heuristic check if a string looks like a person's name."""
        text = text.strip()
        if not text:
            return False
        words = text.split()
        if len(words) < 2 or len(words) > 5:
            return False
        # Must start with uppercase
        if not words[0][0].isupper():
            return False
        # Should not contain corporate markers
        corporate = {"inc", "llc", "ltd", "corp", "company", "the", "and"}
        if any(w.lower() in corporate for w in words):
            return False
        # Should contain mostly alpha characters
        alpha_chars = sum(1 for c in text if c.isalpha())
        return alpha_chars / max(len(text), 1) > 0.7

    @staticmethod
    def _is_false_positive(name: str) -> bool:
        """Filter out strings that look like names but are not."""
        false_positives = {
            "united states", "new york", "fiscal year", "annual report",
            "stock exchange", "board directors", "common stock",
            "net income", "total revenue", "total assets",
            "internal control", "financial statements",
        }
        return name.lower() in false_positives
