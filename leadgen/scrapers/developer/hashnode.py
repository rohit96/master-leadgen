"""Hashnode — developer blog platform with GraphQL API."""
from __future__ import annotations

import logging
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.http_client import fetch
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

HASHNODE_GQL = "https://gql.hashnode.com/"


class HashnodeScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "hashnode"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DEVELOPER

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)
        queries = list(ctx.keywords[:5])
        for company in ctx.company_names[:10]:
            queries.append(company)

        seen = set()

        for query in queries:
            try:
                gql_query = {
                    "query": """
                    query SearchPosts($query: String!) {
                        searchPostsOfFeed(input: { query: $query, first: 20 }) {
                            edges {
                                node {
                                    title
                                    brief
                                    author {
                                        name
                                        username
                                        bio { text }
                                        socialMediaLinks {
                                            twitter
                                            github
                                            linkedin
                                            website
                                        }
                                        followersCount
                                    }
                                }
                            }
                        }
                    }
                    """,
                    "variables": {"query": query},
                }

                await limiter.acquire()
                resp = await fetch(
                    HASHNODE_GQL,
                    method="POST",
                    json_body=gql_query,
                    headers={"Content-Type": "application/json"},
                )
                data = resp.json() if resp.status_code == 200 else {}

                edges = (
                    data.get("data", {})
                    .get("searchPostsOfFeed", {})
                    .get("edges", [])
                )

                for edge in edges:
                    node = edge.get("node", {})
                    author = node.get("author", {})
                    if not author:
                        continue

                    username = author.get("username", "")
                    name = author.get("name", "")

                    if username in seen or not name:
                        continue
                    seen.add(username)

                    bio_obj = author.get("bio", {})
                    bio = bio_obj.get("text", "") if bio_obj else ""
                    social = author.get("socialMediaLinks", {}) or {}

                    lead = Lead(
                        full_name=name,
                        bio=bio[:300] if bio else "",
                        source_platforms=["hashnode"],
                        tags=["developer", "tech-writer"],
                    )
                    if username:
                        lead.add_profile("hashnode", f"https://hashnode.com/@{username}")
                    if social.get("github"):
                        lead.add_profile("github", social["github"])
                    if social.get("twitter"):
                        lead.add_profile("twitter", social["twitter"])
                    if social.get("linkedin"):
                        lead.add_profile("linkedin", social["linkedin"])
                    if social.get("website"):
                        lead.signals["website"] = social["website"]

                    followers = author.get("followersCount", 0)
                    if followers:
                        lead.signals["hashnode_followers"] = followers

                    for company in ctx.company_names:
                        if company.lower() in (name + (bio or "")).lower():
                            lead.company_name = company

                    yield lead
            except Exception as e:
                logger.debug(f"Hashnode search failed: {e}")
