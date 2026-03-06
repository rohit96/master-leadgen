"""BuiltWith free lookup scraper — technology stack and contact data.

Uses Playwright to browse builtwith.com's free domain lookup pages.
Extracts technology stack information (frameworks, analytics, CDN, CMS),
company contact data, social profile links, and related metadata.
"""
from __future__ import annotations

import asyncio
import logging
import re
from typing import AsyncIterator

from leadgen.core.models import Lead, LeadType, SearchContext
from leadgen.net.browser import get_page
from leadgen.net.captcha_detector import detect_captcha
from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy

logger = logging.getLogger(__name__)

BW_BASE = "https://builtwith.com"


class BuiltWithFreeScraper(BaseScraper):

    @property
    def name(self) -> str:
        return "builtwith_free"

    @property
    def category(self) -> ScraperCategory:
        return ScraperCategory.DOMAIN_WEB

    @property
    def strategy(self) -> ScraperStrategy:
        return ScraperStrategy.BROWSER

    @property
    def rate_limit(self) -> tuple[int, float]:
        return (4, 60.0)

    def supports_context(self, ctx: SearchContext) -> bool:
        return bool(ctx.domain_names or ctx.company_names)

    # ------------------------------------------------------------------
    # Main entry
    # ------------------------------------------------------------------

    async def scrape(self, ctx: SearchContext) -> AsyncIterator[Lead]:
        domains = list(ctx.domain_names)

        # Guess domains from company names
        for company in ctx.company_names:
            slug = company.lower().replace(" ", "").replace("-", "")
            for tld in ["com", "io", "co"]:
                candidate = f"{slug}.{tld}"
                if candidate not in domains:
                    domains.append(candidate)

        seen: set[str] = set()
        yielded = 0

        for domain in domains[:20]:
            domain = domain.lower().strip()
            if domain in seen:
                continue
            seen.add(domain)

            if yielded >= ctx.max_leads_per_scraper:
                break

            async for lead in self._scrape_domain(domain, ctx):
                yield lead
                yielded += 1
                if yielded >= ctx.max_leads_per_scraper:
                    break

    # ------------------------------------------------------------------
    # Domain scraper
    # ------------------------------------------------------------------

    async def _scrape_domain(
        self, domain: str, ctx: SearchContext
    ) -> AsyncIterator[Lead]:
        """Scrape BuiltWith free page for a domain."""
        url = f"{BW_BASE}/{domain}"

        try:
            async with get_page() as page:
                await page.goto(url, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(3)

                html = await page.content()
                if detect_captcha(html):
                    logger.warning("BuiltWith CAPTCHA detected")
                    return

                title = await page.title()
                if "not found" in title.lower() or "error" in title.lower():
                    logger.debug(f"BuiltWith: no data for {domain}")
                    return

                # Match company from context
                company_name = self._match_company(domain, ctx)

                # -- Technology stack extraction --
                tech_categories = await self._extract_tech_stack(page)

                # -- Company/contact info extraction --
                company_info = await self._extract_company_info(page, html)

                # -- Social profiles --
                social_urls = await self._extract_social_links(page, html)

                # -- Emails --
                emails = self._extract_emails(html, domain)

                # -- Company-level lead with tech stack --
                company_lead = Lead(
                    full_name=company_name or domain.split(".")[0].title(),
                    company_name=company_name,
                    company_domain=domain,
                    lead_type=LeadType.COMPANY,
                    source_platforms=["builtwith"],
                    tags=["domain-tech-profile"],
                )
                company_lead.add_profile("builtwith", url)

                # Tech stack signals
                all_techs: list[str] = []
                for cat_name, techs in tech_categories.items():
                    if techs:
                        company_lead.signals[f"tech_{cat_name}"] = ", ".join(techs[:10])
                        all_techs.extend(techs[:5])

                if all_techs:
                    company_lead.signals["tech_stack"] = ", ".join(all_techs[:20])
                    company_lead.signals["tech_count"] = str(len(all_techs))

                # Tag by tech type for filtering
                tech_lower = " ".join(all_techs).lower()
                if any(t in tech_lower for t in ["react", "angular", "vue", "next"]):
                    company_lead.tags.append("modern-frontend")
                if any(t in tech_lower for t in ["python", "django", "flask", "fastapi"]):
                    company_lead.tags.append("python-stack")
                if any(t in tech_lower for t in ["node", "express", "nestjs"]):
                    company_lead.tags.append("node-stack")
                if any(t in tech_lower for t in ["aws", "amazon"]):
                    company_lead.tags.append("aws")
                if any(t in tech_lower for t in ["google cloud", "gcp", "firebase"]):
                    company_lead.tags.append("gcp")
                if any(t in tech_lower for t in ["azure", "microsoft"]):
                    company_lead.tags.append("azure")
                if any(t in tech_lower for t in ["shopify", "woocommerce", "magento"]):
                    company_lead.tags.append("ecommerce")
                if any(t in tech_lower for t in ["wordpress", "squarespace", "wix"]):
                    company_lead.tags.append("cms")

                # Company info signals
                for key, value in company_info.items():
                    if value:
                        company_lead.signals[key] = value

                if company_info.get("location"):
                    company_lead.location = company_info["location"]
                if company_info.get("industry"):
                    company_lead.industry = company_info["industry"]
                if company_info.get("description"):
                    company_lead.bio = company_info["description"][:500]

                # Social profiles
                for platform, profile_url in social_urls.items():
                    company_lead.add_profile(platform, profile_url)

                # Email
                if emails:
                    company_lead.email = emails[0]
                    if len(emails) > 1:
                        company_lead.signals["additional_emails"] = "; ".join(emails[1:5])

                company_lead.signals["domain"] = domain
                company_lead.set_scraped_now()
                yield company_lead

                # -- Person-level leads from contact info --
                # Check for contact names in the page
                page_text = await page.inner_text("body")
                async for lead in self._extract_contact_persons(
                    page_text, html, domain, company_name, emails, social_urls, ctx
                ):
                    yield lead

        except Exception as e:
            logger.warning(f"BuiltWith lookup failed for {domain}: {e}")

    # ------------------------------------------------------------------
    # Tech stack extraction
    # ------------------------------------------------------------------

    async def _extract_tech_stack(self, page) -> dict[str, list[str]]:
        """Extract categorized technology stack from BuiltWith page."""
        categories: dict[str, list[str]] = {}

        # BuiltWith organizes techs in card sections with category headings
        tech_sections = await page.query_selector_all(
            ".card, .techItem, [class*='tech-category'], "
            "[class*='categoryGroup'], section"
        )

        for section in tech_sections[:30]:
            try:
                # Category name from heading
                heading_el = await section.query_selector(
                    "h2, h3, h4, .card-title, [class*='category-name']"
                )
                cat_name = "general"
                if heading_el:
                    cat_text = (await heading_el.inner_text()).strip().lower()
                    cat_name = re.sub(r"[^a-z0-9_]", "_", cat_text)[:30]

                # Technology names within section
                tech_els = await section.query_selector_all(
                    ".techItem, [class*='tech-name'], a[class*='tech'], "
                    "li, span[class*='name']"
                )

                techs: list[str] = []
                for el in tech_els[:15]:
                    text = (await el.inner_text()).strip()
                    if text and len(text) < 80 and not text.startswith("http"):
                        # Clean up
                        text = text.split("\n")[0].strip()
                        if text and text not in techs:
                            techs.append(text)

                if techs:
                    if cat_name in categories:
                        categories[cat_name].extend(techs)
                    else:
                        categories[cat_name] = techs

            except Exception:
                continue

        # Fallback: grab all tech-like elements
        if not categories:
            all_tech_els = await page.query_selector_all(
                ".card-body, .techItem, [class*='tech'], [data-tech]"
            )
            techs = []
            for el in all_tech_els[:30]:
                try:
                    text = (await el.inner_text()).strip()
                    if text and len(text) < 100:
                        techs.append(text.split("\n")[0].strip())
                except Exception:
                    continue
            if techs:
                categories["general"] = techs

        return categories

    # ------------------------------------------------------------------
    # Company info extraction
    # ------------------------------------------------------------------

    async def _extract_company_info(
        self, page, html: str
    ) -> dict[str, str]:
        """Extract company metadata from the page."""
        info: dict[str, str] = {}

        # Company description / meta
        desc_el = await page.query_selector(
            'meta[name="description"], [class*="company-desc"], '
            '[class*="site-desc"], [class*="summary"]'
        )
        if desc_el:
            tag_name = await desc_el.evaluate("el => el.tagName")
            if tag_name.lower() == "meta":
                info["description"] = (await desc_el.get_attribute("content") or "")
            else:
                info["description"] = (await desc_el.inner_text()).strip()

        # Contact info section
        contact_el = await page.query_selector(
            "[class*='contact'], [class*='company-info'], "
            "[class*='site-info'], [class*='meta-data']"
        )
        if contact_el:
            contact_text = (await contact_el.inner_text()).strip()

            # Phone
            phone_match = re.search(
                r"(?:Phone|Tel)[:\s]*([+\d\s\-().]{7,20})", contact_text, re.IGNORECASE
            )
            if phone_match:
                info["phone"] = phone_match.group(1).strip()

            # Address / location
            loc_match = re.search(
                r"(?:Address|Location|HQ)[:\s]*([^\n]{5,100})",
                contact_text, re.IGNORECASE,
            )
            if loc_match:
                info["location"] = loc_match.group(1).strip()

        # Quantcast rank or traffic data
        page_text = await page.inner_text("body")
        rank_match = re.search(
            r"(?:Quantcast|Alexa|Rank)[:\s]*#?([\d,]+)", page_text, re.IGNORECASE
        )
        if rank_match:
            info["traffic_rank"] = rank_match.group(1).strip()

        # Vertical / industry
        vertical_el = await page.query_selector(
            "[class*='vertical'], [class*='industry'], [class*='category']"
        )
        if vertical_el:
            info["industry"] = (await vertical_el.inner_text()).strip()[:100]

        return info

    # ------------------------------------------------------------------
    # Social link extraction
    # ------------------------------------------------------------------

    async def _extract_social_links(
        self, page, html: str
    ) -> dict[str, str]:
        """Extract social media profile URLs from the page."""
        social: dict[str, str] = {}

        social_patterns: dict[str, str] = {
            "linkedin": r"https?://(?:www\.)?linkedin\.com/company/[a-zA-Z0-9_-]+",
            "twitter": r"https?://(?:www\.)?(?:twitter\.com|x\.com)/[a-zA-Z0-9_]+",
            "facebook": r"https?://(?:www\.)?facebook\.com/[a-zA-Z0-9._-]+",
            "github": r"https?://(?:www\.)?github\.com/[a-zA-Z0-9_-]+",
            "instagram": r"https?://(?:www\.)?instagram\.com/[a-zA-Z0-9._-]+",
            "youtube": r"https?://(?:www\.)?youtube\.com/(?:c/|channel/|@)[a-zA-Z0-9_-]+",
        }

        for platform, pattern in social_patterns.items():
            match = re.search(pattern, html)
            if match:
                social[platform] = match.group(0)

        return social

    # ------------------------------------------------------------------
    # Email extraction
    # ------------------------------------------------------------------

    @staticmethod
    def _extract_emails(html: str, domain: str) -> list[str]:
        """Extract email addresses from HTML, prioritizing domain-matching ones."""
        email_pattern = re.compile(
            r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}"
        )
        raw_emails = email_pattern.findall(html)

        # Filter out obvious junk
        junk_patterns = ["example.com", "sentry.io", "wixpress", "builtwith",
                         "cloudflare", "google.com", "@2x", "schema.org"]
        filtered: list[str] = []
        domain_matches: list[str] = []

        for email in raw_emails:
            email = email.lower()
            if any(j in email for j in junk_patterns):
                continue
            if len(email) > 80:
                continue
            if domain.split(".")[0] in email:
                if email not in domain_matches:
                    domain_matches.append(email)
            elif email not in filtered:
                filtered.append(email)

        # Domain-matching emails first
        return (domain_matches + filtered)[:10]

    # ------------------------------------------------------------------
    # Contact person extraction
    # ------------------------------------------------------------------

    async def _extract_contact_persons(
        self,
        page_text: str,
        html: str,
        domain: str,
        company_name: str,
        emails: list[str],
        social_urls: dict[str, str],
        ctx: SearchContext,
    ) -> AsyncIterator[Lead]:
        """Extract named contacts from the BuiltWith page."""
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html, "lxml")
        text = soup.get_text(" ", strip=True)

        # Look for person names with roles
        seen_names: set[str] = set()
        patterns = [
            r"([A-Z][a-z]+ [A-Z][a-z]+)\s*[\-\u2013,]\s*((?:Co-?)?Founder|CEO|CTO|COO|CFO|Owner|Director)",
            r"((?:Co-?)?Founder|CEO|CTO|COO|CFO|Owner|Director)\s*[\-\u2013,:]\s*([A-Z][a-z]+ [A-Z][a-z]+)",
        ]

        for pattern in patterns:
            for match in re.finditer(pattern, text):
                groups = match.groups()
                if groups[0][0].isupper() and "Founder" not in groups[0] and "CEO" not in groups[0]:
                    name, role = groups[0], groups[1]
                else:
                    role, name = groups[0], groups[1]

                if name in seen_names or len(name.split()) > 5:
                    continue
                seen_names.add(name)

                lead = Lead(
                    full_name=name,
                    title=role,
                    company_name=company_name,
                    company_domain=domain,
                    source_platforms=["builtwith"],
                    tags=[role.lower().replace(" ", "-").replace("co-", "co")],
                )

                parts = name.split(None, 1)
                lead.first_name = parts[0] if parts else ""
                lead.last_name = parts[1] if len(parts) > 1 else ""

                # Assign first matching email
                if emails:
                    lead.email = emails[0]

                lead.signals["domain"] = domain
                lead.set_scraped_now()
                yield lead

        # LinkedIn person profiles (not company profiles)
        li_person_pattern = re.compile(
            r"https?://(?:www\.)?linkedin\.com/in/([a-zA-Z0-9_-]+)"
        )
        for match in li_person_pattern.finditer(html):
            li_url = match.group(0)
            username = match.group(1)

            lead = Lead(
                company_name=company_name,
                company_domain=domain,
                source_platforms=["builtwith"],
                tags=["contact"],
            )
            lead.add_profile("linkedin", li_url, username)
            lead.signals["domain"] = domain
            lead.set_scraped_now()
            yield lead

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _match_company(domain: str, ctx: SearchContext) -> str:
        """Match a domain to a company name from context."""
        domain_base = domain.split(".")[0].lower()
        for co in ctx.company_names:
            co_slug = co.lower().replace(" ", "").replace("-", "")
            if co_slug == domain_base or domain_base in co_slug or co_slug in domain_base:
                return co
        return domain.split(".")[0].title()
