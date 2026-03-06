"""Lead merge logic — combine data from multiple sources into one record."""
from __future__ import annotations

from leadgen.core.models import Lead


def merge_leads(existing: Lead, new: Lead) -> Lead:
    """Merge `new` into `existing`, preferring non-empty fields from `new`."""

    # Simple string fields: prefer non-empty
    for attr in (
        "full_name", "first_name", "last_name", "email", "phone",
        "title", "company_name", "company_domain", "industry",
        "location", "city", "state", "country", "bio",
    ):
        existing_val = getattr(existing, attr)
        new_val = getattr(new, attr)
        if new_val and not existing_val:
            setattr(existing, attr, new_val)

    # Booleans: OR
    if new.email_verified:
        existing.email_verified = True

    # Profiles: union by normalized URL
    existing_urls = {p.normalized_url() for p in existing.profiles}
    for p in new.profiles:
        if p.normalized_url() not in existing_urls:
            existing.profiles.append(p)
            existing_urls.add(p.normalized_url())

    # Tags: union
    existing_tags = set(existing.tags)
    for tag in new.tags:
        if tag not in existing_tags:
            existing.tags.append(tag)
            existing_tags.add(tag)

    # Source platforms: union
    existing_srcs = set(existing.source_platforms)
    for src in new.source_platforms:
        if src not in existing_srcs:
            existing.source_platforms.append(src)
            existing_srcs.add(src)

    # Signals: merge, prefer higher numeric values
    for k, v in new.signals.items():
        if k not in existing.signals:
            existing.signals[k] = v
        elif isinstance(v, (int, float)) and isinstance(existing.signals[k], (int, float)):
            existing.signals[k] = max(existing.signals[k], v)

    return existing
