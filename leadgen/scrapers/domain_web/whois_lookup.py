"""WHOIS domain lookup scraper — registrant and domain metadata extraction.

Uses raw socket WHOIS queries to the appropriate TLD WHOIS servers,
with RDAP (rdap.org) as a structured JSON fallback. Extracts registrant
names, emails, organizations, registration/expiration dates, name servers,
and registrar information.

Handles privacy-protected domains by yielding domain-level metadata leads
even when registrant identity is redacted.
"""
from __future__ import annotations

import asyncio
import logging
import re
import socket
from typing import AsyncIterator

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

# WHOIS servers by TLD
WHOIS_SERVERS: dict[str, str] = {
    "com": "whois.verisign-grs.com",
    "net": "whois.verisign-grs.com",
    "org": "whois.pir.org",
    "io": "whois.nic.io",
    "co": "whois.nic.co",
    "ai": "whois.nic.ai",
    "app": "whois.nic.google",
    "dev": "whois.nic.google",
    "tech": "whois.nic.tech",
    "xyz": "whois.nic.xyz",
    "me": "whois.nic.me",
    "info": "whois.afilias.net",
    "biz": "whois.biz",
    "us": "whois.nic.us",
    "uk": "whois.nic.uk",
    "de": "whois.denic.de",
    "fr": "whois.nic.fr",
    "nl": "whois.domain-registry.nl",
    "ca": "whois.cira.ca",
    "au": "whois.auda.org.au",
    "in": "whois.registry.in",
    "sg": "whois.sgnic.sg",
    "se": "whois.iis.se",
    "jp": "whois.jprs.jp",
    "kr": "whois.kr",
    "br": "whois.registro.br",
    "mx": "whois.mx",
    "za": "whois.registry.net.za",
    "nz": "whois.srs.net.nz",
}

# RDAP bootstrap for fallback
RDAP_BOOTSTRAP = "https://rdap.org/domain"


class WhoisLookupScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "whois_lookup"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DOMAIN_WEB

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        # WHOIS servers are sensitive to query rate
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.domain_names or ctx.company_names)

    # ------------------------------------------------------------------
    # Main entry
    # ------------------------------------------------------------------

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        domains = list(ctx.domain_names)

        # Guess domains from company names
        for company in ctx.company_names:
            slug = company.lower().replace(" ", "").replace("-", "")
            for tld in ["com", "io", "co", "ai"]:
                candidate = f"{slug}.{tld}"
                if candidate not in domains:
                    domains.append(candidate)

        seen_domains: set[str] = set()
        yielded = 0

        for domain in domains:
            domain = domain.lower().strip()
            if domain in seen_domains:
                continue
            seen_domains.add(domain)

            if yielded >= ctx.max_leads_per_scraper:
                break

            async for lead in self._lookup_domain(domain, limiter, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    # ------------------------------------------------------------------
    # Domain lookup orchestrator
    # ------------------------------------------------------------------

    async def _lookup_domain(
        self, domain: str, limiter: RateLimiter, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Perform WHOIS lookup for a domain, falling back to RDAP."""
        # Try socket-based WHOIS first
        whois_text = await self._query_whois(domain, limiter)

        if whois_text:
            async for lead in self._parse_whois(whois_text, domain, ctx):
                yield lead
                return  # Got results from WHOIS, no need for RDAP

        # Fallback to RDAP
        async for lead in self._query_rdap(domain, limiter, ctx):
            yield lead

    # ------------------------------------------------------------------
    # Socket-based WHOIS
    # ------------------------------------------------------------------

    async def _query_whois(self, domain: str, limiter: RateLimiter) -> str:
        """Query a WHOIS server for domain information using raw sockets."""
        tld = domain.rsplit(".", 1)[-1] if "." in domain else ""
        server = WHOIS_SERVERS.get(tld)

        if not server:
            logger.debug(f"No WHOIS server known for TLD '.{tld}'")
            return ""

        await limiter.wait()

        try:
            result = await asyncio.to_thread(
                self._whois_socket_query, domain, server
            )
            return result
        except Exception as e:
            logger.debug(f"WHOIS query failed for {domain}: {e}")
            return ""

    @staticmethod
    def _whois_socket_query(domain: str, server: str, port: int = 43) -> str:
        """Synchronous WHOIS query via socket (runs in thread)."""
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(10)
        try:
            sock.connect((server, port))
            query = f"{domain}\r\n"
            sock.sendall(query.encode("utf-8"))

            response = b""
            while True:
                try:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    response += chunk
                except socket.timeout:
                    break

            return response.decode("utf-8", errors="replace")
        finally:
            sock.close()

    # ------------------------------------------------------------------
    # WHOIS text parsing
    # ------------------------------------------------------------------

    async def _parse_whois(
        self, whois_text: str, domain: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Parse WHOIS response text and extract registrant information."""
        fields = self._extract_whois_fields(whois_text)

        registrant_name = fields.get("registrant_name", "")
        registrant_org = fields.get("registrant_org", "")
        registrant_email = fields.get("registrant_email", "")
        registrant_country = fields.get("registrant_country", "")
        registrant_state = fields.get("registrant_state", "")
        registrant_city = fields.get("registrant_city", "")
        admin_name = fields.get("admin_name", "")
        admin_email = fields.get("admin_email", "")
        tech_name = fields.get("tech_name", "")
        tech_email = fields.get("tech_email", "")
        creation_date = fields.get("creation_date", "")
        expiration_date = fields.get("expiration_date", "")
        updated_date = fields.get("updated_date", "")
        name_servers = fields.get("name_servers", "")
        registrar = fields.get("registrar", "")
        status = fields.get("status", "")

        # Determine company from context or registrant org
        company_name = self._match_company(domain, ctx) or registrant_org or ""

        # Check if data is privacy-protected
        is_privacy_protected = self._is_privacy_protected(
            registrant_name, registrant_email, registrant_org
        )

        # Determine if domain is expired
        is_expired = False
        if expiration_date:
            try:
                from datetime import datetime, timezone
                # Try common date formats
                for fmt in ["%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%d", "%d-%b-%Y",
                            "%Y-%m-%dT%H:%M:%S%z"]:
                    try:
                        exp_dt = datetime.strptime(expiration_date.strip()[:19], fmt[:min(len(fmt), 19)])
                        if exp_dt.replace(tzinfo=None) < datetime.now():
                            is_expired = True
                        break
                    except ValueError:
                        continue
            except Exception:
                pass

        # Common signals dict for all leads from this domain
        domain_signals = {
            "domain": domain,
            "registrar": registrar,
            "creation_date": creation_date,
            "expiration_date": expiration_date,
            "updated_date": updated_date,
            "name_servers": name_servers,
            "domain_status": status,
        }
        if is_expired:
            domain_signals["domain_expired"] = "true"

        # Yield registrant as a lead if we have real data
        if registrant_name and not is_privacy_protected:
            lead = Lead(
                full_name=registrant_name,
                email=registrant_email or "",
                company_name=company_name,
                company_domain=domain,
                country=registrant_country,
                state=registrant_state,
                city=registrant_city,
                lead_type=LeadType.PERSON,
                source_platforms=["whois"],
                tags=["domain-registrant"],
            )

            parts = registrant_name.split(None, 1)
            if parts:
                lead.first_name = parts[0]
                lead.last_name = parts[1] if len(parts) > 1 else ""

            lead.signals.update(domain_signals)
            if registrant_org:
                lead.signals["registrant_organization"] = registrant_org
            if is_expired:
                lead.tags.append("expired-domain")

            lead.set_scraped_now()
            yield lead

        # Yield admin contact if different from registrant
        if (
            admin_name
            and admin_name != registrant_name
            and not self._is_privacy_protected(admin_name, admin_email, "")
        ):
            lead = Lead(
                full_name=admin_name,
                email=admin_email or "",
                company_name=company_name,
                company_domain=domain,
                lead_type=LeadType.PERSON,
                source_platforms=["whois"],
                tags=["domain-admin-contact"],
            )
            parts = admin_name.split(None, 1)
            if parts:
                lead.first_name = parts[0]
                lead.last_name = parts[1] if len(parts) > 1 else ""
            lead.signals["domain"] = domain
            lead.set_scraped_now()
            yield lead

        # Yield tech contact if different from both
        if (
            tech_name
            and tech_name != registrant_name
            and tech_name != admin_name
            and not self._is_privacy_protected(tech_name, tech_email, "")
        ):
            lead = Lead(
                full_name=tech_name,
                email=tech_email or "",
                company_name=company_name,
                company_domain=domain,
                lead_type=LeadType.PERSON,
                source_platforms=["whois"],
                tags=["domain-tech-contact"],
            )
            parts = tech_name.split(None, 1)
            if parts:
                lead.first_name = parts[0]
                lead.last_name = parts[1] if len(parts) > 1 else ""
            lead.signals["domain"] = domain
            lead.set_scraped_now()
            yield lead

        # Yield domain-level lead with metadata even if registrant is hidden
        if is_privacy_protected or not registrant_name:
            lead = Lead(
                full_name=company_name or domain,
                company_name=company_name,
                company_domain=domain,
                country=registrant_country,
                lead_type=LeadType.COMPANY,
                source_platforms=["whois"],
                tags=["domain-record", "privacy-protected"],
            )
            lead.signals.update(domain_signals)
            if is_expired:
                lead.tags.append("expired-domain")

            # Infer email provider from name servers or registrar
            email_provider = self._infer_email_provider(name_servers, registrar)
            if email_provider:
                lead.signals["email_provider"] = email_provider

            lead.set_scraped_now()
            yield lead

    # ------------------------------------------------------------------
    # WHOIS field extraction
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_whois_fields(text: str) -> dict[str, str]:
        """Extract structured fields from raw WHOIS text."""
        fields: dict[str, str] = {}

        # Field patterns -- WHOIS formats vary by registrar and TLD
        field_patterns: dict[str, list[str]] = {
            "registrant_name": [
                r"Registrant Name:\s*(.+)",
                r"Registrant:\s*(.+)",
                r"owner-name:\s*(.+)",
                r"holder:\s*(.+)",
            ],
            "registrant_org": [
                r"Registrant Organization:\s*(.+)",
                r"Registrant Organisation:\s*(.+)",
                r"org-name:\s*(.+)",
                r"Organisation Name:\s*(.+)",
            ],
            "registrant_email": [
                r"Registrant Email:\s*(.+)",
                r"Registrant Contact Email:\s*(.+)",
                r"e-mail:\s*(.+)",
            ],
            "registrant_country": [
                r"Registrant Country:\s*(.+)",
                r"Registrant Country Code:\s*(.+)",
                r"country:\s*(.+)",
            ],
            "registrant_state": [
                r"Registrant State/Province:\s*(.+)",
                r"Registrant State:\s*(.+)",
            ],
            "registrant_city": [
                r"Registrant City:\s*(.+)",
            ],
            "admin_name": [
                r"Admin Name:\s*(.+)",
                r"Administrative Contact Name:\s*(.+)",
            ],
            "admin_email": [
                r"Admin Email:\s*(.+)",
                r"Administrative Contact Email:\s*(.+)",
            ],
            "tech_name": [
                r"Tech Name:\s*(.+)",
                r"Technical Contact Name:\s*(.+)",
            ],
            "tech_email": [
                r"Tech Email:\s*(.+)",
                r"Technical Contact Email:\s*(.+)",
            ],
            "creation_date": [
                r"Creation Date:\s*(.+)",
                r"Created Date:\s*(.+)",
                r"Registration Date:\s*(.+)",
                r"created:\s*(.+)",
                r"Created:\s*(.+)",
            ],
            "expiration_date": [
                r"Registry Expiry Date:\s*(.+)",
                r"Expiration Date:\s*(.+)",
                r"Expiry Date:\s*(.+)",
                r"paid-till:\s*(.+)",
                r"expires:\s*(.+)",
            ],
            "updated_date": [
                r"Updated Date:\s*(.+)",
                r"Last Updated:\s*(.+)",
                r"last-modified:\s*(.+)",
            ],
            "registrar": [
                r"Registrar:\s*(.+)",
                r"Sponsoring Registrar:\s*(.+)",
                r"registrar:\s*(.+)",
            ],
            "status": [
                r"Domain Status:\s*(.+)",
                r"Status:\s*(.+)",
            ],
            "name_servers": [
                r"Name Server:\s*(.+)",
                r"nserver:\s*(.+)",
            ],
        }

        for field_name, patterns in field_patterns.items():
            for pattern in patterns:
                match = re.search(pattern, text, re.IGNORECASE)
                if match:
                    value = match.group(1).strip()
                    if value and value.lower() not in (
                        "redacted", "data protected", "not disclosed",
                        "redacted for privacy", "please query",
                    ):
                        fields[field_name] = value
                        break

        # For name servers, collect all of them
        ns_matches = re.findall(
            r"(?:Name Server|nserver):\s*(.+)", text, re.IGNORECASE
        )
        if ns_matches:
            fields["name_servers"] = "; ".join(
                ns.strip().lower() for ns in ns_matches
            )

        # For status, collect all status lines
        status_matches = re.findall(
            r"Domain Status:\s*(.+)", text, re.IGNORECASE
        )
        if status_matches:
            fields["status"] = "; ".join(
                s.strip() for s in status_matches
            )

        return fields

    # ------------------------------------------------------------------
    # RDAP fallback
    # ------------------------------------------------------------------

    async def _query_rdap(
        self, domain: str, limiter: RateLimiter, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Query RDAP (Registration Data Access Protocol) as a fallback."""
        rdap_url = f"{RDAP_BOOTSTRAP}/{domain}"

        try:
            data = await fetch_json(
                rdap_url,
                rate_limiter=limiter,
                rotate_ua=False,
            )
        except Exception as e:
            logger.debug(f"RDAP query failed for {domain}: {e}")
            return

        company_name = self._match_company(domain, ctx)

        # Extract dates
        date_signals: dict[str, str] = {}
        events = data.get("events", [])
        for event in events:
            action = event.get("eventAction", "")
            date = event.get("eventDate", "")
            if action == "registration":
                date_signals["creation_date"] = date
            elif action == "expiration":
                date_signals["expiration_date"] = date
            elif action == "last changed":
                date_signals["updated_date"] = date

        # Extract registrant from RDAP vCard entities
        entities = data.get("entities", [])
        yielded_any = False

        for entity in entities:
            roles = entity.get("roles", [])
            vcard_array = entity.get("vcardArray", [])

            # We care about registrant, admin, and tech contacts
            if not any(r in roles for r in ["registrant", "administrative", "technical"]):
                continue

            name = ""
            email = ""
            org = ""

            # Parse jCard/vCard array: ["vcard", [["version", {}, "text", "4.0"], ...]]
            if len(vcard_array) >= 2 and isinstance(vcard_array[1], list):
                for prop in vcard_array[1]:
                    if not isinstance(prop, list) or len(prop) < 4:
                        continue
                    prop_name = prop[0]
                    prop_value = prop[3]

                    if prop_name == "fn":
                        name = str(prop_value).strip()
                    elif prop_name == "email":
                        email = str(prop_value).strip()
                    elif prop_name == "org":
                        if isinstance(prop_value, list):
                            org = str(prop_value[0]).strip() if prop_value else ""
                        else:
                            org = str(prop_value).strip()

            if not name or self._is_privacy_protected(name, email, org):
                continue

            role_tag = (
                "domain-registrant"
                if "registrant" in roles
                else f"domain-{roles[0]}-contact"
            )

            lead = Lead(
                full_name=name,
                email=email,
                company_name=company_name or org or "",
                company_domain=domain,
                lead_type=LeadType.PERSON,
                source_platforms=["whois_rdap"],
                tags=[role_tag],
            )

            parts = name.split(None, 1)
            if parts:
                lead.first_name = parts[0]
                lead.last_name = parts[1] if len(parts) > 1 else ""

            if org:
                lead.signals["registrant_organization"] = org
            lead.signals["domain"] = domain
            lead.signals.update(date_signals)

            lead.set_scraped_now()
            yield lead
            yielded_any = True

        # If no person-level data, yield domain metadata
        if not yielded_any:
            lead = Lead(
                full_name=company_name or domain,
                company_name=company_name,
                company_domain=domain,
                lead_type=LeadType.COMPANY,
                source_platforms=["whois_rdap"],
                tags=["domain-record"],
            )
            lead.signals["domain"] = domain
            lead.signals.update(date_signals)

            # Extract status from RDAP
            rdap_status = data.get("status", [])
            if rdap_status:
                lead.signals["domain_status"] = "; ".join(rdap_status)

            # Name servers
            nameservers = data.get("nameservers", [])
            if nameservers:
                ns_list = []
                for ns in nameservers:
                    ns_name = ns.get("ldhName", "") or ns.get("unicodeName", "")
                    if ns_name:
                        ns_list.append(ns_name.lower())
                if ns_list:
                    lead.signals["name_servers"] = "; ".join(ns_list)
                    email_provider = self._infer_email_provider(
                        "; ".join(ns_list), ""
                    )
                    if email_provider:
                        lead.signals["email_provider"] = email_provider

            lead.set_scraped_now()
            yield lead

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _is_privacy_protected(name: str, email: str, org: str) -> bool:
        """Detect if WHOIS data is from a privacy/proxy service."""
        privacy_markers = [
            "privacy", "proxy", "redacted", "whoisguard", "contactprivacy",
            "domains by proxy", "whois protect", "withheld", "data protected",
            "not disclosed", "identity protect", "perfect privacy",
            "anonymize", "private registration", "registration private",
            "domainsbyproxy", "contact privacy", "abuse@",
            "whoisprivacy", "privacyprotect", "gdpr", "redacted for privacy",
            "domain protection", "tiered access",
        ]
        combined = f"{name} {email} {org}".lower()
        return any(marker in combined for marker in privacy_markers)

    @staticmethod
    def _match_company(domain: str, ctx: SearchContext) -> str:
        """Match a domain to a company name from context."""
        domain_base = domain.split(".")[0].lower()
        for co in ctx.company_names:
            co_slug = co.lower().replace(" ", "").replace("-", "")
            if co_slug == domain_base or domain_base in co_slug or co_slug in domain_base:
                return co
        return ""

    @staticmethod
    def _infer_email_provider(name_servers: str, registrar: str) -> str:
        """Infer email provider from name servers."""
        combined = f"{name_servers} {registrar}".lower()
        if "google" in combined or "googledomains" in combined:
            return "Google Workspace"
        if "outlook" in combined or "microsoft" in combined or "azure" in combined:
            return "Microsoft 365"
        if "cloudflare" in combined:
            return "Cloudflare"
        if "awsdns" in combined or "amazonaws" in combined:
            return "AWS"
        return ""
