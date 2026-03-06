"""BaseScraper abstract class — all scrapers inherit from this."""
from __future__ import annotations

import asyncio
import logging
import os
import queue
import threading
from abc import ABC, abstractmethod
from enum import Enum
from typing import Any, AsyncIterator, Iterator

from leadgen.core.models import Lead, SearchContext

logger = logging.getLogger(__name__)


class ScraperStrategy(Enum):
    API = "api"            # REST/GraphQL API calls
    HTTP = "http"          # Plain HTTP for static HTML
    BROWSER = "browser"    # Playwright for JS-rendered pages
    HYBRID = "hybrid"      # API primary, browser fallback


class ScraperCategory(Enum):
    SEARCH_ENGINE = "search_engines"
    PROFESSIONAL = "professional"
    STARTUP_VC = "startup_vc"
    DEVELOPER = "developer"
    PACKAGE_REGISTRY = "package_registries"
    SOCIAL = "social"
    BUSINESS = "business"
    B2B_DIRECTORY = "b2b_directories"
    JOB_BOARD = "job_boards"
    CREATIVE = "creative"
    ACADEMIC = "academic"
    EVENTS = "events"
    NEWS_MEDIA = "news_media"
    DOMAIN_WEB = "domain_web"
    EMAIL_DISCOVERY = "email_discovery"
    REVIEW_SITE = "review_sites"
    FREELANCE = "freelance"
    GOVERNMENT = "government"
    CRYPTO_WEB3 = "crypto_web3"
    REAL_ESTATE = "real_estate"
    HEALTHCARE = "healthcare"
    AGGREGATOR = "aggregators"


class BaseScraper(ABC):
    """Universal base class for all scrapers.

    Every scraper must define: name, category, strategy, scrape(ctx).
    """

    @property
    @abstractmethod
    def name(self) -> str:
        ...

    @property
    @abstractmethod
    def category(self) -> ScraperCategory:
        ...

    @property
    @abstractmethod
    def strategy(self) -> ScraperStrategy:
        ...

    @property
    def required_env_vars(self) -> list[str]:
        return []

    @property
    def rate_limit(self) -> tuple[int, float]:
        """(max_requests, period_seconds)."""
        return (60, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        """Override to implement smart filtering."""
        return True

    def is_available(self) -> bool:
        for var in self.required_env_vars:
            if not os.getenv(var):
                return False
        return True

    @abstractmethod
    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        ...
        yield  # type: ignore

    async def enrich(self, lead: Lead) -> Lead:
        return lead

    def get_override(self, ctx: SearchContext, key: str, default: Any = None) -> Any:
        overrides = ctx.scraper_overrides.get(self.name, {})
        return overrides.get(key, default)


class SyncScraperMixin:
    """Mixin for scrapers that use synchronous code internally."""

    def scrape_sync(self, ctx: SearchContext) -> Iterator[Lead]:
        raise NotImplementedError

    async def _wrap_sync(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        q: queue.Queue = queue.Queue()
        sentinel = object()

        def _run():
            try:
                for lead in self.scrape_sync(ctx):
                    q.put(lead)
            except Exception as e:
                q.put(e)
            finally:
                q.put(sentinel)

        thread = threading.Thread(target=_run, daemon=True)
        thread.start()

        while True:
            try:
                item = await asyncio.to_thread(q.get, timeout=1.0)
            except Exception:
                await asyncio.sleep(0.1)
                continue

            if item is sentinel:
                break
            if isinstance(item, Exception):
                logger.error(f"Sync scraper error: {item}")
                break
            yield item
