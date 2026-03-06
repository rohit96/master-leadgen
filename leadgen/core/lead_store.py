"""In-memory lead store with SQLite-backed dedup."""
from __future__ import annotations

import logging
import uuid

from leadgen.core.dedup import DeduplicationEngine
from leadgen.core.merge import merge_leads
from leadgen.core.models import Lead

logger = logging.getLogger(__name__)


class LeadStore:

    def __init__(self, dedup: DeduplicationEngine, force: bool = False):
        self.dedup = dedup
        self.force = force
        self.leads: dict[str, Lead] = {}        # lead_id -> Lead
        self._key_to_id: dict[str, str] = {}    # dedup_key -> lead_id
        self.stats = {"new": 0, "merged": 0, "skipped": 0}

    def add(self, lead: Lead) -> bool:
        """Add a lead. Merges if duplicate. Returns True if new."""
        keys = lead.dedup_keys()
        if not keys:
            self.stats["skipped"] += 1
            return False

        # Check in-memory first
        for key in keys:
            if key in self._key_to_id:
                existing_id = self._key_to_id[key]
                self.leads[existing_id] = merge_leads(
                    self.leads[existing_id], lead
                )
                self.stats["merged"] += 1
                return False

        # Check persistent dedup (from previous runs)
        if not self.force and self.dedup.is_duplicate(lead):
            self.stats["skipped"] += 1
            return False

        # New lead
        lead_id = uuid.uuid4().hex[:12]
        self.leads[lead_id] = lead

        for key in keys:
            self._key_to_id[key] = lead_id

        self.dedup.mark_seen(lead, lead_id)
        self.stats["new"] += 1
        return True

    def get_all(self, min_score: float = 0.0) -> list[Lead]:
        leads = list(self.leads.values())
        if min_score > 0:
            leads = [l for l in leads if l.score >= min_score]
        return sorted(leads, key=lambda l: l.score, reverse=True)

    def get_by_tag(self, tag: str) -> list[Lead]:
        return [l for l in self.leads.values() if tag in l.tags]

    @property
    def count(self) -> int:
        return len(self.leads)
