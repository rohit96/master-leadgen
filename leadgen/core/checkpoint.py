"""Checkpoint/resume for long-running scrapes."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from datetime import datetime, timezone

from leadgen.config import CHECKPOINT_DIR

logger = logging.getLogger(__name__)


class CheckpointManager:

    def __init__(self, run_id: str):
        self.run_id = run_id
        self.path = CHECKPOINT_DIR / f"{run_id}.json"
        self.data: dict = self._load()

    def _load(self) -> dict:
        if self.path.exists():
            try:
                return json.loads(self.path.read_text())
            except json.JSONDecodeError:
                logger.warning(f"Corrupt checkpoint: {self.path}")
        return {
            "run_id": self.run_id,
            "started_at": datetime.now(timezone.utc).isoformat(),
            "completed_scrapers": [],
            "lead_count": 0,
        }

    def save(self, lead_count: int = 0) -> None:
        self.data["lead_count"] = lead_count
        self.data["updated_at"] = datetime.now(timezone.utc).isoformat()
        self.path.write_text(json.dumps(self.data, indent=2))

    def mark_scraper_done(self, scraper_name: str) -> None:
        if scraper_name not in self.data["completed_scrapers"]:
            self.data["completed_scrapers"].append(scraper_name)
            self.save()

    def is_scraper_done(self, scraper_name: str) -> bool:
        return scraper_name in self.data["completed_scrapers"]

    def get_remaining_scrapers(self, all_scrapers: list[str]) -> list[str]:
        done = set(self.data["completed_scrapers"])
        return [s for s in all_scrapers if s not in done]
