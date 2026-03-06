"""Gravatar profiles scraper — finds profile data by hashing emails.

Uses the Gravatar API (gravatar.com) to look up user profiles associated
with email addresses. Gravatar profiles may contain display name, bio,
location, and linked accounts (WordPress, social profiles, etc.).

The API is free. Profiles are looked up by MD5-hashing the email address.
"""
from __future__ import annotations

import hashlib
import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

GRAVATAR_API = "https://www.gravatar.com"


class GravatarProfilesScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "gravatar_profiles"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.AGGREGATOR

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (30, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        # Supports email-based lookups or keyword searches
        # Check if any keyword looks like an email
        for kw in ctx.keywords:
            if "@" in kw:
                return True
        return bool(ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        # Extract emails from keywords
        emails: list[str] = []
        for kw in ctx.keywords:
            if "@" in kw and "." in kw:
                emails.append(kw.strip().lower())

        seen_hashes: set[str] = set()

        for email in emails[:50]:
            try:
                lead = await self._lookup_email(email, limiter, seen_hashes)
                if lead:
                    yield lead
            except Exception as e:
                logger.debug(f"Gravatar lookup failed for email: {e}")

    async def _lookup_email(
        self, email: str, limiter: RateLimiter, seen_hashes: set[str]
    ) -> Lead | None:
        """Look up a Gravatar profile by email address."""
        # Gravatar uses MD5 hash of the lowercase, trimmed email
        email_clean = email.strip().lower()
        email_hash = hashlib.md5(email_clean.encode("utf-8")).hexdigest()

        if email_hash in seen_hashes:
            return None
        seen_hashes.add(email_hash)

        # Fetch the JSON profile
        profile_url = f"{GRAVATAR_API}/{email_hash}.json"

        try:
            data = await fetch_json(profile_url, rate_limiter=limiter)
        except Exception:
            # 404 or other error means no profile found
            return None

        entries = data.get("entry", [])
        if not entries:
            return None

        entry = entries[0]
        if not isinstance(entry, dict):
            return None

        # Extract profile data
        display_name = (entry.get("displayName", "") or "").strip()
        preferred_username = (entry.get("preferredUsername", "") or "").strip()
        about_me = (entry.get("aboutMe", "") or "").strip()
        current_location = (entry.get("currentLocation", "") or "").strip()
        profile_url_str = (entry.get("profileUrl", "") or "").strip()

        # Name
        name_data = entry.get("name", {}) or {}
        given_name = ""
        family_name = ""
        formatted_name = ""
        if isinstance(name_data, dict):
            given_name = (name_data.get("givenName", "") or "").strip()
            family_name = (name_data.get("familyName", "") or "").strip()
            formatted_name = (name_data.get("formatted", "") or "").strip()

        full_name = formatted_name or display_name or preferred_username
        if not full_name:
            return None

        if not given_name and not family_name:
            parts = full_name.split(None, 1)
            given_name = parts[0] if parts else ""
            family_name = parts[1] if len(parts) > 1 else ""

        # Emails listed in profile
        profile_emails = entry.get("emails", []) or []
        primary_email = email_clean
        for pe in profile_emails:
            if isinstance(pe, dict) and pe.get("primary") == "true":
                primary_email = pe.get("value", email_clean)
                break

        # URLs / accounts
        urls = entry.get("urls", []) or []
        accounts = entry.get("accounts", []) or []

        # Photos
        photos = entry.get("photos", []) or []
        has_avatar = bool(photos)

        lead = Lead(
            full_name=full_name,
            first_name=given_name,
            last_name=family_name,
            email=primary_email,
            bio=about_me[:500] if about_me else "",
            location=current_location,
            source_platforms=["gravatar"],
            tags=["identity-verified"],
        )

        # Gravatar profile link
        if profile_url_str:
            lead.add_profile("gravatar", profile_url_str, preferred_username)
        else:
            lead.add_profile(
                "gravatar",
                f"https://gravatar.com/{email_hash}",
                email_hash,
            )

        # Process URLs
        for url_entry in urls:
            if not isinstance(url_entry, dict):
                continue
            url_value = (url_entry.get("value", "") or "").strip()
            url_title = (url_entry.get("title", "") or "").strip()

            if not url_value:
                continue

            url_lower = url_value.lower()
            if "linkedin.com" in url_lower:
                lead.add_profile("linkedin", url_value)
            elif "github.com" in url_lower:
                lead.add_profile("github", url_value)
            elif "twitter.com" in url_lower or "x.com" in url_lower:
                lead.add_profile("twitter", url_value)
            elif "wordpress.com" in url_lower or "wp.me" in url_lower:
                lead.add_profile("wordpress", url_value)
            else:
                lead.add_profile("website", url_value)
                if not lead.company_domain:
                    lead.company_domain = url_value

        # Process linked accounts
        linked_platforms: list[str] = []
        for account in accounts:
            if not isinstance(account, dict):
                continue

            shortname = (account.get("shortname", "") or "").strip()
            acct_url = (account.get("url", "") or "").strip()
            acct_username = (account.get("username", "") or "").strip()
            acct_display = (account.get("display", "") or "").strip()
            is_verified = account.get("verified") == "true"

            if shortname and acct_url:
                lead.add_profile(shortname, acct_url, acct_username or acct_display)
                linked_platforms.append(shortname)

                if is_verified:
                    profile = lead.get_profile(shortname)
                    if profile:
                        profile.verified = True

        # Signals
        lead.signals["gravatar_hash"] = email_hash
        lead.signals["has_avatar"] = has_avatar
        lead.signals["linked_account_count"] = len(accounts)
        if linked_platforms:
            lead.signals["linked_platforms"] = "; ".join(linked_platforms)

        # Tags
        if len(linked_platforms) >= 3:
            lead.tags.append("multi-platform")

        if has_avatar:
            lead.tags.append("has-avatar")

        # Tags from bio
        if about_me:
            bio_lower = about_me.lower()
            for tag_kw in [
                "developer", "engineer", "designer", "founder",
                "writer", "photographer", "consultant", "freelancer",
            ]:
                if tag_kw in bio_lower:
                    lead.tags.append(tag_kw)

        lead.set_scraped_now()
        return lead
