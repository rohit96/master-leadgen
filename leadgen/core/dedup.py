"""SQLite-backed deduplication with multi-key matching.

Replaces the fragile JSON-file approach from the old engine.
Scales to millions of leads with O(1) in-memory lookups.
"""
from __future__ import annotations

import logging
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from leadgen.core.models import Lead

logger = logging.getLogger(__name__)


class DeduplicationEngine:

    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.conn = sqlite3.connect(str(db_path))
        self._init_schema()
        self._cache: set[str] = set()
        self._load_cache()

    def _init_schema(self) -> None:
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS dedup_keys (
                key TEXT PRIMARY KEY,
                lead_id TEXT NOT NULL,
                key_type TEXT NOT NULL,
                first_seen TEXT NOT NULL,
                source TEXT DEFAULT ''
            );
            CREATE INDEX IF NOT EXISTS idx_dedup_lead_id ON dedup_keys(lead_id);

            CREATE TABLE IF NOT EXISTS leads (
                lead_id TEXT PRIMARY KEY,
                full_name TEXT DEFAULT '',
                email TEXT DEFAULT '',
                company TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
        """)
        self.conn.commit()

    def _load_cache(self) -> None:
        cursor = self.conn.execute("SELECT key FROM dedup_keys")
        self._cache = {row[0] for row in cursor.fetchall()}
        logger.info(f"Dedup: loaded {len(self._cache)} keys from {self.db_path.name}")

    def is_duplicate(self, lead: Lead) -> bool:
        for key in lead.dedup_keys():
            if key in self._cache:
                return True
        return False

    def find_existing_lead_id(self, lead: Lead) -> str | None:
        for key in lead.dedup_keys():
            if key in self._cache:
                cursor = self.conn.execute(
                    "SELECT lead_id FROM dedup_keys WHERE key = ?", (key,)
                )
                row = cursor.fetchone()
                if row:
                    return row[0]
        return None

    def mark_seen(self, lead: Lead, lead_id: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        source = "; ".join(lead.source_platforms)

        for key in lead.dedup_keys():
            if key in self._cache:
                continue
            self._cache.add(key)
            key_type = key.split(":")[0] if ":" in key else "unknown"
            try:
                self.conn.execute(
                    "INSERT OR IGNORE INTO dedup_keys "
                    "(key, lead_id, key_type, first_seen, source) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (key, lead_id, key_type, now, source),
                )
            except sqlite3.Error as e:
                logger.debug(f"Dedup insert error: {e}")

        # Upsert lead summary
        try:
            self.conn.execute(
                "INSERT INTO leads (lead_id, full_name, email, company, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(lead_id) DO UPDATE SET updated_at = ?",
                (lead_id, lead.full_name, lead.email, lead.company_name, now, now, now),
            )
        except sqlite3.Error:
            pass

        self.conn.commit()

    @property
    def count(self) -> int:
        return len(self._cache)

    def close(self) -> None:
        self.conn.close()
