"""Cross-platform lead enrichment orchestrator."""
from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from leadgen.core.models import Lead

if TYPE_CHECKING:
    from leadgen.scrapers.base import BaseScraper

logger = logging.getLogger(__name__)


async def enrich_lead(lead: Lead, scrapers: list[BaseScraper]) -> Lead:
    """Enrich a single lead across multiple scrapers."""
    for scraper in scrapers:
        try:
            lead = await scraper.enrich(lead)
        except Exception as e:
            logger.debug(f"Enrichment failed for {scraper.name}: {e}")
    return lead


async def enrich_leads(
    leads: list[Lead],
    scrapers: list[BaseScraper],
    max_concurrency: int = 5,
) -> list[Lead]:
    """Enrich a batch of leads concurrently."""
    semaphore = asyncio.Semaphore(max_concurrency)

    async def _enrich_one(lead: Lead) -> Lead:
        async with semaphore:
            return await enrich_lead(lead, scrapers)

    tasks = [_enrich_one(lead) for lead in leads]
    return await asyncio.gather(*tasks)
