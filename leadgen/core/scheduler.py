"""Async scraper scheduler with concurrency control."""
from __future__ import annotations

import asyncio
import logging
import time
from typing import TYPE_CHECKING

from leadgen.core.lead_store import LeadStore
from leadgen.core.models import SearchContext

if TYPE_CHECKING:
    from leadgen.scrapers.base import BaseScraper

logger = logging.getLogger(__name__)


async def run_scraper(
    scraper: BaseScraper,
    ctx: SearchContext,
    store: LeadStore,
    semaphore: asyncio.Semaphore,
) -> dict:
    """Run a single scraper, collecting leads into the store."""
    stats = {"name": scraper.name, "new": 0, "merged": 0, "errors": 0, "duration": 0.0}

    async with semaphore:
        logger.info(f"Starting scraper: {scraper.name}")
        start = time.monotonic()
        count = 0

        try:
            async for lead in scraper.scrape(ctx):
                lead.set_scraped_now()
                if scraper.name not in lead.source_platforms:
                    lead.source_platforms.append(scraper.name)
                lead.run_id = ctx.run_id

                was_new = store.add(lead)
                if was_new:
                    stats["new"] += 1
                else:
                    stats["merged"] += 1

                count += 1
                if count >= ctx.max_leads_per_scraper:
                    logger.info(f"{scraper.name}: reached limit ({count} leads)")
                    break

                if count % 50 == 0:
                    logger.info(f"{scraper.name}: {count} leads so far...")

        except Exception as e:
            stats["errors"] += 1
            logger.error(f"{scraper.name} failed: {e}", exc_info=True)

        stats["duration"] = round(time.monotonic() - start, 1)
        logger.info(
            f"Finished {scraper.name}: "
            f"{stats['new']} new, {stats['merged']} merged "
            f"in {stats['duration']}s"
        )
        return stats


async def run_all_scrapers(
    scrapers: list[BaseScraper],
    ctx: SearchContext,
    store: LeadStore,
    max_concurrency: int = 3,
) -> list[dict]:
    """Run multiple scrapers concurrently."""
    semaphore = asyncio.Semaphore(max_concurrency)

    tasks = [
        run_scraper(scraper, ctx, store, semaphore)
        for scraper in scrapers
    ]

    results = await asyncio.gather(*tasks, return_exceptions=True)

    # Collect stats
    all_stats = []
    for r in results:
        if isinstance(r, dict):
            all_stats.append(r)
        else:
            logger.error(f"Scraper task failed: {r}")
            all_stats.append({"name": "unknown", "new": 0, "errors": 1})

    return all_stats
