"""Interactive Q&A wizard — the simple way to run the lead gen engine.

Usage:  leadgen go
        python -m leadgen go

Walks the user through a conversational setup including JD analysis,
must-have/nice-to-have/exclusion criteria, and relevance filtering.
"""
from __future__ import annotations

import asyncio
import csv
import os
import re
import uuid
from collections import Counter
from pathlib import Path

import click
import yaml

from leadgen.config import (
    DEDUP_DB_PATH, OUTPUT_DIR, PROFILES_DIR, get_project_dir, setup_logging,
)
from leadgen.core.models import SearchContext


# ── Helpers ──────────────────────────────────────────────────────────────────

def _ask(prompt: str, default: str = "") -> str:
    """Prompt user with an optional default."""
    if default:
        value = input(f"  {prompt} [{default}]: ").strip()
        return value or default
    value = input(f"  {prompt}: ").strip()
    return value


def _ask_yes_no(prompt: str, default: bool = True) -> bool:
    hint = "Y/n" if default else "y/N"
    value = input(f"  {prompt} ({hint}): ").strip().lower()
    if not value:
        return default
    return value in ("y", "yes")


def _ask_choice(prompt: str, choices: list[str], default: str = "") -> str:
    click.echo(f"  {prompt}")
    for i, c in enumerate(choices, 1):
        marker = " *" if c == default else ""
        click.echo(f"    {i}) {c}{marker}")
    while True:
        raw = input(f"  Enter number [{'1' if not default else choices.index(default) + 1}]: ").strip()
        if not raw:
            return default or choices[0]
        try:
            idx = int(raw) - 1
            if 0 <= idx < len(choices):
                return choices[idx]
        except ValueError:
            for c in choices:
                if raw.lower() == c.lower():
                    return c
        click.echo(f"    Please enter a number between 1 and {len(choices)}")


def _ask_multi_choice(prompt: str, choices: list[str], defaults: list[str] | None = None) -> list[str]:
    """Let user pick multiple options by number (comma-separated) or 'all'."""
    click.echo(f"  {prompt}")
    for i, c in enumerate(choices, 1):
        marker = " *" if defaults and c in defaults else ""
        click.echo(f"    {i}) {c}{marker}")
    click.echo(f"    a) All")

    raw = input("  Enter numbers (comma-separated) or 'a' for all: ").strip()
    if not raw:
        return defaults or choices
    if raw.lower() in ("a", "all"):
        return choices

    selected = []
    for part in raw.split(","):
        part = part.strip()
        try:
            idx = int(part) - 1
            if 0 <= idx < len(choices):
                selected.append(choices[idx])
        except ValueError:
            pass
    return selected or (defaults or choices)


def _ask_list(prompt: str, hint: str = "comma-separated") -> list[str]:
    """Ask for a list of items."""
    raw = input(f"  {prompt} ({hint}): ").strip()
    if not raw:
        return []
    return [item.strip() for item in raw.split(",") if item.strip()]


def _ask_file_or_list(prompt: str) -> tuple[list[str], str]:
    """Ask for items as a list OR a file path. Returns (items, filepath)."""
    click.echo(f"  {prompt}")
    click.echo(f"    Enter comma-separated values, OR a .csv file path")
    raw = input("  > ").strip()
    if not raw:
        return [], ""
    if raw.endswith(".csv") and os.path.isfile(raw):
        return [], raw
    return [item.strip() for item in raw.split(",") if item.strip()], ""


def _ask_multiline(prompt: str) -> str:
    """Ask for multi-line input (paste a JD). End with empty line."""
    click.echo(f"  {prompt}")
    click.echo(f"    (Paste your text, then press Enter twice to finish)")
    lines = []
    empty_count = 0
    while True:
        line = input()
        if not line.strip():
            empty_count += 1
            if empty_count >= 2:
                break
            lines.append("")
        else:
            empty_count = 0
            lines.append(line)
    return "\n".join(lines).strip()


def _load_companies_from_file(filepath: str) -> list[str]:
    """Load company names from a CSV file."""
    companies = []
    with open(filepath, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            name = (
                row.get("company_name")
                or row.get("company")
                or row.get("Company")
                or row.get("name")
                or row.get("Name")
                or ""
            ).strip()
            if name:
                companies.append(name)
    return companies


# ── JD Analyzer ──────────────────────────────────────────────────────────────

def analyze_jd(jd_text: str) -> dict:
    """Parse a job description to extract searchable criteria.

    Returns a dict with:
      - must_have_skills: Skills/tools explicitly required
      - must_have_experience: Experience requirements
      - nice_to_have_skills: Preferred but not required
      - target_roles: Job titles / roles mentioned
      - locations: Geographic requirements
      - search_keywords: Keywords to search platforms with
      - exclude_keywords: Terms that indicate irrelevant leads
      - scoring_rules: Keyword -> weight mapping for relevance scoring
    """
    text = jd_text.lower()

    # Extract skills/tools mentioned — use word-boundary matching to avoid false positives
    skill_patterns = [
        "quickbooks", "qbo", "xero", "sage", "freshbooks", "wave accounting",
        "microsoft excel", "excel", "google sheets", "sql", "tableau", "power bi",
        "sap", "oracle", "netsuite", "myob", "zoho books",
        "python", "vba", "macros",
    ]
    found_skills = []
    for s in skill_patterns:
        # Use word boundary matching to avoid "r" matching everywhere
        if re.search(r'\b' + re.escape(s) + r'\b', text):
            found_skills.append(s)

    # Extract role/title keywords
    role_patterns = [
        "cpa", "certified public accountant", "accountant", "bookkeeper",
        "auditor", "auditing", "financial analyst", "controller", "cfo",
        "tax preparer", "tax specialist", "payroll specialist",
        "fp&a", "financial planning", "accounts payable", "accounts receivable",
        "budget analyst", "compliance officer", "forensic accountant",
        "corporate finance", "financial consulting",
    ]
    found_roles = []
    for r in role_patterns:
        if re.search(r'\b' + re.escape(r) + r'\b', text):
            found_roles.append(r)

    # Extract experience requirements
    exp_match = re.search(r"(\d+)\+?\s*years?\s*(?:of\s+)?experience", text)
    min_years = int(exp_match.group(1)) if exp_match else 0

    # Extract domain/industry context
    domain_patterns = [
        "accounting", "finance", "audit", "bookkeeping", "tax",
        "compliance", "financial reporting", "reconciliation",
        "payroll", "invoicing", "budgeting", "forecasting",
        "small business", "smb", "e-commerce", "real estate",
    ]
    found_domains = []
    for d in domain_patterns:
        if re.search(r'\b' + re.escape(d) + r'\b', text):
            found_domains.append(d)

    # Build scoring rules — weight by importance
    scoring_rules = {}
    # Must-have skills get highest weight
    for skill in found_skills:
        scoring_rules[skill] = 5
    # Role titles
    for role in found_roles:
        if role in ("cpa", "certified public accountant"):
            scoring_rules[role] = 5
        elif role in ("auditor", "auditing", "financial analyst", "fp&a",
                       "controller", "cfo", "corporate finance", "financial consulting"):
            scoring_rules[role] = 4
        elif role in ("accountant", "bookkeeper"):
            scoring_rules[role] = 3
        else:
            scoring_rules[role] = 2
    # Domain context
    for domain in found_domains:
        if domain not in scoring_rules:
            scoring_rules[domain] = 2

    # Extract location requirements — careful with short words like "us", "uk"
    location_patterns = {
        "philippines": "Philippines",
        "india": "India",
        "united states": "United States",
        "united kingdom": "United Kingdom",
        "remote": "Remote",
        "worldwide": "Worldwide",
        "global": "Global",
        "canada": "Canada",
        "australia": "Australia",
        "latin america": "Latin America",
    }
    found_locations = []
    for pattern, label in location_patterns.items():
        if re.search(r'\b' + re.escape(pattern) + r'\b', text):
            found_locations.append(label)

    return {
        "must_have_skills": found_skills,
        "must_have_experience_years": min_years,
        "target_roles": found_roles,
        "domains": found_domains,
        "locations": found_locations,
        "search_keywords": list(set(found_skills + found_roles[:3])),
        "scoring_rules": scoring_rules,
    }


# ── Preset profiles ──────────────────────────────────────────────────────────

PRESETS = {
    "Dead Startup Founders": "dead_startup_founders",
    "SaaS Decision Makers": "saas_decision_makers",
    "Developer / Engineer Hiring": "developer_hiring",
    "JD-Based Search (paste a job description)": None,
    "Custom Search": None,
}

# Categories with human-readable names
CATEGORY_LABELS = {
    "search_engines": "Search Engines (Google/Bing dorking)",
    "professional": "Professional (LinkedIn discovery)",
    "startup_vc": "Startup/VC (Crunchbase, PH, Failory, etc.)",
    "developer": "Developer (GitHub, GitLab, StackOverflow, etc.)",
    "package_registries": "Package Registries (npm, PyPI, etc.)",
    "social": "Social (Twitter/X, Reddit, Mastodon, etc.)",
    "business": "Business (SEC, OpenCorporates, etc.)",
    "b2b_directories": "B2B Directories (Apollo, G2, Clutch, etc.)",
    "job_boards": "Job Boards (HN, RemoteOK, OnlineJobs.ph, etc.)",
    "news_media": "News & Media (TechCrunch, HN, etc.)",
    "email_discovery": "Email Discovery (Hunter, SMTP verify, etc.)",
    "domain_web": "Domain/Web (WHOIS, Wayback, DNS, etc.)",
    "creative": "Creative (Dribbble, Behance, etc.)",
    "freelance": "Freelance (Upwork, Guru, Toptal, etc.)",
    "academic": "Academic (Scholar, ORCID, etc.)",
    "crypto_web3": "Crypto/Web3 (CoinGecko, DeFi Llama, etc.)",
    "events": "Events (Meetup, Eventbrite, etc.)",
    "review_sites": "Review Sites (G2, Trustpilot, etc.)",
    "aggregators": "Aggregators (Clearbit, Gravatar, etc.)",
    "government": "Government (Patents, Trademarks, etc.)",
    "healthcare": "Healthcare (NPI, Healthgrades)",
    "real_estate": "Real Estate (Zillow, Realtor agents)",
}


# ── Main wizard ──────────────────────────────────────────────────────────────

def run_wizard():
    """Interactive Q&A to configure and run a lead search."""
    setup_logging(False)

    click.echo()
    click.echo("=" * 60)
    click.echo("   MASTER LEAD GEN ENGINE — Interactive Setup")
    click.echo("=" * 60)
    click.echo()

    # ── Step 1: Goal ─────────────────────────────────────────────
    click.echo("STEP 1: What are you looking for?")
    click.echo()
    preset_name = _ask_choice(
        "Choose a preset or build a custom search:",
        list(PRESETS.keys()),
        default="JD-Based Search (paste a job description)",
    )
    preset_file = PRESETS[preset_name]
    click.echo()

    jd_analysis = None
    jd_text = ""
    scoring_rubric = None

    # ── JD-Based Search: analyze the job description ─────────────
    if preset_name == "JD-Based Search (paste a job description)":
        click.echo("STEP 1b: Paste the job description below.")
        click.echo()
        jd_text = _ask_multiline("Job Description:")

        if jd_text:
            jd_analysis = analyze_jd(jd_text)
            click.echo()
            click.echo("  --- JD Analysis ---")
            click.echo(f"  Skills detected:      {', '.join(jd_analysis['must_have_skills']) or '(none)'}")
            click.echo(f"  Target roles:         {', '.join(jd_analysis['target_roles']) or '(none)'}")
            click.echo(f"  Domains:              {', '.join(jd_analysis['domains']) or '(none)'}")
            click.echo(f"  Locations:            {', '.join(jd_analysis['locations']) or '(any)'}")
            click.echo(f"  Min experience:       {jd_analysis['must_have_experience_years']}+ years")
            click.echo(f"  Search keywords:      {', '.join(jd_analysis['search_keywords'])}")
            click.echo()

            # ── Step 1c: Confirm and refine must-haves ───────────
            click.echo("STEP 1c: Refine search criteria")
            click.echo()

            # Must-have skills
            if jd_analysis["must_have_skills"]:
                click.echo(f"  Must-have skills (lead MUST have ALL of these):")
                for s in jd_analysis["must_have_skills"]:
                    click.echo(f"    - {s}")
                if not _ask_yes_no("Correct?", default=True):
                    must_have = _ask_list("Enter must-have skills", "comma-separated")
                    jd_analysis["must_have_skills"] = must_have
                click.echo()

            # Nice-to-have (additional search keywords)
            click.echo("  Nice-to-have skills (will boost score but not required):")
            nice_to_have = _ask_list(
                "Additional nice-to-have keywords",
                hint="e.g. xero, financial reporting, compliance",
            )
            if nice_to_have:
                for kw in nice_to_have:
                    if kw.lower() not in jd_analysis["scoring_rules"]:
                        jd_analysis["scoring_rules"][kw.lower()] = 2
            click.echo()

            # Exclusions
            click.echo("  Exclusion keywords (leads with these will be filtered OUT):")
            exclusions = _ask_list(
                "Keywords to exclude",
                hint="e.g. virtual assistant, data entry, customer service",
            )
            jd_analysis["exclude_keywords"] = [e.lower() for e in exclusions]
            click.echo()

            # Location confirmation
            if jd_analysis["locations"]:
                click.echo(f"  Locations detected: {', '.join(jd_analysis['locations'])}")
                if not _ask_yes_no("Correct?", default=True):
                    jd_analysis["locations"] = _ask_list("Enter locations")
            else:
                locs = _ask_list("Filter by location?", hint="e.g. Philippines, India")
                jd_analysis["locations"] = locs
            click.echo()

            # Build scoring rubric from JD analysis
            scoring_rubric = jd_analysis["scoring_rules"]

            # Set profile data from JD
            profile_data = {
                "target_roles": jd_analysis["target_roles"],
                "keywords": jd_analysis["search_keywords"],
                "scoring": scoring_rubric,
            }

            click.echo("  --- Final Search Configuration ---")
            click.echo(f"  Must-have:    {', '.join(jd_analysis['must_have_skills'])}")
            click.echo(f"  Roles:        {', '.join(jd_analysis['target_roles'])}")
            click.echo(f"  Keywords:     {', '.join(jd_analysis['search_keywords'])}")
            click.echo(f"  Locations:    {', '.join(jd_analysis['locations']) or 'Any'}")
            click.echo(f"  Exclude:      {', '.join(jd_analysis.get('exclude_keywords', [])) or 'None'}")
            click.echo(f"  Scoring keys: {len(scoring_rubric)} rules")
            click.echo()

        else:
            click.echo("  No JD provided, falling back to custom search.")
            profile_data = {}

    elif preset_file:
        profile_path = PROFILES_DIR / f"{preset_file}.yaml"
        if profile_path.exists():
            profile_data = yaml.safe_load(profile_path.read_text())
            scoring_rubric = profile_data.get("scoring")
            click.echo(f"  Loaded preset: {preset_name}")
            click.echo(f"  Target roles: {', '.join(profile_data.get('target_roles', []))}")
            click.echo(f"  Categories: {', '.join(profile_data.get('enabled_categories', ['all']))}")
            click.echo()
        else:
            click.echo(f"  Preset file not found, starting custom search.")
            profile_data = {}
    else:
        profile_data = {}

    # ── Step 2: Companies / Targets ──────────────────────────────
    click.echo("STEP 2: Which companies or targets?")
    click.echo()

    companies, companies_file = _ask_file_or_list(
        "Enter company names to search for:"
    )

    if companies_file:
        file_companies = _load_companies_from_file(companies_file)
        companies.extend(file_companies)
        click.echo(f"  Loaded {len(file_companies)} companies from {companies_file}")

    domains = _ask_list(
        "Company domains (optional, for email discovery)",
        hint="e.g. acme.com, initech.io",
    )
    click.echo()

    # ── Step 3: Roles (if not from JD or preset) ────────────────
    roles = profile_data.get("target_roles", [])
    if not roles:
        click.echo("STEP 3: What roles are you targeting?")
        click.echo()
        roles = _ask_list(
            "Target roles",
            hint="e.g. founder, ceo, cto, engineer",
        )
        if not roles:
            roles = ["founder", "ceo", "cto"]
            click.echo(f"  Using defaults: {', '.join(roles)}")
        click.echo()

    # ── Step 4: Keywords ─────────────────────────────────────────
    keywords = profile_data.get("keywords", [])
    if not keywords:
        click.echo("STEP 4: Any extra search keywords? (optional)")
        click.echo()
        keywords = _ask_list(
            "Keywords",
            hint="e.g. shutdown, acquired, AI startup",
        )
        click.echo()

    # ── Step 5: Locations ────────────────────────────────────────
    locations = []
    if jd_analysis and jd_analysis.get("locations"):
        locations = jd_analysis["locations"]
    else:
        click.echo("STEP 5: Filter by location? (optional)")
        click.echo()
        locations = _ask_list(
            "Locations",
            hint="e.g. San Francisco, London, remote",
        )
        click.echo()

    # ── Step 6: Categories ───────────────────────────────────────
    click.echo("STEP 6: Which data sources to use?")
    click.echo()

    from leadgen.scrapers.registry import ScraperRegistry
    registry = ScraperRegistry()
    registry.discover()

    cat_counts: Counter = Counter()
    for s in registry.get_available():
        cat_counts[s.category.value] += 1

    available_cats = [
        cat for cat in CATEGORY_LABELS
        if cat_counts.get(cat, 0) > 0
    ]
    cat_labels = [
        f"{CATEGORY_LABELS.get(c, c)} [{cat_counts[c]} scrapers]"
        for c in available_cats
    ]

    default_cats = profile_data.get("enabled_categories", [])
    if not default_cats:
        default_cats = available_cats

    use_all = _ask_yes_no("Use ALL available data sources?", default=True)
    if use_all:
        selected_cats = available_cats
    else:
        selected_labels = _ask_multi_choice(
            "Select categories:",
            cat_labels,
            defaults=[
                f"{CATEGORY_LABELS.get(c, c)} [{cat_counts[c]} scrapers]"
                for c in default_cats if c in available_cats
            ],
        )
        selected_cats = [
            available_cats[cat_labels.index(label)]
            for label in selected_labels
            if label in cat_labels
        ]
    click.echo()

    total_scrapers = sum(cat_counts[c] for c in selected_cats)
    click.echo(f"  Selected {len(selected_cats)} categories ({total_scrapers} scrapers)")
    click.echo()

    # ── Step 7: Limits ───────────────────────────────────────────
    click.echo("STEP 7: Search limits")
    click.echo()
    max_per_scraper = int(_ask("Max leads per scraper", default="500"))
    max_total = int(_ask("Max total leads", default="5000"))
    concurrency = int(_ask("Max concurrent scrapers", default="3"))
    click.echo()

    # ── Step 8: Output ───────────────────────────────────────────
    click.echo("STEP 8: Output")
    click.echo()
    fmt = _ask_choice("Output format:", ["csv", "excel", "json"], default="csv")

    # Auto-generate project folder name
    if jd_analysis and jd_analysis.get("search_keywords"):
        auto_name = "-".join(jd_analysis["search_keywords"][:3])
        if jd_analysis.get("locations"):
            auto_name += "-" + jd_analysis["locations"][0].replace(" ", "-")
    else:
        auto_name = "custom-search"

    project_name = _ask("Project name (for folder)", default=auto_name)
    click.echo()

    # ── Step 9: Relevance filter confirmation ─────────────────────
    if jd_analysis and jd_analysis.get("must_have_skills"):
        click.echo("STEP 9: Relevance filtering")
        click.echo()
        click.echo("  After scraping, leads will be filtered and segmented:")
        click.echo(f"    Segment A: Has ALL must-have skills + strong role match")
        click.echo(f"    Segment B: Has must-have skills + partial role match")
        click.echo(f"    Segment C: Has must-have skills only")
        click.echo(f"    Segment D: Missing must-have skills (will be deprioritized)")
        if jd_analysis.get("exclude_keywords"):
            click.echo(f"    EXCLUDED:  Leads matching: {', '.join(jd_analysis['exclude_keywords'])}")
        click.echo()
        filter_mode = _ask_choice(
            "What to include in output?",
            [
                "A+B+C only (must-have skills required)",
                "A+B+C+D (all leads, segmented)",
                "A+B only (highest relevance)",
            ],
            default="A+B+C only (must-have skills required)",
        )
        click.echo()
    else:
        filter_mode = "A+B+C+D (all leads, segmented)"

    # ── Step 10: Confirm ──────────────────────────────────────────
    click.echo("=" * 60)
    click.echo("   SEARCH SUMMARY")
    click.echo("=" * 60)
    click.echo()
    if companies:
        click.echo(f"  Companies:    {', '.join(companies[:5])}" + (f" (+{len(companies)-5} more)" if len(companies) > 5 else ""))
    else:
        click.echo(f"  Companies:    (none)")
    click.echo(f"  Domains:      {', '.join(domains[:5])}" if domains else "  Domains:      (none)")
    click.echo(f"  Roles:        {', '.join(roles)}" if roles else "  Roles:        (any)")
    click.echo(f"  Keywords:     {', '.join(keywords)}" if keywords else "  Keywords:     (none)")
    click.echo(f"  Locations:    {', '.join(locations)}" if locations else "  Locations:    (any)")
    if jd_analysis:
        click.echo(f"  Must-have:    {', '.join(jd_analysis['must_have_skills'])}")
        if jd_analysis.get("exclude_keywords"):
            click.echo(f"  Exclude:      {', '.join(jd_analysis['exclude_keywords'])}")
        click.echo(f"  Filter:       {filter_mode}")
    click.echo(f"  Categories:   {len(selected_cats)} ({total_scrapers} scrapers)")
    click.echo(f"  Max/scraper:  {max_per_scraper}")
    click.echo(f"  Max total:    {max_total}")
    click.echo(f"  Concurrency:  {concurrency}")
    click.echo(f"  Project:      {project_name}")
    click.echo(f"  Output:       {fmt}")
    click.echo()

    if not _ask_yes_no("Start the search?", default=True):
        click.echo("  Cancelled.")
        return

    # ── Build context and run ────────────────────────────────────
    run_id = uuid.uuid4().hex[:8]
    profile_name = profile_data.get("name", project_name) if profile_data else project_name

    ctx = SearchContext(
        search_type=profile_data.get("search_type", "person"),
        target_roles=roles,
        target_industries=profile_data.get("target_industries", []),
        keywords=keywords,
        company_names=companies,
        domain_names=domains,
        locations=locations,
        max_leads_per_scraper=max_per_scraper,
        max_total_leads=max_total,
        enabled_categories=selected_cats,
        enabled_scrapers=profile_data.get("enabled_scrapers", []),
        disabled_scrapers=profile_data.get("disabled_scrapers", []),
        scraper_overrides=profile_data.get("scraper_overrides", {}),
        extra=profile_data.get("extra", {}),
        run_id=run_id,
        profile_name=profile_name,
    )

    project_dir = get_project_dir(project_name)
    output_path = str(project_dir / f"{profile_name}_{run_id}.{fmt}")

    click.echo()
    click.echo(f"  Run ID: {run_id}")
    click.echo(f"  Project folder: {project_dir}")
    click.echo(f"  Starting search...")
    click.echo()

    asyncio.run(_run_search(
        ctx, registry, scoring_rubric, fmt, output_path, concurrency,
        jd_analysis=jd_analysis,
        filter_mode=filter_mode,
    ))


# ── Lead relevance segmentation ──────────────────────────────────────────────

def _segment_lead(lead_dict: dict, jd_analysis: dict | None) -> str:
    """Assign a segment label to a lead based on JD criteria.

    Segments:
      A_excellent:  Has ALL must-have skills + strong role match (score 10+)
      B_strong:     Has ALL must-have skills + some role match (score 6+)
      C_moderate:   Has ALL must-have skills (any score)
      D_partial:    Has SOME must-have skills
      E_no_match:   Missing must-have skills
      EXCLUDED:     Matches exclusion keywords
    """
    if not jd_analysis:
        return "unsegmented"

    text = f"{lead_dict.get('title', '')} {lead_dict.get('skills', '')} {lead_dict.get('bio', '')}".lower()

    # Check exclusions first
    for excl in jd_analysis.get("exclude_keywords", []):
        if excl in text:
            return "EXCLUDED"

    # Check must-have skills
    must_haves = jd_analysis.get("must_have_skills", [])
    has_all_must_have = all(mh in text for mh in must_haves) if must_haves else True
    has_some_must_have = any(mh in text for mh in must_haves) if must_haves else True

    # Check role match
    roles = jd_analysis.get("target_roles", [])
    role_matches = sum(1 for r in roles if r in text)
    strong_role = role_matches >= 2
    some_role = role_matches >= 1

    # Score from scoring rules
    score = 0
    for kw, weight in jd_analysis.get("scoring_rules", {}).items():
        if kw in text:
            score += weight

    if has_all_must_have and strong_role and score >= 10:
        return "A_excellent"
    elif has_all_must_have and some_role and score >= 6:
        return "B_strong"
    elif has_all_must_have:
        return "C_moderate"
    elif has_some_must_have:
        return "D_partial"
    else:
        return "E_no_match"


async def _run_search(
    ctx: SearchContext,
    registry,
    scoring_rubric,
    fmt: str,
    output_path: str,
    concurrency: int,
    jd_analysis: dict | None = None,
    filter_mode: str = "A+B+C+D (all leads, segmented)",
):
    """Execute the actual search after wizard setup."""
    from leadgen.core.dedup import DeduplicationEngine
    from leadgen.core.lead_store import LeadStore
    from leadgen.core.scorer import score_leads
    from leadgen.core.exporter import export_csv, export_excel, export_json
    from leadgen.core.scheduler import run_all_scrapers

    dedup = DeduplicationEngine(DEDUP_DB_PATH)
    store = LeadStore(dedup)

    scrapers = registry.get_for_context(ctx)
    click.echo(f"  Active scrapers: {len(scrapers)}")

    if not scrapers:
        click.echo("  No applicable scrapers found. Check your API keys or categories.")
        dedup.close()
        return

    for s in scrapers:
        click.echo(f"    - {s.name} ({s.category.value})")
    click.echo()

    # Run scrapers
    stats = await run_all_scrapers(scrapers, ctx, store, max_concurrency=concurrency)

    # Score leads
    leads = store.get_all()
    if scoring_rubric:
        leads = score_leads(leads, scoring_rubric)
    else:
        leads = score_leads(leads)

    # Segment and filter leads based on JD analysis
    if jd_analysis:
        click.echo("  Segmenting leads by JD relevance...")

        segmented_leads = []
        segment_counts: Counter = Counter()

        for lead in leads:
            lead_dict = lead.to_flat_dict()
            segment = _segment_lead(lead_dict, jd_analysis)
            lead.tags.append(f"segment:{segment}")
            segment_counts[segment] += 1

            # Apply filter
            if filter_mode.startswith("A+B only"):
                if segment in ("A_excellent", "B_strong"):
                    segmented_leads.append(lead)
            elif filter_mode.startswith("A+B+C only"):
                if segment in ("A_excellent", "B_strong", "C_moderate"):
                    segmented_leads.append(lead)
            else:
                if segment != "EXCLUDED":
                    segmented_leads.append(lead)

        # Print segment breakdown
        click.echo()
        click.echo("  Segment breakdown:")
        for seg in ["A_excellent", "B_strong", "C_moderate", "D_partial", "E_no_match", "EXCLUDED"]:
            count = segment_counts.get(seg, 0)
            included = ""
            if filter_mode.startswith("A+B only") and seg in ("A_excellent", "B_strong"):
                included = " [INCLUDED]"
            elif filter_mode.startswith("A+B+C only") and seg in ("A_excellent", "B_strong", "C_moderate"):
                included = " [INCLUDED]"
            elif filter_mode.startswith("A+B+C+D") and seg != "EXCLUDED":
                included = " [INCLUDED]"
            elif seg == "EXCLUDED":
                included = " [REMOVED]"
            click.echo(f"    {seg}: {count}{included}")
        click.echo()
        click.echo(f"  Output leads: {len(segmented_leads)} (from {len(leads)} total scraped)")

        leads = segmented_leads

    # Export
    out_path = Path(output_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if fmt == "csv":
        export_csv(leads, out_path)
    elif fmt == "excel":
        export_excel(leads, out_path)
    elif fmt == "json":
        export_json(leads, out_path)

    # Summary
    click.echo()
    click.echo("=" * 60)
    click.echo("   RESULTS")
    click.echo("=" * 60)
    click.echo()
    click.echo(f"  Total leads:  {len(leads)}")
    click.echo(f"  New:          {store.stats['new']}")
    click.echo(f"  Merged:       {store.stats['merged']}")
    click.echo(f"  Skipped:      {store.stats['skipped']}")
    click.echo(f"  Output:       {out_path}")
    click.echo()

    if leads:
        click.echo("  Top 5 leads by score:")
        for i, lead in enumerate(leads[:5], 1):
            name = lead.full_name or lead.company_name or "(unknown)"
            email_flag = " [email]" if lead.email else ""
            li_flag = " [LinkedIn]" if lead.get_profile("linkedin") else ""
            segment_tag = next((t for t in lead.tags if t.startswith("segment:")), "")
            click.echo(
                f"    {i}. {name} — {lead.title or 'N/A'} @ {lead.company_name or 'N/A'}"
                f"  (score: {lead.score}){email_flag}{li_flag}"
                f"  [{segment_tag}]"
            )
        click.echo()

    # Per-scraper stats
    click.echo("  Scraper breakdown:")
    for s in sorted(stats, key=lambda x: x.get("new", 0), reverse=True):
        if s.get("new", 0) > 0 or s.get("errors", 0) > 0:
            click.echo(
                f"    {s['name']:<30} {s.get('new', 0):>4} new  "
                f"{s.get('errors', 0):>2} errors  {s.get('duration', 0):>5.1f}s"
            )

    dedup.close()
    click.echo()
    click.echo("  Done! Open the output file to review your leads.")
    click.echo()
