"""Interactive Q&A wizard — the simple way to run the lead gen engine.

Usage:  leadgen go
        python -m leadgen go

Walks the user through a conversational setup, then runs the search.
"""
from __future__ import annotations

import asyncio
import csv
import os
import uuid
from collections import Counter
from pathlib import Path

import click
import yaml

from leadgen.config import (
    DEDUP_DB_PATH, OUTPUT_DIR, PROFILES_DIR, setup_logging,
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
            # Accept text match too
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


# ── Preset profiles ──────────────────────────────────────────────────────────

PRESETS = {
    "Dead Startup Founders": "dead_startup_founders",
    "SaaS Decision Makers": "saas_decision_makers",
    "Developer / Engineer Hiring": "developer_hiring",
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
    "job_boards": "Job Boards (HN, RemoteOK, etc.)",
    "news_media": "News & Media (TechCrunch, HN, etc.)",
    "email_discovery": "Email Discovery (Hunter, SMTP verify, etc.)",
    "domain_web": "Domain/Web (WHOIS, Wayback, DNS, etc.)",
    "creative": "Creative (Dribbble, Behance, etc.)",
    "freelance": "Freelance (Upwork, Toptal, etc.)",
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
        default="Dead Startup Founders",
    )
    preset_file = PRESETS[preset_name]
    click.echo()

    # Load preset or start fresh
    if preset_file:
        profile_path = PROFILES_DIR / f"{preset_file}.yaml"
        if profile_path.exists():
            profile_data = yaml.safe_load(profile_path.read_text())
            click.echo(f"  Loaded preset: {preset_name}")
            click.echo(f"  Target roles: {', '.join(profile_data.get('target_roles', []))}")
            click.echo(f"  Categories: {', '.join(profile_data.get('enabled_categories', ['all']))}")
            click.echo()
        else:
            click.echo(f"  Preset file not found, starting custom search.")
            profile_data = {}
            preset_file = None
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

    # ── Step 3: Roles (if not preset) ────────────────────────────
    if not preset_file:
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
    else:
        roles = profile_data.get("target_roles", [])

    # ── Step 4: Keywords ─────────────────────────────────────────
    click.echo("STEP 4: Any extra search keywords? (optional)")
    click.echo()
    keywords = _ask_list(
        "Keywords",
        hint="e.g. shutdown, acquired, AI startup",
    )
    if not keywords and profile_data.get("keywords"):
        keywords = profile_data["keywords"]
        click.echo(f"  Using preset keywords: {', '.join(keywords)}")
    click.echo()

    # ── Step 5: Locations ────────────────────────────────────────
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

    # Discover what's actually available
    from leadgen.scrapers.registry import ScraperRegistry
    registry = ScraperRegistry()
    registry.discover()

    # Count available scrapers per category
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
        # Smart defaults based on what we're searching for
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
    output_path = _ask("Output file path (leave empty for auto)", default="")
    click.echo()

    # ── Step 9: Confirm ──────────────────────────────────────────
    click.echo("=" * 60)
    click.echo("   SEARCH SUMMARY")
    click.echo("=" * 60)
    click.echo()
    click.echo(f"  Companies:    {', '.join(companies[:5])}" + (f" (+{len(companies)-5} more)" if len(companies) > 5 else "") if companies else "  Companies:    (none)")
    click.echo(f"  Domains:      {', '.join(domains[:5])}" if domains else "  Domains:      (none)")
    click.echo(f"  Roles:        {', '.join(roles)}" if roles else "  Roles:        (any)")
    click.echo(f"  Keywords:     {', '.join(keywords)}" if keywords else "  Keywords:     (none)")
    click.echo(f"  Locations:    {', '.join(locations)}" if locations else "  Locations:    (any)")
    click.echo(f"  Categories:   {len(selected_cats)} ({total_scrapers} scrapers)")
    click.echo(f"  Max/scraper:  {max_per_scraper}")
    click.echo(f"  Max total:    {max_total}")
    click.echo(f"  Concurrency:  {concurrency}")
    click.echo(f"  Output:       {fmt}" + (f" -> {output_path}" if output_path else " (auto)"))
    click.echo()

    if not _ask_yes_no("Start the search?", default=True):
        click.echo("  Cancelled.")
        return

    # ── Build context and run ────────────────────────────────────
    run_id = uuid.uuid4().hex[:8]

    profile_name = preset_file or "custom"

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

    scoring_rubric = profile_data.get("scoring")

    if not output_path:
        output_path = str(OUTPUT_DIR / f"{profile_name}_{run_id}.{fmt}")

    click.echo()
    click.echo(f"  Run ID: {run_id}")
    click.echo(f"  Starting search...")
    click.echo()

    asyncio.run(_run_search(ctx, registry, scoring_rubric, fmt, output_path, concurrency))


async def _run_search(
    ctx: SearchContext,
    registry,
    scoring_rubric,
    fmt: str,
    output_path: str,
    concurrency: int,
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

    # Print active scrapers
    for s in scrapers:
        click.echo(f"    - {s.name} ({s.category.value})")
    click.echo()

    # Run
    stats = await run_all_scrapers(scrapers, ctx, store, max_concurrency=concurrency)

    # Score
    leads = store.get_all()
    if scoring_rubric:
        leads = score_leads(leads, scoring_rubric)
    else:
        leads = score_leads(leads)

    # Export
    out_path = Path(output_path)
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
        # Top 5 leads preview
        click.echo("  Top 5 leads by score:")
        for i, lead in enumerate(leads[:5], 1):
            name = lead.full_name or lead.company_name or "(unknown)"
            email_flag = " [email]" if lead.email else ""
            li_flag = " [LinkedIn]" if lead.get_profile("linkedin") else ""
            click.echo(
                f"    {i}. {name} — {lead.title or 'N/A'} @ {lead.company_name or 'N/A'}"
                f"  (score: {lead.score}){email_flag}{li_flag}"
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
