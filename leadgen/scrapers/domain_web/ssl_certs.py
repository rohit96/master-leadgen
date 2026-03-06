"""SSL certificate transparency log scraper — extracts organization info.

Queries crt.sh (Certificate Transparency Log aggregator) API to find SSL
certificates issued for target domains, then extracts organization names,
subdomain patterns, and certificate metadata. Uses the crt.sh JSON API.
"""
from __future__ import annotations

import logging
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.http_client import fetch_json
from leadgen.net.rate_limiter import RateLimiter
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

CRT_SH_API = "https://crt.sh"

# Certificate authorities to exclude from organization extraction
KNOWN_CAS = {
    "let's encrypt",
    "digicert",
    "digicert inc",
    "comodo",
    "comodo ca",
    "godaddy",
    "go daddy",
    "sectigo",
    "sectigo limited",
    "cloudflare",
    "cloudflare inc",
    "amazon",
    "amazon.com",
    "google trust services",
    "google trust services llc",
    "globalsign",
    "globalsign nv",
    "entrust",
    "entrust inc",
    "thawte",
    "symantec",
    "verisign",
    "geotrust",
    "rapidssl",
    "certum",
    "actalis",
    "buypass",
    "ssl.com",
    "zerossl",
    "isrg",
    "internet security research group",
    "microsoft",
    "microsoft corporation",
    "apple",
    "apple inc",
    "baltimore",
    "usertrust",
}


class SslCertsScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "ssl_certs"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DOMAIN_WEB

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.API

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (5, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.domain_names or ctx.company_names)

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        limiter = RateLimiter(*self.rate_limit)

        # Build domain list from context
        domains = list(ctx.domain_names)
        for company in ctx.company_names:
            slug = re.sub(r"[^a-z0-9]", "", company.lower())
            domains.extend([f"{slug}.com", f"{slug}.io", f"{slug}.co"])

        seen_domains: set[str] = set()

        for domain in domains[:20]:
            domain = domain.strip().lower()
            if domain in seen_domains:
                continue
            seen_domains.add(domain)

            async for lead in self._query_crtsh(domain, ctx, limiter):
                yield lead

    async def _query_crtsh(
        self, domain: str, ctx: SearchContext, limiter: RateLimiter
    ) -> AsyncIterator[Lead]:
        """Query crt.sh for certificates matching the domain."""
        try:
            data = await fetch_json(
                f"{CRT_SH_API}/",
                params={"q": f"%.{domain}", "output": "json"},
                rate_limiter=limiter,
                timeout=30,
            )

            if not data or not isinstance(data, list):
                logger.debug(f"No crt.sh results for {domain}")
                return

            # Process certificate entries
            seen_orgs: set[str] = set()
            seen_subdomains: set[str] = set()
            cert_entries: list[dict] = []

            for entry in data[:200]:
                if not isinstance(entry, dict):
                    continue

                # Extract organization name from issuer
                issuer_name = entry.get("issuer_name", "")
                org_name = self._extract_org_from_dn(issuer_name)

                # Extract common name (domain/subdomain)
                common_name = entry.get("common_name", "")
                name_value = entry.get("name_value", "")

                # Track unique subdomains
                for cert_name in [common_name, name_value]:
                    if cert_name and domain in cert_name:
                        # Handle wildcard and multi-line entries
                        for sub in cert_name.strip().split("\n"):
                            clean = sub.strip().lower().replace("*.", "")
                            if clean and clean != domain:
                                seen_subdomains.add(clean)

                # Collect cert metadata
                cert_entries.append({
                    "id": entry.get("id", ""),
                    "org": org_name,
                    "common_name": common_name,
                    "not_before": entry.get("not_before", ""),
                    "not_after": entry.get("not_after", ""),
                    "serial": entry.get("serial_number", ""),
                })

                # Extract organization from subject/SAN if available
                subject_org = self._extract_org_from_dn(
                    entry.get("name_value", "")
                )
                if subject_org:
                    seen_orgs.add(subject_org)

            # Create a company lead with aggregated cert info
            if not cert_entries:
                return

            lead = Lead(
                company_domain=domain,
                lead_type=LeadType.COMPANY,
                source_platforms=["ssl_certs"],
                tags=["domain-intel"],
            )

            # Match company name from context
            for company in ctx.company_names:
                if company.lower() in domain.lower():
                    lead.company_name = company
                    break
            if not lead.company_name:
                lead.company_name = domain.split(".")[0].title()

            # Store cert intelligence
            lead.signals["ssl_cert_count"] = len(cert_entries)
            lead.signals["ssl_subdomain_count"] = len(seen_subdomains)

            # Store up to 50 subdomains
            sorted_subs = sorted(seen_subdomains)
            if sorted_subs:
                lead.signals["ssl_subdomains"] = sorted_subs[:50]

            if seen_orgs:
                lead.signals["ssl_organizations"] = sorted(seen_orgs)
                # Use org as company name if we only have the domain slug
                if lead.company_name == domain.split(".")[0].title():
                    best_org = sorted(seen_orgs, key=len, reverse=True)[0]
                    if len(best_org) > 2:
                        lead.company_name = best_org

            # Latest cert info
            sorted_certs = sorted(
                cert_entries,
                key=lambda x: x.get("not_before", ""),
                reverse=True,
            )
            latest = sorted_certs[0]
            lead.signals["ssl_latest_cert_date"] = latest.get(
                "not_before", ""
            )
            lead.signals["ssl_latest_cert_expiry"] = latest.get(
                "not_after", ""
            )
            if latest.get("org"):
                lead.signals["ssl_latest_cert_org"] = latest["org"]

            # Infer technology stack from subdomains
            tech_hints = self._infer_tech_from_subdomains(seen_subdomains)
            if tech_hints:
                lead.signals["ssl_inferred_tech"] = tech_hints

            lead.set_scraped_now()
            yield lead

            # Also yield individual org leads if we found multiple
            for org in seen_orgs:
                if org == lead.company_name:
                    continue

                org_lead = Lead(
                    company_name=org,
                    company_domain=domain,
                    lead_type=LeadType.COMPANY,
                    source_platforms=["ssl_certs"],
                    tags=["domain-intel", "cert-org"],
                    bio=(
                        f"Organization found in SSL certificates for {domain}"
                    ),
                )
                org_lead.signals["ssl_parent_domain"] = domain
                org_lead.set_scraped_now()
                yield org_lead

        except Exception as e:
            logger.warning(f"crt.sh query failed for {domain}: {e}")

    @staticmethod
    def _extract_org_from_dn(dn_string: str) -> str:
        """Extract organization name from a Distinguished Name string.

        Looks for the O= field in issuer/subject DN strings and filters
        out well-known certificate authorities.
        """
        if not dn_string:
            return ""

        org_match = re.search(r"O=([^,/\n]+)", dn_string)
        if not org_match:
            return ""

        org = org_match.group(1).strip().strip('"').strip("'")

        # Skip known CAs
        if org.lower() in KNOWN_CAS:
            return ""

        # Skip very short or very long org names
        if len(org) < 2 or len(org) > 100:
            return ""

        return org

    @staticmethod
    def _infer_tech_from_subdomains(subdomains: set[str]) -> list[str]:
        """Infer technology stack from subdomain naming patterns."""
        tech_hints: list[str] = []

        subdomain_tech_map = {
            "api": "API Backend",
            "app": "Web Application",
            "admin": "Admin Panel",
            "dashboard": "Dashboard",
            "docs": "Documentation",
            "blog": "Blog/CMS",
            "cdn": "CDN",
            "mail": "Email Server",
            "smtp": "SMTP Server",
            "imap": "IMAP Server",
            "ftp": "FTP Server",
            "git": "Git Server",
            "ci": "CI/CD",
            "jenkins": "Jenkins",
            "grafana": "Grafana",
            "prometheus": "Prometheus",
            "kibana": "Kibana",
            "elastic": "Elasticsearch",
            "redis": "Redis",
            "postgres": "PostgreSQL",
            "mysql": "MySQL",
            "mongo": "MongoDB",
            "rabbitmq": "RabbitMQ",
            "kafka": "Kafka",
            "k8s": "Kubernetes",
            "staging": "Staging Environment",
            "dev": "Dev Environment",
            "test": "Test Environment",
            "vpn": "VPN",
            "sentry": "Sentry",
            "status": "Status Page",
            "help": "Help Center",
            "support": "Support Portal",
            "jira": "Jira",
            "confluence": "Confluence",
        }

        for subdomain in subdomains:
            # Extract the leftmost subdomain part
            parts = subdomain.split(".")
            if len(parts) >= 3:
                prefix = parts[0].lower()
                if prefix in subdomain_tech_map:
                    hint = subdomain_tech_map[prefix]
                    if hint not in tech_hints:
                        tech_hints.append(hint)

        return tech_hints[:20]
