"""HackerNews "Who is Hiring" scraper — monthly hiring threads.

Uses the HN Algolia API (hn.algolia.com/api) to fetch the monthly
"Ask HN: Who is hiring?" threads and extract company names, roles,
contact info, and tech stacks from comments.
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

HN_ALGOLIA_API = "https://hn.algolia.com/api/v1"


class HnWhoIsHiringScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "hn_whoishiring"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.JOB_BOARD

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # HN Algolia API is generous
        return (20, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.keywords or ctx.company_names or ctx.target_roles)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        # Step 1: Find the most recent "Who is hiring?" thread IDs
        thread_ids = await self._find_hiring_threads(limiter)
        if not thread_ids:
            logger.warning("HN: no 'Who is hiring?' threads found")
            return

        # Step 2: Fetch comments from the threads and parse them
        # Build filter terms from context
        filter_terms: set[str] = set()
        for kw in ctx.keywords:
            filter_terms.add(kw.lower())
        for role in ctx.target_roles:
            filter_terms.add(role.lower())
        for company in ctx.company_names:
            filter_terms.add(company.lower())

        yielded = 0
        for thread_id in thread_ids[:3]:  # Process up to 3 recent months
            if yielded >= ctx.max_leads_per_scraper:
                break
            async for lead in self._fetch_thread_comments(
                thread_id, filter_terms, limiter
            ):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    async def _find_hiring_threads(
        self, limiter: RateLimiter
    ) -> list[str]:
        """Search HN for the most recent 'Who is hiring?' threads."""
        try:
            data = await fetch_json(
                f"{HN_ALGOLIA_API}/search",
                params={
                    "query": "Ask HN: Who is hiring?",
                    "tags": "story,ask_hn",
                    "hitsPerPage": 5,
                    "restrictSearchableAttributes": "title",
                },
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.warning(f"HN Algolia search failed: {e}")
            return []

        hits = data.get("hits", [])
        thread_ids = []
        for hit in hits:
            title = (hit.get("title", "") or "").lower()
            if "who is hiring" in title:
                object_id = hit.get("objectID", "")
                if object_id:
                    thread_ids.append(object_id)

        return thread_ids

    async def _fetch_thread_comments(
        self,
        thread_id: str,
        filter_terms: set[str],
        limiter: RateLimiter,
    ) -> AsyncIterator[Lead]:
        """Fetch and parse comments from a specific 'Who is hiring' thread."""
        page = 0
        seen_companies: set[str] = set()

        while page < 5:  # Max 5 pages of comments
            try:
                data = await fetch_json(
                    f"{HN_ALGOLIA_API}/search",
                    params={
                        "tags": f"comment,story_{thread_id}",
                        "hitsPerPage": 50,
                        "page": page,
                    },
                    rate_limiter=limiter,
                    rotate_ua=False,
                )
            except Exception as e:
                logger.debug(f"HN comments fetch failed for thread {thread_id}: {e}")
                break

            hits = data.get("hits", [])
            if not hits:
                break

            for hit in hits:
                comment_text = hit.get("comment_text", "") or ""
                author = hit.get("author", "") or ""
                created_at = hit.get("created_at", "") or ""
                object_id = hit.get("objectID", "") or ""

                if not comment_text or len(comment_text) < 20:
                    continue

                # Clean HTML from comment
                clean_text = re.sub(r"<[^>]+>", "\n", comment_text)
                clean_text = re.sub(r"&[a-z]+;", " ", clean_text)
                clean_text = re.sub(r"\s+", " ", clean_text).strip()

                # Apply filters if specified
                if filter_terms:
                    text_lower = clean_text.lower()
                    if not any(term in text_lower for term in filter_terms):
                        continue

                # Parse the hiring post
                parsed = self._parse_hiring_comment(clean_text)
                if not parsed:
                    continue

                company_name = parsed.get("company", "")
                if not company_name:
                    continue

                # Dedup by company
                company_key = company_name.lower()
                if company_key in seen_companies:
                    continue
                seen_companies.add(company_key)

                lead = Lead(
                    full_name=company_name,
                    company_name=company_name,
                    location=parsed.get("location", ""),
                    lead_type=LeadType.COMPANY,
                    source_platforms=["hn_whoishiring"],
                    tags=["hiring", "hn-whoishiring"],
                )

                # Add profile link to the HN comment
                if object_id:
                    lead.add_profile(
                        "hackernews",
                        f"https://news.ycombinator.com/item?id={object_id}",
                        author,
                    )

                # Company website
                website = parsed.get("website", "")
                if website:
                    lead.company_domain = website
                    lead.add_profile("website", website)

                # Job roles
                roles = parsed.get("roles", [])
                if roles:
                    lead.signals["open_roles"] = ", ".join(roles[:5])
                    for role in roles:
                        role_lower = role.lower()
                        if any(kw in role_lower for kw in [
                            "engineer", "developer",
                        ]):
                            lead.tags.append("hiring-engineering")
                        elif "designer" in role_lower:
                            lead.tags.append("hiring-design")
                        elif any(kw in role_lower for kw in [
                            "manager", "director",
                        ]):
                            lead.tags.append("hiring-leadership")

                # Tech stack
                tech_stack = parsed.get("tech_stack", [])
                if tech_stack:
                    lead.signals["tech_stack"] = ", ".join(tech_stack[:10])

                # Work arrangement
                arrangement = parsed.get("arrangement", "")
                if arrangement:
                    lead.signals["work_arrangement"] = arrangement
                    if "remote" in arrangement.lower():
                        lead.tags.append("remote-company")
                    elif "onsite" in arrangement.lower():
                        lead.tags.append("onsite")
                    elif "hybrid" in arrangement.lower():
                        lead.tags.append("hybrid")

                # Contact email
                email = parsed.get("email", "")
                if email:
                    lead.email = email

                # HN poster
                if author:
                    lead.signals["hn_poster"] = author

                lead.signals["date_posted"] = created_at
                lead.bio = clean_text[:500]

                lead.set_scraped_now()
                yield lead

            page += 1

    @staticmethod
    def _parse_hiring_comment(text: str) -> dict | None:
        """Parse a 'Who is hiring' comment to extract structured data.

        Typical format:
        Company Name | Location | Remote/Onsite | Tech Stack
        Description of roles...
        Apply: URL or email
        """
        if not text or len(text) < 20:
            return None

        result: dict = {}
        lines = text.split("\n")
        first_line = lines[0].strip() if lines else ""

        # Try pipe-separated header: "Company | Location | Remote | ..."
        if "|" in first_line:
            parts = [p.strip() for p in first_line.split("|")]
            if parts:
                result["company"] = parts[0]
                for part in parts[1:]:
                    part_lower = part.lower()
                    if any(kw in part_lower for kw in [
                        "remote", "onsite", "hybrid", "on-site",
                    ]):
                        result["arrangement"] = part
                    elif any(kw in part_lower for kw in [
                        "http", "www.", ".com", ".io", ".co",
                    ]):
                        result["website"] = part
                    else:
                        # Likely location
                        if not result.get("location"):
                            result["location"] = part
        else:
            # Try to extract company name from the start
            # Often bold or ALL CAPS at the beginning
            company_match = re.match(
                r"^([A-Z][A-Za-z0-9\s&\.-]{2,40}?)(?:\s*[-\|:]|\s+is\s+hiring)",
                first_line,
            )
            if company_match:
                result["company"] = company_match.group(1).strip()

        # Extract URL from text
        url_match = re.search(r"(https?://[^\s<>\"']+)", text)
        if url_match and not result.get("website"):
            result["website"] = url_match.group(1)

        # Extract email
        email_match = re.search(
            r"([a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,})",
            text,
        )
        if email_match:
            result["email"] = email_match.group(1)

        # Extract roles
        role_keywords = [
            "software engineer", "backend engineer", "frontend engineer",
            "full-stack engineer", "fullstack engineer", "devops engineer",
            "site reliability engineer", "sre", "data engineer",
            "data scientist", "machine learning engineer", "ml engineer",
            "product manager", "designer", "ux designer", "ui designer",
            "engineering manager", "tech lead", "cto", "vp engineering",
        ]
        roles = []
        text_lower = text.lower()
        for role in role_keywords:
            if role in text_lower:
                roles.append(role.title())
        result["roles"] = roles

        # Extract tech stack
        tech_keywords = [
            "python", "javascript", "typescript", "react", "vue", "angular",
            "node.js", "nodejs", "go", "golang", "rust", "java", "kotlin",
            "swift", "ruby", "rails", "django", "flask", "fastapi",
            "postgresql", "postgres", "mysql", "mongodb", "redis",
            "aws", "gcp", "azure", "kubernetes", "docker", "terraform",
            "graphql", "rest api", "microservices", "kafka",
            "elasticsearch", "pytorch", "tensorflow",
        ]
        tech_stack = []
        for tech in tech_keywords:
            if tech in text_lower:
                tech_stack.append(tech)
        result["tech_stack"] = tech_stack

        # Extract location from text if not found in header
        if not result.get("location"):
            location_match = re.search(
                r"(?:location|based in|office in|hq in)[:\s]+([A-Z][A-Za-z\s,]+?)(?:\.|;|\n|$)",
                text,
                re.IGNORECASE,
            )
            if location_match:
                result["location"] = location_match.group(1).strip()

        # Extract arrangement from text if not found in header
        if not result.get("arrangement"):
            for arrangement in ["remote", "onsite", "on-site", "hybrid"]:
                if arrangement in text_lower:
                    result["arrangement"] = arrangement.capitalize()
                    break

        return result if result.get("company") else None
