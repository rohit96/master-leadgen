"""Async HTTP client with retry, backoff, and rate limiting."""
from __future__ import annotations

import asyncio
import logging
import random
from typing import Any

import httpx

from leadgen.net.rate_limiter import RateLimiter
from leadgen.net.ua_rotator import get_random_ua

logger = logging.getLogger(__name__)

# Shared client instance (lazy init)
_client: httpx.AsyncClient | None = None


async def get_client() -> httpx.AsyncClient:
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
    return _client


async def close_client() -> None:
    global _client
    if _client and not _client.is_closed:
        await _client.aclose()
        _client = None


async def fetch(
    url: str,
    *,
    method: str = "GET",
    headers: dict[str, str] | None = None,
    params: dict[str, Any] | None = None,
    json_body: dict | None = None,
    rate_limiter: RateLimiter | None = None,
    max_retries: int = 3,
    rotate_ua: bool = True,
) -> httpx.Response:
    """Make an HTTP request with retry logic, rate limiting, and UA rotation."""
    client = await get_client()

    req_headers = dict(headers or {})
    if rotate_ua and "User-Agent" not in req_headers:
        req_headers["User-Agent"] = get_random_ua()

    for attempt in range(max_retries + 1):
        if rate_limiter:
            await rate_limiter.wait()

        try:
            resp = await client.request(
                method, url, headers=req_headers, params=params, json=json_body,
            )

            if resp.status_code == 429:
                retry_after = int(resp.headers.get("Retry-After", "60"))
                logger.warning(f"Rate limited on {url}, waiting {retry_after}s")
                await asyncio.sleep(retry_after)
                continue

            if resp.status_code == 403:
                logger.warning(f"403 Forbidden: {url}")
                if attempt < max_retries:
                    await asyncio.sleep(2 ** attempt + random.random())
                    req_headers["User-Agent"] = get_random_ua()
                    continue
                return resp

            resp.raise_for_status()
            return resp

        except httpx.TimeoutException:
            logger.warning(f"Timeout on {url} (attempt {attempt + 1})")
            if attempt < max_retries:
                await asyncio.sleep(2 ** attempt)
            else:
                raise

        except httpx.HTTPStatusError as e:
            if e.response.status_code >= 500 and attempt < max_retries:
                await asyncio.sleep(2 ** attempt)
                continue
            raise

        except httpx.RequestError as e:
            logger.warning(f"Request error on {url}: {e}")
            if attempt < max_retries:
                await asyncio.sleep(2 ** attempt)
            else:
                raise

    raise httpx.RequestError(f"All {max_retries + 1} attempts failed for {url}")


async def fetch_json(url: str, **kwargs) -> dict | list:
    """Convenience: fetch URL and parse JSON response."""
    resp = await fetch(url, **kwargs)
    return resp.json()
