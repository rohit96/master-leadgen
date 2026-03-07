"""Reddit scraper — discovers leads from Reddit posts, comments, and AMAs.

Uses Reddit's public JSON API (append ``.json`` to any Reddit URL) which
requires no authentication.  Searches the global search endpoint and
targeted subreddits (r/startups, r/entrepreneur, r/smallbusiness,
r/technology) for mentions of target companies and people.
"""
from __future__ import annotations

import logging
import re
from datetime import datetime, timezone
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

REDDIT_BASE = "https://www.reddit.com"
REDDIT_SEARCH = f"{REDDIT_BASE}/search.json"

# Subreddits most likely to surface startup founder/executive leads
TARGET_SUBREDDITS = [
    "startups",
    "entrepreneur",
    "smallbusiness",
    "technology",
]

# Pattern for plausible person names (2-4 capitalised words)
NAME_RE = re.compile(r"\b([A-Z][a-z]{1,20}(?:\s+[A-Z][a-z]{1,20}){1,3})\b")

# Roles to tag
ROLE_KEYWORDS = [
    "founder", "co-founder", "cofounder", "ceo", "cto", "coo",
    "vp", "director", "head of", "chief", "president",
]


class RedditScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "reddit"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.SOCIAL

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Reddit rate-limits unauthenticated JSON to ~10 req/min
        return (10, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        headers = {
            "Accept": "application/json",
        }
        seen_authors: set[str] = set()

        # --- 1. Global Reddit search ---
        queries = self._build_queries(ctx)
        for query in queries:
            async for lead in self._search_global(
                query, ctx, headers, limiter, seen_authors
            ):
                yield lead

        # --- 2. Subreddit-specific searches ---
        for subreddit in TARGET_SUBREDDITS:
            for query in queries[:5]:  # Limit per-sub queries
                async for lead in self._search_subreddit(
                    subreddit, query, ctx, headers, limiter, seen_authors
                ):
                    yield lead

    # ------------------------------------------------------------------
    # Global search
    # ------------------------------------------------------------------

    async def _search_global(
        self,
        query: str,
        ctx: SearchContext,
        headers: dict[str, str],
        limiter: RateLimiter,
        seen_authors: set[str],
    ) -> AsyncIterator[Lead]:
        """Search Reddit globally for posts matching the query."""
        params = {
            "q": query,
            "type": "link",
            "sort": "relevance",
            "t": "all",
            "limit": 25,
        }
        try:
            data = await fetch_json(
                REDDIT_SEARCH,
                headers=headers,
                params=params,
                rate_limiter=limiter,
            )
            async for lead in self._process_listing(data, ctx, headers, limiter, seen_authors):
                yield lead

        except Exception as e:
            logger.warning(f"Reddit global search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Subreddit search
    # ------------------------------------------------------------------

    async def _search_subreddit(
        self,
        subreddit: str,
        query: str,
        ctx: SearchContext,
        headers: dict[str, str],
        limiter: RateLimiter,
        seen_authors: set[str],
    ) -> AsyncIterator[Lead]:
        """Search within a specific subreddit."""
        url = f"{REDDIT_BASE}/r/{subreddit}/search.json"
        params = {
            "q": query,
            "restrict_sr": "on",
            "sort": "relevance",
            "t": "all",
            "limit": 15,
        }
        try:
            data = await fetch_json(
                url,
                headers=headers,
                params=params,
                rate_limiter=limiter,
            )
            async for lead in self._process_listing(data, ctx, headers, limiter, seen_authors):
                yield lead

        except Exception as e:
            logger.debug(f"Reddit r/{subreddit} search failed for '{query}': {e}")

    # ------------------------------------------------------------------
    # Listing / post processing
    # ------------------------------------------------------------------

    async def _process_listing(
        self,
        data: dict | list,
        ctx: SearchContext,
        headers: dict[str, str],
        limiter: RateLimiter,
        seen_authors: set[str],
    ) -> AsyncIterator[Lead]:
        """Process a Reddit listing response (search results)."""
        if not isinstance(data, dict):
            return

        children = data.get("data", {}).get("children", [])
        for child in children:
            post_data = child.get("data", {})
            if not post_data:
                continue

            # --- Yield lead from the post author ---
            lead = self._lead_from_post(post_data, ctx, seen_authors)
            if lead:
                yield lead

            # --- Also scan top comments for mentions ---
            permalink = post_data.get("permalink", "")
            if permalink:
                async for comment_lead in self._scan_comments(
                    permalink, ctx, headers, limiter, seen_authors
                ):
                    yield comment_lead

    def _lead_from_post(
        self,
        post: dict,
        ctx: SearchContext,
        seen_authors: set[str],
    ) -> Lead | None:
        """Create a Lead from a Reddit post's metadata and content."""
        author = post.get("author", "")
        if not author or author in ("[deleted]", "[removed]", "AutoModerator"):
            return None

        author_lower = author.lower()
        if author_lower in seen_authors:
            return None
        seen_authors.add(author_lower)

        title = post.get("title", "")
        selftext = post.get("selftext", "")[:2000]
        subreddit = post.get("subreddit", "")
        permalink = post.get("permalink", "")
        created_utc = post.get("created_utc", 0)
        score = post.get("score", 0)
        num_comments = post.get("num_comments", 0)

        combined_text = f"{title} {selftext}"
        combined_lower = combined_text.lower()

        # Check relevance — must mention a target company or keyword
        # Require word-boundary match for short company names to avoid false positives
        relevant_company = ""
        for company in ctx.company_names:
            co_lower = company.lower()
            # For short names (<=8 chars), require word boundary match
            # to avoid common-word false positives (e.g. "Bolt" matching unrelated posts)
            if len(co_lower) <= 8:
                if re.search(r'\b' + re.escape(co_lower) + r'\b', combined_lower):
                    # Extra check: must also mention a role/startup/company context
                    context_words = [
                        "startup", "founded", "founder", "ceo", "cto", "coo",
                        "company", "shutdown", "closed", "raised", "funding",
                        "pivot", "acquisition", "layoff", "wind down",
                    ]
                    if any(cw in combined_lower for cw in context_words):
                        relevant_company = company
                        break
            else:
                if co_lower in combined_lower:
                    relevant_company = company
                    break

        keyword_matched = False
        if not relevant_company:
            for kw in ctx.keywords:
                if kw.lower() in combined_lower:
                    keyword_matched = True
                    break

        if not relevant_company and not keyword_matched:
            return None

        # Must have self-identification OR an AMA — skip random mentions
        self_id = self._detect_self_identification(combined_text, ctx)
        is_ama = "ama" in combined_lower or "ask me anything" in combined_lower
        has_role_claim = any(
            f"i'm {r}" in combined_lower or f"i am {r}" in combined_lower or f"i'm the {r}" in combined_lower
            for r in ROLE_KEYWORDS
        )

        if not self_id and not is_ama and not has_role_claim:
            return None

        lead = Lead(source_platforms=["reddit"])

        # Reddit username as profile
        profile_url = f"https://www.reddit.com/user/{author}"
        lead.add_profile("reddit", profile_url, author)

        # Use the Reddit username as a placeholder name (real name unknown)
        lead.full_name = author

        if relevant_company:
            lead.company_name = relevant_company

        # Bio = post title + truncated selftext
        bio_parts = [title]
        if selftext:
            bio_parts.append(selftext[:300])
        lead.bio = " | ".join(bio_parts)[:500]

        # Detect self-identification patterns: "I'm the founder of X"
        self_id = self._detect_self_identification(combined_text, ctx)
        if self_id:
            if self_id.get("name"):
                lead.full_name = self_id["name"]
            if self_id.get("role"):
                lead.title = self_id["role"]
                lead.tags.append(self_id["role"].lower().replace(" ", "-"))
            if self_id.get("company"):
                lead.company_name = self_id["company"]

        # Extract any person names mentioned in the post
        for name_match in NAME_RE.finditer(combined_text):
            candidate = name_match.group(1)
            # Skip common false positives
            if candidate.lower() in (
                "the company", "the founder", "for example",
                "last year", "this week", "thank you",
            ):
                continue

        # Tags from content
        for role in ROLE_KEYWORDS:
            if role in combined_lower:
                tag = role.replace(" ", "-")
                if tag not in lead.tags:
                    lead.tags.append(tag)
                if not lead.title:
                    lead.title = role.title()

        # Detect AMA (high-value self-identified posts)
        if "ama" in combined_lower or "ask me anything" in combined_lower:
            lead.tags.append("ama")

        # Signals
        lead.signals["reddit_post_score"] = score
        lead.signals["reddit_num_comments"] = num_comments
        lead.signals["reddit_subreddit"] = subreddit

        if created_utc:
            try:
                lead.signals["reddit_post_date"] = datetime.fromtimestamp(
                    created_utc, tz=timezone.utc
                ).strftime("%Y-%m-%d")
            except (OSError, ValueError):
                pass

        # Parse name parts
        if lead.full_name:
            parts = lead.full_name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

        return lead

    # ------------------------------------------------------------------
    # Comment scanning
    # ------------------------------------------------------------------

    async def _scan_comments(
        self,
        permalink: str,
        ctx: SearchContext,
        headers: dict[str, str],
        limiter: RateLimiter,
        seen_authors: set[str],
    ) -> AsyncIterator[Lead]:
        """Fetch top-level comments for a post and extract leads."""
        url = f"{REDDIT_BASE}{permalink}.json"
        params = {"sort": "top", "limit": 10}

        try:
            data = await fetch_json(
                url,
                headers=headers,
                params=params,
                rate_limiter=limiter,
            )

            # Reddit returns a list of two listings: [post, comments]
            if not isinstance(data, list) or len(data) < 2:
                return

            comments_listing = data[1].get("data", {}).get("children", [])
            for child in comments_listing[:10]:
                comment = child.get("data", {})
                if not comment:
                    continue

                author = comment.get("author", "")
                body = comment.get("body", "")[:1500]
                comment_score = comment.get("score", 0)

                if not author or author in ("[deleted]", "[removed]", "AutoModerator"):
                    continue

                if author.lower() in seen_authors:
                    continue

                # Only yield if comment mentions a target company/keyword
                body_lower = body.lower()
                relevant = False
                company_match = ""
                for company in ctx.company_names:
                    if company.lower() in body_lower:
                        relevant = True
                        company_match = company
                        break

                if not relevant:
                    for kw in ctx.keywords:
                        if kw.lower() in body_lower:
                            relevant = True
                            break

                if not relevant:
                    continue

                seen_authors.add(author.lower())

                lead = Lead(
                    full_name=author,
                    bio=body[:500],
                    source_platforms=["reddit"],
                )
                lead.add_profile(
                    "reddit",
                    f"https://www.reddit.com/user/{author}",
                    author,
                )

                if company_match:
                    lead.company_name = company_match

                # Self-identification in comment
                self_id = self._detect_self_identification(body, ctx)
                if self_id:
                    if self_id.get("name"):
                        lead.full_name = self_id["name"]
                    if self_id.get("role"):
                        lead.title = self_id["role"]
                        lead.tags.append(self_id["role"].lower().replace(" ", "-"))
                    if self_id.get("company"):
                        lead.company_name = self_id["company"]

                for role in ROLE_KEYWORDS:
                    if role in body_lower and role.replace(" ", "-") not in lead.tags:
                        lead.tags.append(role.replace(" ", "-"))

                lead.signals["reddit_comment_score"] = comment_score

                # Parse name parts
                parts = lead.full_name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                yield lead

        except Exception as e:
            logger.debug(f"Reddit comment scan failed for {permalink}: {e}")

    # ------------------------------------------------------------------
    # Self-identification detection
    # ------------------------------------------------------------------

    @staticmethod
    def _detect_self_identification(text: str, ctx: SearchContext) -> dict | None:
        """Detect patterns like 'I'm the founder of Acme' or 'My name is John, CEO at Acme'.

        Returns a dict with optional keys: name, role, company.
        """
        result: dict[str, str] = {}

        # "I'm the <role> of <company>"
        pattern_1 = re.compile(
            r"I(?:'m|'m| am) (?:the |a )?"
            r"((?:co-?)?founder|ceo|cto|coo|head|director|vp)"
            r"(?: of| at| for| behind)?\s+"
            r"([A-Z][A-Za-z0-9 ]{1,40})",
            re.IGNORECASE,
        )
        m = pattern_1.search(text)
        if m:
            result["role"] = m.group(1).strip().title()
            result["company"] = m.group(2).strip()
            return result

        # "My name is <Name>, <role> at <company>"
        pattern_2 = re.compile(
            r"[Mm]y name is ([A-Z][a-z]+ [A-Z][a-z]+)"
            r"[,.]?\s*"
            r"((?:co-?)?founder|ceo|cto|coo)?"
            r"(?:\s+(?:at|of|@))?\s*"
            r"([A-Z][A-Za-z0-9 ]{1,40})?",
            re.IGNORECASE,
        )
        m = pattern_2.search(text)
        if m:
            result["name"] = m.group(1).strip()
            if m.group(2):
                result["role"] = m.group(2).strip().title()
            if m.group(3):
                result["company"] = m.group(3).strip()
            return result

        # "<Name> here, <role> at <company>"
        pattern_3 = re.compile(
            r"([A-Z][a-z]+ [A-Z][a-z]+) here[,.]?\s*"
            r"((?:co-?)?founder|ceo|cto|coo)"
            r"(?:\s+(?:at|of|@))?\s*"
            r"([A-Z][A-Za-z0-9 ]{1,40})?",
            re.IGNORECASE,
        )
        m = pattern_3.search(text)
        if m:
            result["name"] = m.group(1).strip()
            result["role"] = m.group(2).strip().title()
            if m.group(3):
                result["company"] = m.group(3).strip()
            return result

        return None

    # ------------------------------------------------------------------
    # Query construction
    # ------------------------------------------------------------------

    def _build_queries(self, ctx: SearchContext) -> list[str]:
        """Build search queries for Reddit."""
        queries: list[str] = []

        for company in ctx.company_names[:10]:
            queries.append(f'"{company}" founder')
            queries.append(f'"{company}" startup')

        for kw in ctx.keywords[:5]:
            queries.append(kw)

        return queries
