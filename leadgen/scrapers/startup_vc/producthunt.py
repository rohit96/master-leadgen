"""ProductHunt scraper — finds makers/founders of products.

Uses the ProductHunt public GraphQL API (no auth needed for basic queries).
"""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

PH_GRAPHQL_URL = "https://www.producthunt.com/frontend/graphql"


class ProductHuntScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "producthunt"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.STARTUP_VC

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (10, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.company_names or ctx.keywords)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        queries = ctx.company_names + ctx.keywords

        for query in queries[:20]:
            try:
                gql = {
                    "query": """
                        query SearchPosts($query: String!) {
                            posts(order: VOTES, search: $query, first: 10) {
                                edges {
                                    node {
                                        name
                                        tagline
                                        url
                                        website
                                        makers {
                                            name
                                            username
                                            headline
                                            twitterUsername
                                            websiteUrl
                                        }
                                    }
                                }
                            }
                        }
                    """,
                    "variables": {"query": query},
                }

                resp = await fetch(
                    PH_GRAPHQL_URL,
                    method="POST",
                    json_body=gql,
                    headers={"Content-Type": "application/json"},
                    rate_limiter=limiter,
                )
                data = resp.json()

                edges = data.get("data", {}).get("posts", {}).get("edges", [])
                for edge in edges:
                    node = edge.get("node", {})
                    product_name = node.get("name", "")

                    for maker in node.get("makers", []):
                        lead = self._parse_maker(maker, product_name, query)
                        if lead:
                            yield lead

            except Exception as e:
                logger.debug(f"ProductHunt search failed for '{query}': {e}")

    def _parse_maker(self, maker: dict, product_name: str, query: str) -> Lead | None:
        name = maker.get("name", "").strip()
        if not name:
            return None

        lead = Lead(
            full_name=name,
            company_name=product_name,
            bio=maker.get("headline", ""),
            source_platforms=["producthunt"],
            tags=["maker"],
        )

        parts = name.split(None, 1)
        lead.first_name = parts[0] if parts else ""
        lead.last_name = parts[1] if len(parts) > 1 else ""

        username = maker.get("username", "")
        if username:
            lead.add_profile("producthunt", f"https://www.producthunt.com/@{username}", username)

        twitter = maker.get("twitterUsername", "")
        if twitter:
            lead.add_profile("twitter", f"https://twitter.com/{twitter}", twitter)

        website = maker.get("websiteUrl", "")
        if website:
            lead.company_domain = website

        # Extract title from headline
        headline = maker.get("headline", "").lower()
        for role in ["founder", "co-founder", "ceo", "cto"]:
            if role in headline:
                lead.tags.append(role)
                if not lead.title:
                    lead.title = role.title()
        if not lead.title and headline:
            lead.title = maker.get("headline", "")[:100]

        return lead
