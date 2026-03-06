"""RemoteOK scraper — free JSON API for remote job listings.

Uses the RemoteOK API (remoteok.com/api) which returns JSON without
authentication. Extracts company names, job titles, and company metadata.
"""
from __future__ import annotations

import logging
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

REMOTEOK_API = "https://remoteok.com/api"


class RemoteOkScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "remoteok"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.JOB_BOARD

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # RemoteOK asks for max 1 request per second
        return (1, 1.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names or ctx.target_roles)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        # RemoteOK API returns all jobs in one call; we filter locally
        try:
            data = await fetch_json(
                REMOTEOK_API,
                headers={
                    "Accept": "application/json",
                    "User-Agent": "LeadGenEngine/1.0 (lead generation research tool)",
                },
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.warning(f"RemoteOK API fetch failed: {e}")
            return

        if not isinstance(data, list):
            logger.warning("RemoteOK: unexpected response format")
            return

        # Filter to actual job entries (skip metadata objects)
        jobs = [
            item for item in data
            if isinstance(item, dict) and item.get("id")
        ]

        # Build filter terms from context
        filter_terms: set[str] = set()
        for kw in ctx.keywords:
            filter_terms.add(kw.lower())
        for role in ctx.target_roles:
            filter_terms.add(role.lower())
        for company in ctx.company_names:
            filter_terms.add(company.lower())

        seen_companies: set[str] = set()
        yielded = 0

        for job in jobs:
            if yielded >= ctx.max_leads_per_scraper:
                break

            company_name = (job.get("company", "") or "").strip()
            position = (job.get("position", "") or "").strip()
            tags = job.get("tags", []) or []
            job_url = job.get("url", "") or ""
            date_posted = job.get("date", "") or ""
            company_logo = job.get("company_logo", "") or ""
            location = job.get("location", "") or "Remote"
            slug = job.get("slug", "") or ""
            job_id = str(job.get("id", ""))
            salary_min = job.get("salary_min", "")
            salary_max = job.get("salary_max", "")
            description = job.get("description", "") or ""
            apply_url = job.get("apply_url", "") or ""

            if not company_name:
                continue

            # Apply filters if we have them
            if filter_terms:
                searchable = (
                    f"{company_name} {position} "
                    f"{' '.join(t for t in tags if isinstance(t, str))}"
                ).lower()
                if not any(term in searchable for term in filter_terms):
                    continue

            # Yield company lead (deduped per company)
            company_key = company_name.lower()
            if company_key not in seen_companies:
                seen_companies.add(company_key)

                company_lead = Lead(
                    full_name=company_name,
                    company_name=company_name,
                    location=location,
                    lead_type=LeadType.COMPANY,
                    source_platforms=["remoteok"],
                    tags=["hiring", "remote-company"],
                )

                # Build job URL
                full_job_url = ""
                if job_url:
                    full_job_url = (
                        f"https://remoteok.com{job_url}"
                        if job_url.startswith("/")
                        else job_url
                    )
                elif slug:
                    full_job_url = f"https://remoteok.com/remote-jobs/{slug}"
                elif job_id:
                    full_job_url = f"https://remoteok.com/remote-jobs/{job_id}"

                if full_job_url:
                    company_lead.add_profile("remoteok", full_job_url)

                # Extract domain from apply URL or logo
                if apply_url:
                    company_lead.company_domain = apply_url
                    company_lead.signals["apply_url"] = apply_url
                elif company_logo:
                    domain = self._extract_domain_from_logo(company_logo)
                    if domain:
                        company_lead.company_domain = domain

                company_lead.signals["latest_position_posted"] = position
                company_lead.signals["date_posted"] = date_posted

                if isinstance(tags, list) and tags:
                    tag_strs = [t for t in tags if isinstance(t, str)]
                    if tag_strs:
                        company_lead.signals["job_tags"] = ", ".join(tag_strs[:10])

                if salary_min and salary_max:
                    company_lead.signals["salary_range"] = f"${salary_min}-${salary_max}"
                elif salary_min:
                    company_lead.signals["salary_min"] = f"${salary_min}"

                # Tag based on job characteristics
                position_lower = position.lower()
                if any(kw in position_lower for kw in [
                    "senior", "lead", "staff", "principal",
                ]):
                    company_lead.tags.append("hiring-senior")
                if any(kw in position_lower for kw in [
                    "engineer", "developer", "dev",
                ]):
                    company_lead.tags.append("hiring-engineering")
                if any(kw in position_lower for kw in [
                    "designer", "ux", "ui",
                ]):
                    company_lead.tags.append("hiring-design")
                if any(kw in position_lower for kw in [
                    "manager", "director", "vp", "head",
                ]):
                    company_lead.tags.append("hiring-leadership")
                if any(kw in position_lower for kw in [
                    "data", "ml", "machine learning", "ai",
                ]):
                    company_lead.tags.append("hiring-data-ml")

                # Add RemoteOK tags as lead tags
                if isinstance(tags, list):
                    for tag in tags[:5]:
                        if isinstance(tag, str) and tag.strip():
                            company_lead.tags.append(
                                tag.strip().lower().replace(" ", "-")
                            )

                company_lead.set_scraped_now()
                yield company_lead
                yielded += 1

            # Yield individual job posting lead
            if yielded < ctx.max_leads_per_scraper:
                job_lead = Lead(
                    full_name=f"{position} at {company_name}",
                    company_name=company_name,
                    title=position,
                    location=location,
                    lead_type=LeadType.COMPANY,
                    source_platforms=["remoteok"],
                    tags=["job-posting", "remote-job"],
                )

                if description:
                    clean_desc = re.sub(r"<[^>]+>", " ", description)
                    clean_desc = re.sub(r"\s+", " ", clean_desc).strip()
                    job_lead.bio = clean_desc[:500]

                if slug:
                    job_lead.add_profile(
                        "remoteok",
                        f"https://remoteok.com/remote-jobs/{slug}",
                    )

                job_lead.signals["position"] = position
                job_lead.signals["date_posted"] = date_posted

                if salary_min and salary_max:
                    job_lead.signals["salary_range"] = f"${salary_min}-${salary_max}"

                job_lead.set_scraped_now()
                yield job_lead
                yielded += 1

    @staticmethod
    def _extract_domain_from_logo(logo_url: str) -> str:
        """Try to extract company domain from logo URL."""
        match = re.search(r"(?:https?://)?(?:www\.)?([^/]+\.[a-z]{2,})", logo_url)
        if match:
            domain = match.group(1)
            if "remoteok" not in domain and "cdn" not in domain:
                return domain
        return ""
