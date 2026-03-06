"""Optional proxy rotation (for future use)."""
from __future__ import annotations

import os
import random
import logging

logger = logging.getLogger(__name__)


class ProxyManager:
    """Rotates through a list of proxy URLs from PROXY_URLS env var."""

    def __init__(self):
        raw = os.getenv("PROXY_URLS", "")
        self.proxies = [p.strip() for p in raw.split(",") if p.strip()]
        if self.proxies:
            logger.info(f"Loaded {len(self.proxies)} proxies")

    def get_proxy(self) -> str | None:
        if not self.proxies:
            return None
        return random.choice(self.proxies)

    @property
    def available(self) -> bool:
        return bool(self.proxies)
