"""Universal data models for the Master Lead Gen Engine.

Works for any lead type: developer, founder, executive, investor,
designer, doctor, academic, agent, etc.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any


class LeadType(Enum):
    PERSON = "person"
    COMPANY = "company"
    UNKNOWN = "unknown"


@dataclass
class SocialProfile:
    """A single social/professional profile URL."""

    platform: str   # "linkedin", "github", "twitter", "crunchbase", etc.
    url: str        # Full URL
    username: str = ""
    verified: bool = False

    def normalized_url(self) -> str:
        url = self.url.lower().rstrip("/")
        if "?" in url:
            url = url.split("?")[0]
        url = url.replace("://www.", "://")
        return url


@dataclass
class Lead:
    """Universal lead record."""

    # Identity
    full_name: str = ""
    first_name: str = ""
    last_name: str = ""
    email: str = ""
    email_verified: bool = False
    phone: str = ""

    # Professional
    title: str = ""             # "CTO", "Founder & CEO", "Senior Engineer"
    company_name: str = ""
    company_domain: str = ""    # e.g. "cushion.ai"
    industry: str = ""          # "fintech", "healthtech", "saas"

    # Location
    location: str = ""
    city: str = ""
    state: str = ""
    country: str = ""

    # Social profiles — holds ANY platform URL
    profiles: list[SocialProfile] = field(default_factory=list)

    # Bio / description
    bio: str = ""

    # Flexible signals (key-value bag)
    # Developer:  {"github_stars": 5000, "package_count": 12}
    # Founder:    {"funding_raised_usd": 5000000, "company_status": "shut_down"}
    # Academic:   {"h_index": 15, "citation_count": 3200}
    signals: dict[str, Any] = field(default_factory=dict)

    # Flexible tags (replaces boolean flags)
    # ["founder", "cto", "dead-startup", "series-a", "fintech"]
    tags: list[str] = field(default_factory=list)

    # Scoring
    score: float = 0.0
    score_breakdown: dict[str, float] = field(default_factory=dict)

    # Metadata
    lead_type: LeadType = LeadType.PERSON
    source_platforms: list[str] = field(default_factory=list)
    scraped_at: str = ""
    last_enriched_at: str = ""
    run_id: str = ""

    # --- Profile helpers ---

    def get_profile(self, platform: str) -> SocialProfile | None:
        platform_lower = platform.lower()
        for p in self.profiles:
            if p.platform.lower() == platform_lower:
                return p
        return None

    def get_profile_url(self, platform: str) -> str:
        p = self.get_profile(platform)
        return p.url if p else ""

    def add_profile(self, platform: str, url: str, username: str = "") -> None:
        if not url:
            return
        new_norm = SocialProfile(platform, url).normalized_url()
        for existing in self.profiles:
            if existing.platform.lower() == platform.lower():
                if existing.normalized_url() == new_norm:
                    return
        self.profiles.append(
            SocialProfile(platform=platform, url=url, username=username)
        )

    # --- Dedup keys ---

    def dedup_keys(self) -> list[str]:
        """Multiple dedup keys ordered by specificity.
        Any match on any key = same lead.
        """
        keys: list[str] = []

        li = self.get_profile("linkedin")
        if li:
            keys.append(f"linkedin:{li.normalized_url()}")

        if self.email:
            keys.append(f"email:{self.email.lower().strip()}")

        gh = self.get_profile("github")
        if gh:
            keys.append(f"github:{gh.normalized_url()}")

        tw = self.get_profile("twitter")
        if tw:
            keys.append(f"twitter:{tw.normalized_url()}")

        if self.full_name and self.company_name:
            name_norm = self.full_name.lower().strip()
            co_norm = self.company_name.lower().strip()
            keys.append(f"name_co:{name_norm}|{co_norm}")

        if self.full_name and self.location and not (self.full_name and self.company_name):
            name_norm = self.full_name.lower().strip()
            loc_norm = self.location.lower().strip()
            keys.append(f"name_loc:{name_norm}|{loc_norm}")

        return keys

    # --- Export ---

    def to_flat_dict(self) -> dict[str, str]:
        """Serialize to flat dict for CSV/Excel."""
        d: dict[str, str] = {
            "full_name": self.full_name,
            "first_name": self.first_name,
            "last_name": self.last_name,
            "email": self.email,
            "email_verified": "Yes" if self.email_verified else "",
            "phone": self.phone,
            "title": self.title,
            "company_name": self.company_name,
            "company_domain": self.company_domain,
            "industry": self.industry,
            "location": self.location,
            "city": self.city,
            "state": self.state,
            "country": self.country,
            "bio": (self.bio or "")[:500],
            "tags": "; ".join(self.tags),
            "score": f"{self.score:.1f}",
            "source_platforms": "; ".join(self.source_platforms),
            "scraped_at": self.scraped_at,
        }
        for p in self.profiles:
            d[f"{p.platform}_url"] = p.url
            if p.username:
                d[f"{p.platform}_username"] = p.username
        for k, v in self.signals.items():
            d[f"signal_{k}"] = str(v)
        return d

    def set_scraped_now(self) -> None:
        self.scraped_at = datetime.now(timezone.utc).isoformat()


@dataclass
class SearchContext:
    """Parameters from a YAML profile, passed to every scraper."""

    search_type: str = "person"
    target_roles: list[str] = field(default_factory=list)
    target_industries: list[str] = field(default_factory=list)

    # Search terms
    keywords: list[str] = field(default_factory=list)
    company_names: list[str] = field(default_factory=list)
    domain_names: list[str] = field(default_factory=list)

    # Filters
    locations: list[str] = field(default_factory=list)
    date_range: tuple[str, str] | None = None

    # Limits
    max_leads_per_scraper: int = 500
    max_total_leads: int = 5000

    # Scraper selection
    enabled_categories: list[str] = field(default_factory=list)
    enabled_scrapers: list[str] = field(default_factory=list)
    disabled_scrapers: list[str] = field(default_factory=list)

    # Per-scraper overrides from YAML
    scraper_overrides: dict[str, dict] = field(default_factory=dict)

    # Extra config (pass-through)
    extra: dict[str, Any] = field(default_factory=dict)

    # Run metadata
    run_id: str = ""
    profile_name: str = ""
