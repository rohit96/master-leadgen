"""SourceForge — legacy open source project hosting."""
from __future__ import annotations

import asyncio
import logging
from typing import AsyncIterator
from urllib.parse import quote_plus

from leadgen.core.models import Lead, SearchContext
from leadgen.net.browser import get_page
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)


class SourceForgeScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "sourceforge"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DEVELOPER

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (3, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        queries = list(ctx.keywords[:5])

        seen = set()
        for query in queries:
            try:
                async with get_page() as page:
                    url = f"https://sourceforge.net/directory/?q={quote_plus(query)}"
                    await page.goto(url, wait_until="domcontentloaded", timeout=15000)
                    await asyncio.sleep(2)

                    projects = await page.query_selector_all(
                        ".project-info, li.project"
                    )
                    for project in projects[:15]:
                        try:
                            title_el = await project.query_selector("a.result-heading, h3 a")
                            if not title_el:
                                continue
                            title = (await title_el.inner_text()).strip()
                            href = await title_el.get_attribute("href") or ""

                            desc_el = await project.query_selector("p.description, .result-desc")
                            desc = ""
                            if desc_el:
                                desc = (await desc_el.inner_text()).strip()

                            dev_el = await project.query_selector(
                                ".maintainer, [class*='developer']"
                            )
                            dev_name = ""
                            if dev_el:
                                dev_name = (await dev_el.inner_text()).strip()

                            if not dev_name or dev_name in seen:
                                continue
                            seen.add(dev_name)

                            lead = Lead(
                                full_name=dev_name[:50],
                                bio=desc[:300],
                                source_platforms=["sourceforge"],
                                tags=["developer", "open-source"],
                            )
                            if href:
                                project_url = href if href.startswith("http") else f"https://sourceforge.net{href}"
                                lead.add_profile("sourceforge", project_url)

                            lead.signals["project_name"] = title

                            yield lead
                        except Exception:
                            continue
            except Exception as e:
                logger.debug(f"SourceForge search failed: {e}")
