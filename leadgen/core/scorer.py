"""Pluggable lead scoring driven by YAML scoring rubrics."""
from __future__ import annotations

import logging
from typing import Any

from leadgen.core.models import Lead

logger = logging.getLogger(__name__)


# Default scoring rubric (can be overridden per YAML profile)
DEFAULT_RUBRIC: dict[str, Any] = {
    "has_email": 2.0,
    "has_linkedin": 3.0,
    "has_github": 1.0,
    "has_twitter": 0.5,
    "has_phone": 1.5,
    "has_title": 1.0,
    "has_company": 1.0,
    "has_bio": 0.5,
    "multiple_sources": 2.0,          # 2+ source platforms
    "many_sources": 1.0,              # 3+ source platforms
    "email_verified": 1.5,
    # Tag-based scoring (partial match on tags)
    "tag_scores": {
        "founder": 3.0,
        "co-founder": 3.0,
        "cto": 3.0,
        "ceo": 2.0,
        "vp-engineering": 2.0,
        "dead-startup": 2.0,
        "freelancer": 1.0,
        "ai-ml": 1.0,
        "open-source": 1.0,
    },
    # Signal-based scoring (numeric thresholds)
    "signal_scores": {
        "github_stars": [(10, 0.5), (100, 1.0), (1000, 2.0)],
        "funding_raised_usd": [(100000, 0.5), (1000000, 1.0), (10000000, 2.0)],
        "follower_count": [(20, 0.5), (100, 1.0), (1000, 1.5)],
    },
}


def score_lead(lead: Lead, rubric: dict[str, Any] | None = None) -> Lead:
    """Score a lead using the given rubric. Mutates lead.score and lead.score_breakdown."""
    if rubric is None:
        rubric = DEFAULT_RUBRIC

    breakdown: dict[str, float] = {}
    total = 0.0

    # Presence-based scoring
    checks = [
        ("has_email", bool(lead.email)),
        ("has_linkedin", lead.get_profile("linkedin") is not None),
        ("has_github", lead.get_profile("github") is not None),
        ("has_twitter", lead.get_profile("twitter") is not None),
        ("has_phone", bool(lead.phone)),
        ("has_title", bool(lead.title)),
        ("has_company", bool(lead.company_name)),
        ("has_bio", bool(lead.bio)),
        ("email_verified", lead.email_verified),
        ("multiple_sources", len(lead.source_platforms) >= 2),
        ("many_sources", len(lead.source_platforms) >= 3),
    ]
    for key, condition in checks:
        if condition and key in rubric:
            pts = float(rubric[key])
            breakdown[key] = pts
            total += pts

    # Tag-based scoring
    tag_scores = rubric.get("tag_scores", {})
    for tag in lead.tags:
        tag_lower = tag.lower()
        if tag_lower in tag_scores:
            pts = float(tag_scores[tag_lower])
            breakdown[f"tag:{tag_lower}"] = pts
            total += pts

    # Signal-based scoring (threshold tiers)
    signal_scores = rubric.get("signal_scores", {})
    for signal_key, tiers in signal_scores.items():
        val = lead.signals.get(signal_key, 0)
        if not isinstance(val, (int, float)):
            continue
        best_pts = 0.0
        for threshold, pts in sorted(tiers, key=lambda t: t[0]):
            if val >= threshold:
                best_pts = pts
        if best_pts > 0:
            breakdown[f"signal:{signal_key}"] = best_pts
            total += best_pts

    lead.score = round(total, 1)
    lead.score_breakdown = breakdown
    return lead


def score_leads(leads: list[Lead], rubric: dict[str, Any] | None = None) -> list[Lead]:
    """Score a batch of leads."""
    return [score_lead(lead, rubric) for lead in leads]
