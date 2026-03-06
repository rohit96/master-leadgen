"""Hacker News scraper — finds developers from HN stories and hiring threads.

Uses two APIs:
  - HN Algolia search: https://hn.algolia.com/api/v1/
  - HN Firebase API: https://hacker-news.firebaseio.com/v0/

Searches "Who is hiring" and "Who wants to be hired" threads for
developers actively looking or companies actively posting.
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

HN_ALGOLIA = "https://hn.algolia.com/api/v1"
HN_FIREBASE = "https://hacker-news.firebaseio.com/v0"

# Pre-compiled patterns for extracting contact info from hiring posts
EMAIL_RE = re.compile(
    r"[a-zA-Z0-9_.+-]+\s*(?:@|\[at\]|<at>)\s*[a-zA-Z0-9-]+\.[a-zA-Z]{2,}"
)
URL_RE = re.compile(r"https?://[^\s<>\"']+")
LINKEDIN_RE = re.compile(
    r"https?://(?:www\.)?linkedin\.com/in/([a-zA-Z0-9_-]+)"
)
GITHUB_RE = re.compile(
    r"https?://github\.com/([a-zA-Z0-9_-]+)(?:/|$)"
)


class HackerNewsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "hackernews"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DEVELOPER

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (30, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        seen_users: set[str] = set()

        # Search "Who is hiring" threads
        async for lead in self._search_hiring_threads(
            "hiring", limiter, ctx, seen_users
        ):
            yield lead

        # Search "Who wants to be hired" threads
        async for lead in self._search_hiring_threads(
            "wants_hired", limiter, ctx, seen_users
        ):
            yield lead

        # Search stories by keyword for active community members
        for kw in ctx.keywords:
            async for lead in self._search_stories(kw, limiter, seen_users):
                yield lead

        # Search stories by company name
        for company in ctx.company_names:
            async for lead in self._search_stories(company, limiter, seen_users):
                yield lead

    async def _search_hiring_threads(
        self,
        thread_type: str,
        limiter: RateLimiter,
        ctx: SearchContext,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Find recent 'Who is hiring' or 'Who wants to be hired' threads."""
        if thread_type == "hiring":
            query = "Ask HN: Who is hiring"
        else:
            query = "Ask HN: Who wants to be hired"

        try:
            data = await fetch_json(
                f"{HN_ALGOLIA}/search",
                rate_limiter=limiter,
                params={
                    "query": query,
                    "tags": "story",
                    "numericFilters": "points>50",
                    "hitsPerPage": 3,
                },
            )

            hits = data.get("hits", []) if isinstance(data, dict) else []
            for hit in hits:
                story_id = hit.get("objectID", "")
                if not story_id:
                    continue

                # Fetch top-level comments (the actual job/candidate posts)
                async for lead in self._extract_from_thread(
                    story_id, thread_type, limiter, ctx, seen
                ):
                    yield lead

        except Exception as e:
            logger.debug(f"HN hiring thread search failed: {e}")

    async def _extract_from_thread(
        self,
        story_id: str,
        thread_type: str,
        limiter: RateLimiter,
        ctx: SearchContext,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Fetch comments from a hiring thread and extract leads."""
        try:
            # Use Algolia to fetch comments for this story
            data = await fetch_json(
                f"{HN_ALGOLIA}/search",
                rate_limiter=limiter,
                params={
                    "tags": f"comment,story_{story_id}",
                    "hitsPerPage": 50,
                },
            )

            comments = data.get("hits", []) if isinstance(data, dict) else []
            keywords_lower = [kw.lower() for kw in ctx.keywords]

            for comment in comments:
                author = comment.get("author", "")
                text = comment.get("comment_text", "") or ""

                if not author or not text or author in seen:
                    continue

                # For general scraping, process all comments
                # When keywords exist, filter for relevance
                if keywords_lower:
                    text_lower = text.lower()
                    if not any(kw in text_lower for kw in keywords_lower):
                        continue

                seen.add(author)

                lead = self._parse_hiring_comment(
                    author, text, thread_type
                )
                if lead:
                    # Enrich with HN user profile data
                    enriched = await self._fetch_hn_user(
                        author, limiter
                    )
                    if enriched:
                        lead = self._merge_user_data(lead, enriched)
                    yield lead

        except Exception as e:
            logger.debug(f"HN thread extraction failed for story {story_id}: {e}")

    def _parse_hiring_comment(
        self, author: str, text: str, thread_type: str
    ) -> Lead | None:
        """Parse a hiring thread comment into a Lead."""
        # Strip HTML tags
        clean_text = re.sub(r"<[^>]+>", " ", text)
        clean_text = re.sub(r"\s+", " ", clean_text).strip()

        if len(clean_text) < 20:
            return None

        lead = Lead(
            source_platforms=["hackernews"],
        )

        # Determine lead type based on thread
        if thread_type == "hiring":
            # "Who is hiring" — comment is from a company
            lead.lead_type = LeadType.COMPANY
            lead.tags.append("actively-hiring")

            # First line often has "Company | Role | Location | ..."
            first_line = clean_text.split("\n")[0].strip()
            pipe_parts = first_line.split("|")
            if len(pipe_parts) >= 2:
                lead.company_name = pipe_parts[0].strip()[:100]
                lead.title = pipe_parts[1].strip()[:100]
                if len(pipe_parts) >= 3:
                    lead.location = pipe_parts[2].strip()[:100]
            else:
                lead.company_name = first_line[:100]

        else:
            # "Who wants to be hired" — comment is from a candidate
            lead.lead_type = LeadType.PERSON
            lead.tags.append("seeking-opportunity")

            # Extract skills/role from first line
            first_line = clean_text.split("\n")[0].strip()
            pipe_parts = first_line.split("|")
            if len(pipe_parts) >= 2:
                lead.title = pipe_parts[0].strip()[:100]
                lead.location = pipe_parts[1].strip()[:100]
            elif first_line:
                lead.title = first_line[:100]

        # Extract email
        email_match = EMAIL_RE.search(clean_text)
        if email_match:
            raw_email = email_match.group(0)
            # Normalize [at] and <at> to @
            lead.email = (
                raw_email.replace("[at]", "@")
                .replace("<at>", "@")
                .replace(" ", "")
            )

        # Extract URLs / profiles
        for url in URL_RE.findall(clean_text):
            li_match = LINKEDIN_RE.match(url)
            if li_match:
                lead.add_profile("linkedin", url, li_match.group(1))
                continue

            gh_match = GITHUB_RE.match(url)
            if gh_match:
                lead.add_profile("github", url, gh_match.group(1))
                continue

            # Generic website
            if not lead.company_domain and "http" in url:
                lead.company_domain = url

        # HN profile
        lead.add_profile(
            "hackernews",
            f"https://news.ycombinator.com/user?id={author}",
            author,
        )

        lead.bio = clean_text[:500]
        lead.set_scraped_now()
        return lead

    async def _search_stories(
        self,
        query: str,
        limiter: RateLimiter,
        seen: set[str],
    ) -> AsyncIterator[Lead]:
        """Search HN stories by keyword to find active posters."""
        try:
            data = await fetch_json(
                f"{HN_ALGOLIA}/search",
                rate_limiter=limiter,
                params={
                    "query": query,
                    "tags": "story",
                    "hitsPerPage": 20,
                },
            )

            hits = data.get("hits", []) if isinstance(data, dict) else []
            for hit in hits:
                author = hit.get("author", "")
                if not author or author in seen:
                    continue
                seen.add(author)

                points = hit.get("points", 0) or 0
                if points < 5:
                    continue

                # Fetch user profile
                user_data = await self._fetch_hn_user(author, limiter)
                if not user_data:
                    continue

                lead = Lead(
                    full_name=author,
                    bio=user_data.get("about", "") or "",
                    source_platforms=["hackernews"],
                )

                lead.add_profile(
                    "hackernews",
                    f"https://news.ycombinator.com/user?id={author}",
                    author,
                )

                lead.signals["hn_karma"] = user_data.get("karma", 0)
                lead.signals["hn_story_points"] = points
                lead.signals["hn_story_title"] = hit.get("title", "")

                # Parse about for profile links
                about = user_data.get("about", "") or ""
                about_clean = re.sub(r"<[^>]+>", " ", about).strip()

                for url in URL_RE.findall(about):
                    li_match = LINKEDIN_RE.match(url)
                    if li_match:
                        lead.add_profile("linkedin", url, li_match.group(1))
                    gh_match = GITHUB_RE.match(url)
                    if gh_match:
                        lead.add_profile("github", url, gh_match.group(1))
                    if "twitter.com/" in url or "x.com/" in url:
                        lead.add_profile("twitter", url)

                email_match = EMAIL_RE.search(about_clean)
                if email_match:
                    raw = email_match.group(0)
                    lead.email = (
                        raw.replace("[at]", "@")
                        .replace("<at>", "@")
                        .replace(" ", "")
                    )

                # Tags from about
                about_lower = about_clean.lower()
                for tag in [
                    "founder",
                    "co-founder",
                    "ceo",
                    "cto",
                    "freelancer",
                    "consultant",
                ]:
                    if tag in about_lower:
                        lead.tags.append(tag)
                        if not lead.title:
                            lead.title = tag.title()

                lead.bio = about_clean[:500]
                lead.set_scraped_now()
                yield lead

        except Exception as e:
            logger.debug(f"HN story search failed for '{query}': {e}")

    async def _fetch_hn_user(
        self, username: str, limiter: RateLimiter
    ) -> dict | None:
        """Fetch HN user profile from the Firebase API."""
        try:
            data = await fetch_json(
                f"{HN_FIREBASE}/user/{username}.json",
                rate_limiter=limiter,
            )
            return data if isinstance(data, dict) else None
        except Exception:
            return None

    def _merge_user_data(self, lead: Lead, user_data: dict) -> Lead:
        """Merge HN user profile data into an existing lead."""
        karma = user_data.get("karma", 0)
        lead.signals["hn_karma"] = karma

        about = user_data.get("about", "") or ""
        about_clean = re.sub(r"<[^>]+>", " ", about).strip()

        if about_clean and not lead.bio:
            lead.bio = about_clean[:500]

        # Extract links from about
        for url in URL_RE.findall(about):
            li_match = LINKEDIN_RE.match(url)
            if li_match:
                lead.add_profile("linkedin", url, li_match.group(1))
            gh_match = GITHUB_RE.match(url)
            if gh_match:
                lead.add_profile("github", url, gh_match.group(1))
            if "twitter.com/" in url or "x.com/" in url:
                lead.add_profile("twitter", url)

        # Extract email from about
        if not lead.email:
            email_match = EMAIL_RE.search(about_clean)
            if email_match:
                raw = email_match.group(0)
                lead.email = (
                    raw.replace("[at]", "@")
                    .replace("<at>", "@")
                    .replace(" ", "")
                )

        return lead
