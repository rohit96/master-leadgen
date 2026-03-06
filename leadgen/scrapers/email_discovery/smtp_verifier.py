"""SMTP email verifier — checks mailbox existence via RCPT TO.

Verifies whether an email address exists by:
  1. DNS MX lookup to find the mail server
  2. SMTP RCPT TO probe (no email is actually sent)

This is an *enrichment* scraper: it does not discover new leads. Instead,
it takes leads that already have an email (e.g. from the permutator or
Hunter) and sets email_verified=True/False after probing.

No API keys required. Uses raw asyncio sockets.

Caveats:
  - Many large mail providers (Gmail, Outlook, Yahoo) accept all RCPT TO
    commands and therefore give false positives. The scraper tags these
    domains as "catch-all" in signals.
  - Some MTAs rate-limit or block VRFY/RCPT probes. We handle gracefully.
  - Requires outbound port 25 to be open (blocked by some cloud providers).
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
import socket
from datetime import datetime, timezone
from typing import AsyncIterator

from leadgen.core.models import Lead, SearchContext
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

# Well-known catch-all / RCPT-unreliable domains
_CATCH_ALL_DOMAINS: frozenset[str] = frozenset({
    "gmail.com", "googlemail.com", "outlook.com", "hotmail.com",
    "live.com", "yahoo.com", "yahoo.co.uk", "aol.com", "icloud.com",
    "me.com", "protonmail.com", "proton.me", "zoho.com",
})

# HELO identity used during the SMTP handshake
_HELO_DOMAIN = "verify.leadgen.local"

# Timeout for individual SMTP operations (seconds)
_SMTP_TIMEOUT = 10.0

# Maximum concurrent SMTP connections
_MAX_CONCURRENCY = 5


class SmtpVerifierScraper(BaseScraper):
    """Verify email addresses via SMTP RCPT TO without sending mail."""

    @property
    def name(self) -> str:
        return "smtp_verifier"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.EMAIL_DISCOVERY

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.HTTP  # raw sockets, not browser

    @property
    def rate_limit(self) -> tuple[int, float]:
        # Conservative: 10 verifications per minute
        return (10, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        # This scraper is used for enrichment, not primary scraping.
        # Returning False so it is not called during the scrape phase.
        return False

    # ------------------------------------------------------------------
    # Scrape — intentionally a no-op (enrichment only)
    # ------------------------------------------------------------------

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        """SMTP verifier does not discover leads; use enrich() instead."""
        logger.debug(
            "SmtpVerifier.scrape() called — this is an enrichment-only "
            "scraper; returning immediately"
        )
        return
        yield  # type: ignore[misc]  # makes this a valid AsyncIterator

    # ------------------------------------------------------------------
    # Enrichment — the core logic
    # ------------------------------------------------------------------

    async def enrich(self, lead: Lead) -> Lead:
        """Verify a lead's email address via SMTP RCPT TO.

        Sets:
          - lead.email_verified = True/False
          - lead.signals["smtp_result"] = "valid" | "invalid" | "catch_all"
                                         | "error" | "timeout"
          - lead.signals["smtp_mx"] = MX host used
        """
        email = (lead.email or "").strip().lower()
        if not email or "@" not in email:
            return lead

        # Already verified by a higher-confidence source? Skip.
        if lead.email_verified:
            return lead

        domain = email.split("@", 1)[1]

        # Skip known catch-all providers (they accept everything)
        if domain in _CATCH_ALL_DOMAINS:
            lead.signals["smtp_result"] = "catch_all"
            lead.signals["smtp_note"] = (
                f"{domain} is a known catch-all provider; "
                "RCPT TO verification unreliable"
            )
            logger.debug(f"Skipping SMTP verify for catch-all domain {domain}")
            return lead

        # Also check permuted candidates stored by the permutator
        permutations: list[str] = lead.signals.get("email_permutations", [])
        if permutations and not lead.email_verified:
            # Verify primary email first; if invalid, try permutations
            result = await self._verify_email(email)
            if result == "valid":
                lead.email_verified = True
                lead.signals["smtp_result"] = "valid"
            elif permutations:
                # Try each permutation until one is valid
                for alt_email in permutations:
                    if alt_email == email:
                        continue
                    alt_domain = alt_email.split("@", 1)[1]
                    if alt_domain in _CATCH_ALL_DOMAINS:
                        continue
                    alt_result = await self._verify_email(alt_email)
                    if alt_result == "valid":
                        lead.email = alt_email
                        lead.email_verified = True
                        lead.signals["smtp_result"] = "valid"
                        lead.signals["smtp_original_email"] = email
                        break
                else:
                    lead.email_verified = False
                    lead.signals["smtp_result"] = result
        else:
            result = await self._verify_email(email)
            if result == "valid":
                lead.email_verified = True
                lead.signals["smtp_result"] = "valid"
            elif result == "catch_all":
                lead.signals["smtp_result"] = "catch_all"
            else:
                lead.email_verified = False
                lead.signals["smtp_result"] = result

        lead.last_enriched_at = datetime.now(timezone.utc).isoformat()
        if "smtp_verifier" not in lead.source_platforms:
            lead.source_platforms.append("smtp_verifier")

        return lead

    # ------------------------------------------------------------------
    # Bulk verification helper
    # ------------------------------------------------------------------

    async def verify_batch(self, leads: list[Lead]) -> list[Lead]:
        """Verify a batch of leads concurrently (convenience method).

        Respects _MAX_CONCURRENCY to avoid overwhelming mail servers.
        """
        semaphore = asyncio.Semaphore(_MAX_CONCURRENCY)

        async def _verify_one(lead: Lead) -> Lead:
            async with semaphore:
                return await self.enrich(lead)

        return list(await asyncio.gather(*[_verify_one(ld) for ld in leads]))

    # ------------------------------------------------------------------
    # Low-level SMTP verification
    # ------------------------------------------------------------------

    async def _verify_email(self, email: str) -> str:
        """Probe an email address and return a result string.

        Returns one of: "valid", "invalid", "catch_all", "error", "timeout".
        """
        domain = email.split("@", 1)[1]

        # Step 1: DNS MX lookup
        mx_host = await self._resolve_mx(domain)
        if not mx_host:
            logger.debug(f"No MX record found for {domain}")
            return "error"

        # Step 2: SMTP conversation
        try:
            result = await asyncio.wait_for(
                self._smtp_check(mx_host, email, domain),
                timeout=_SMTP_TIMEOUT * 3,  # total budget for full conversation
            )
            return result
        except asyncio.TimeoutError:
            logger.debug(f"SMTP timeout verifying {email} via {mx_host}")
            return "timeout"
        except Exception as exc:
            logger.debug(f"SMTP error verifying {email}: {exc}")
            return "error"

    async def _resolve_mx(self, domain: str) -> str | None:
        """Look up the highest-priority MX host for a domain.

        Falls back to the domain itself (implicit MX) if no MX records exist.
        Uses asyncio.to_thread to keep the event loop unblocked.
        """
        try:
            import dns.resolver

            def _lookup() -> str | None:
                try:
                    answers = dns.resolver.resolve(domain, "MX")
                    # Sort by preference (lowest = highest priority)
                    records = sorted(answers, key=lambda r: r.preference)
                    if records:
                        # MX exchange comes with trailing dot; strip it
                        return str(records[0].exchange).rstrip(".")
                except dns.resolver.NoAnswer:
                    return domain  # implicit MX fallback
                except dns.resolver.NXDOMAIN:
                    return None
                except Exception as exc:
                    logger.debug(f"DNS MX lookup error for {domain}: {exc}")
                    return None

            return await asyncio.to_thread(_lookup)

        except ImportError:
            # dnspython not installed — fall back to socket.getaddrinfo
            logger.debug(
                "dnspython not available; falling back to socket MX for %s",
                domain,
            )
            return await self._resolve_mx_socket(domain)

    async def _resolve_mx_socket(self, domain: str) -> str | None:
        """Fallback MX resolution using raw socket when dnspython is absent.

        This cannot parse MX records directly, so it just checks if the
        domain has an A record and uses the domain as implicit MX.
        """
        def _resolve() -> str | None:
            try:
                socket.getaddrinfo(domain, 25, socket.AF_INET)
                return domain
            except socket.gaierror:
                return None

        return await asyncio.to_thread(_resolve)

    async def _smtp_check(
        self, mx_host: str, email: str, domain: str,
    ) -> str:
        """Perform the SMTP RCPT TO check.

        Returns: "valid", "invalid", or "catch_all".
        """
        reader: asyncio.StreamReader | None = None
        writer: asyncio.StreamWriter | None = None

        try:
            reader, writer = await asyncio.wait_for(
                asyncio.open_connection(mx_host, 25),
                timeout=_SMTP_TIMEOUT,
            )

            # Read banner
            banner = await self._read_response(reader)
            if not banner.startswith("220"):
                return "error"

            # EHLO / HELO
            await self._send_command(writer, f"EHLO {_HELO_DOMAIN}")
            ehlo_resp = await self._read_response(reader)
            if not ehlo_resp.startswith("250"):
                # Fall back to HELO
                await self._send_command(writer, f"HELO {_HELO_DOMAIN}")
                helo_resp = await self._read_response(reader)
                if not helo_resp.startswith("250"):
                    return "error"

            # MAIL FROM (use a disposable sender)
            sender = f"verify@{_HELO_DOMAIN}"
            await self._send_command(writer, f"MAIL FROM:<{sender}>")
            mail_resp = await self._read_response(reader)
            if not mail_resp.startswith("250"):
                return "error"

            # RCPT TO — the critical check
            await self._send_command(writer, f"RCPT TO:<{email}>")
            rcpt_resp = await self._read_response(reader)

            # Interpret SMTP response code
            code = self._extract_code(rcpt_resp)

            if code == 250:
                # Server accepted the recipient — but might be catch-all
                is_catch_all = await self._detect_catch_all(
                    writer, reader, domain,
                )
                return "catch_all" if is_catch_all else "valid"
            elif code == 550 or code == 551 or code == 553:
                return "invalid"
            elif code == 452 or code == 421:
                # Temporary rejection — treat as inconclusive
                return "error"
            else:
                return "error"

        finally:
            if writer:
                try:
                    await self._send_command(writer, "QUIT")
                    writer.close()
                    await writer.wait_closed()
                except Exception:
                    pass

    async def _detect_catch_all(
        self,
        writer: asyncio.StreamWriter,
        reader: asyncio.StreamReader,
        domain: str,
    ) -> bool:
        """Probe with a random non-existent address to detect catch-all servers.

        If the server also accepts a clearly fake address, it is a catch-all
        and individual RCPT TO results are unreliable.
        """
        random_local = f"leadgen_probe_{random.randint(100000, 999999)}"
        fake_email = f"{random_local}@{domain}"

        try:
            await self._send_command(writer, f"RCPT TO:<{fake_email}>")
            resp = await self._read_response(reader)
            code = self._extract_code(resp)
            return code == 250  # catch-all if it accepts the fake address
        except Exception:
            return False

    # ------------------------------------------------------------------
    # SMTP I/O helpers
    # ------------------------------------------------------------------

    @staticmethod
    async def _send_command(writer: asyncio.StreamWriter, command: str) -> None:
        """Send a single SMTP command."""
        writer.write(f"{command}\r\n".encode())
        await writer.drain()

    @staticmethod
    async def _read_response(reader: asyncio.StreamReader) -> str:
        """Read a complete SMTP response (may be multi-line).

        SMTP multi-line responses use a dash after the code (e.g. "250-")
        for continuation lines and a space (e.g. "250 ") for the final line.
        """
        lines: list[str] = []
        while True:
            raw = await asyncio.wait_for(reader.readline(), timeout=_SMTP_TIMEOUT)
            line = raw.decode("utf-8", errors="replace").strip()
            lines.append(line)
            # Check if this is the final line (code followed by space, not dash)
            if len(line) >= 4 and line[3] == " ":
                break
            if not line:
                break
        return "\n".join(lines)

    @staticmethod
    def _extract_code(response: str) -> int:
        """Extract the numeric SMTP status code from a response."""
        match = re.match(r"(\d{3})", response)
        return int(match.group(1)) if match else 0
