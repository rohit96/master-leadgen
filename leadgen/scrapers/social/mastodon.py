"""Mastodon scraper — discovers leads across federated Mastodon instances.

Uses two strategies:
1. instances.social API to discover active instances.
2. mastodon.social public API (``/api/v2/search``) to search for users
   by keyword and company name across the fediverse.

The Mastodon API is public and does not require authentication for
basic account search.
"""
from __future__ import annotations

import logging
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

# Public Mastodon instances to search against
MASTODON_INSTANCES = [
    "https://mastodon.social",
    "https://mastodon.online",
    "https://fosstodon.org",
    "https://hachyderm.io",
    "https://infosec.exchange",
    "https://techhub.social",
]

# Role keywords for bio tagging
ROLE_KEYWORDS = [
    "founder", "co-founder", "cofounder", "ceo", "cto", "coo",
    "vp", "director", "head of", "chief", "president",
    "entrepreneur", "investor", "advisor",
]

# Person-name pattern
NAME_RE = re.compile(r"^[A-Z][a-z]+(?:\s+[A-Z][a-z]+){1,3}$")


class MastodonScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "mastodon"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.SOCIAL

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (20, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        queries = self._build_queries(ctx)
        seen_accts: set[str] = set()

        for instance_url in MASTODON_INSTANCES:
            for query in queries:
                async for lead in self._search_accounts(
                    instance_url, query, ctx, limiter, seen_accts
                ):
                    yield lead

    # ------------------------------------------------------------------
    # Account search via Mastodon API v2
    # ------------------------------------------------------------------

    async def _search_accounts(
        self,
        instance_url: str,
        query: str,
        ctx: SearchContext,
        limiter: RateLimiter,
        seen_accts: set[str],
    ) -> AsyncIterator[Lead]:
        """Search a Mastodon instance for accounts matching the query."""
        search_url = f"{instance_url}/api/v2/search"
        params = {
            "q": query,
            "type": "accounts",
            "limit": 40,
            "resolve": "false",
        }

        try:
            data = await fetch_json(
                search_url,
                params=params,
                rate_limiter=limiter,
            )
        except Exception as e:
            logger.debug(f"Mastodon search failed on {instance_url} for '{query}': {e}")
            return

        if not isinstance(data, dict):
            return

        accounts = data.get("accounts", [])
        for account in accounts:
            acct = account.get("acct", "")
            if not acct or acct in seen_accts:
                continue
            seen_accts.add(acct)

            lead = self._account_to_lead(account, instance_url, ctx)
            if lead:
                yield lead

    # ------------------------------------------------------------------
    # Data extraction
    # ------------------------------------------------------------------

    def _account_to_lead(
        self, account: dict, instance_url: str, ctx: SearchContext
    ) -> Lead | None:
        """Convert a Mastodon account object into a Lead."""
        acct = account.get("acct", "")
        username = account.get("username", "")
        display_name = account.get("display_name", "").strip()
        note = account.get("note", "")
        url = account.get("url", "")
        followers_count = account.get("followers_count", 0)
        following_count = account.get("following_count", 0)
        statuses_count = account.get("statuses_count", 0)
        bot = account.get("bot", False)

        if not username:
            return None

        # Skip bots
        if bot:
            return None

        # Strip HTML from note
        bio = self._strip_html(note)

        # Relevance check
        combined = f"{display_name} {bio}".lower()
        relevant = False

        matched_company = ""
        for company in ctx.company_names:
            if company.lower() in combined:
                relevant = True
                matched_company = company
                break

        if not relevant:
            for kw in ctx.keywords:
                if kw.lower() in combined:
                    relevant = True
                    break

        if not relevant and (ctx.company_names or ctx.keywords):
            return None

        lead = Lead(source_platforms=["mastodon"])

        # Profile URL
        profile_url = url or f"{instance_url}/@{username}"
        full_acct = acct if "@" in acct else f"{username}@{instance_url.replace('https://', '')}"
        lead.add_profile("mastodon", profile_url, full_acct)

        # Name
        if display_name:
            lead.full_name = display_name
        else:
            lead.full_name = username

        # Parse first/last name
        if lead.full_name and NAME_RE.match(lead.full_name):
            parts = lead.full_name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""
        elif lead.full_name:
            parts = lead.full_name.split(None, 1)
            lead.first_name = parts[0] if parts else ""
            lead.last_name = parts[1] if len(parts) > 1 else ""

        # Bio
        lead.bio = bio[:500] if bio else ""

        # Company
        if matched_company:
            lead.company_name = matched_company

        # Signals
        lead.signals["mastodon_followers"] = followers_count
        lead.signals["mastodon_following"] = following_count
        lead.signals["mastodon_statuses"] = statuses_count
        lead.signals["mastodon_instance"] = instance_url

        # Tags from bio
        bio_lower = bio.lower()
        for role in ROLE_KEYWORDS:
            if role in bio_lower:
                tag = role.replace(" ", "-")
                if tag not in lead.tags:
                    lead.tags.append(tag)
                if not lead.title:
                    lead.title = role.replace("-", " ").title()

        # AI/ML tag
        if any(kw in bio_lower for kw in [
            "ai", "machine learning", "ml", "llm", "deep learning",
            "artificial intelligence",
        ]):
            lead.tags.append("ai-ml")

        # Extract linked external profiles from bio
        self._extract_links_from_bio(bio, lead)

        # Also check Mastodon profile fields for links
        fields = account.get("fields", [])
        for f in fields:
            value = self._strip_html(f.get("value", ""))
            self._extract_links_from_bio(value, lead)

        lead.set_scraped_now()
        return lead

    @staticmethod
    def _strip_html(html: str) -> str:
        """Remove HTML tags from Mastodon note content."""
        if not html:
            return ""
        text = re.sub(r"<br\s*/?>", "\n", html)
        text = re.sub(r"<[^>]+>", "", text)
        text = re.sub(r"&amp;", "&", text)
        text = re.sub(r"&lt;", "<", text)
        text = re.sub(r"&gt;", ">", text)
        text = re.sub(r"&#39;", "'", text)
        text = re.sub(r"&quot;", '"', text)
        return text.strip()

    @staticmethod
    def _extract_links_from_bio(text: str, lead: Lead) -> None:
        """Extract social/professional profile URLs from bio text."""
        if not text:
            return

        # LinkedIn
        li_match = re.search(
            r"(?:https?://)?(?:www\.)?linkedin\.com/in/([a-zA-Z0-9_-]+)", text
        )
        if li_match:
            li_url = f"https://linkedin.com/in/{li_match.group(1)}"
            lead.add_profile("linkedin", li_url, li_match.group(1))

        # GitHub
        gh_match = re.search(
            r"(?:https?://)?(?:www\.)?github\.com/([a-zA-Z0-9_-]+)", text
        )
        if gh_match:
            gh_url = f"https://github.com/{gh_match.group(1)}"
            lead.add_profile("github", gh_url, gh_match.group(1))

        # Twitter/X
        tw_match = re.search(
            r"(?:https?://)?(?:www\.)?(?:twitter\.com|x\.com)/([a-zA-Z0-9_]+)", text
        )
        if tw_match:
            tw_url = f"https://x.com/{tw_match.group(1)}"
            lead.add_profile("twitter", tw_url, tw_match.group(1))

        # Generic website
        url_match = re.search(
            r"https?://(?!(?:mastodon|twitter|x|linkedin|github)\.)[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}",
            text,
        )
        if url_match and not lead.company_domain:
            lead.company_domain = url_match.group(0)

    # ------------------------------------------------------------------
    # Query construction
    # ------------------------------------------------------------------

    def _build_queries(self, ctx: SearchContext) -> list[str]:
        """Build search queries for Mastodon account search."""
        queries: list[str] = []

        for company in ctx.company_names[:10]:
            queries.append(company)

        roles = ctx.target_roles or ["founder", "ceo", "cto"]
        for company in ctx.company_names[:5]:
            for role in roles[:2]:
                queries.append(f"{company} {role}")

        for kw in ctx.keywords[:5]:
            queries.append(kw)

        # Deduplicate while preserving order
        seen: set[str] = set()
        unique: list[str] = []
        for q in queries:
            q_lower = q.lower()
            if q_lower not in seen:
                seen.add(q_lower)
                unique.append(q)

        return unique
