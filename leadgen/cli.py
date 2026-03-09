"""Click CLI — the main interface for the Master Lead Gen Engine."""
from __future__ import annotations

import asyncio
import csv
import logging
import uuid
from pathlib import Path

import click
import yaml

from leadgen.config import (
    DEDUP_DB_PATH, OUTPUT_DIR, PROFILES_DIR, get_project_dir, setup_logging,
)
from leadgen.core.models import SearchContext

logger = logging.getLogger(__name__)


def _load_profile(profile_name: str) -> dict:
    """Load a YAML search profile."""
    path = PROFILES_DIR / f"{profile_name}.yaml"
    if not path.exists():
        raise click.ClickException(f"Profile not found: {path}")
    return yaml.safe_load(path.read_text())


def _build_context(profile: dict, **overrides) -> SearchContext:
    """Build a SearchContext from a YAML profile dict."""
    ctx = SearchContext(
        search_type=profile.get("search_type", "person"),
        target_roles=profile.get("target_roles", []),
        target_industries=profile.get("target_industries", []),
        keywords=profile.get("keywords", []),
        company_names=profile.get("company_names", []),
        domain_names=profile.get("domain_names", []),
        locations=profile.get("locations", []),
        max_leads_per_scraper=profile.get("max_leads_per_scraper", 500),
        max_total_leads=profile.get("max_total_leads", 5000),
        enabled_categories=profile.get("enabled_categories", []),
        enabled_scrapers=profile.get("enabled_scrapers", []),
        disabled_scrapers=profile.get("disabled_scrapers", []),
        scraper_overrides=profile.get("scraper_overrides", {}),
        extra=profile.get("extra", {}),
        run_id=uuid.uuid4().hex[:8],
        profile_name=profile.get("name", "custom"),
    )
    # Apply CLI overrides
    if overrides.get("company_names"):
        ctx.company_names = list(overrides["company_names"])
    if overrides.get("max_leads"):
        ctx.max_leads_per_scraper = overrides["max_leads"]
    return ctx


def _load_companies_from_file(filepath: str) -> list[str]:
    """Load company names from a CSV file (first column or 'company' column)."""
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


@click.group(invoke_without_command=True)
@click.option("-v", "--verbose", is_flag=True, help="Enable debug logging")
@click.pass_context
def cli(ctx, verbose: bool) -> None:
    """Master Lead Gen Engine — scrape leads from 150+ sources.

    Run without a command to start the interactive wizard,
    or use a subcommand for direct control.
    """
    setup_logging(verbose)
    # If no subcommand given, launch the wizard
    if ctx.invoked_subcommand is None:
        from leadgen.wizard import run_wizard
        run_wizard()


@cli.command()
def go():
    """Launch the interactive Q&A setup wizard."""
    from leadgen.wizard import run_wizard
    run_wizard()


@cli.command()
@click.option("--profile", "-p", required=True, help="YAML search profile name")
@click.option("--companies-file", "-f", type=click.Path(exists=True), help="CSV with company names")
@click.option("--companies", "-c", multiple=True, help="Company names (repeatable)")
@click.option("--max-leads", "-m", type=int, help="Max leads per scraper")
@click.option("--output", "-o", type=click.Path(), help="Output file path")
@click.option("--format", "fmt", type=click.Choice(["csv", "excel", "json"]), default="csv")
@click.option("--force", is_flag=True, help="Re-scrape even if already seen")
@click.option("--concurrency", type=int, default=3, help="Max concurrent scrapers")
def search(profile, companies_file, companies, max_leads, output, fmt, force, concurrency):
    """Run a full search using a YAML profile."""
    asyncio.run(_search(profile, companies_file, companies, max_leads, output, fmt, force, concurrency))


async def _search(profile_name, companies_file, companies, max_leads, output, fmt, force, concurrency):
    from leadgen.core.dedup import DeduplicationEngine
    from leadgen.core.lead_store import LeadStore
    from leadgen.core.scorer import score_leads
    from leadgen.core.exporter import export_csv, export_excel, export_json
    from leadgen.core.scheduler import run_all_scrapers
    from leadgen.scrapers.registry import ScraperRegistry

    # Load profile
    profile_data = _load_profile(profile_name)
    scoring_rubric = profile_data.get("scoring")

    # Build context
    ctx = _build_context(
        profile_data,
        company_names=companies,
        max_leads=max_leads,
    )

    # Load companies from file
    if companies_file:
        file_companies = _load_companies_from_file(companies_file)
        ctx.company_names.extend(file_companies)
        click.echo(f"Loaded {len(file_companies)} companies from {companies_file}")

    click.echo(f"Run ID: {ctx.run_id}")
    click.echo(f"Profile: {ctx.profile_name}")
    click.echo(f"Companies: {len(ctx.company_names)}")

    # Init components
    dedup = DeduplicationEngine(DEDUP_DB_PATH)
    store = LeadStore(dedup, force=force)

    # Discover scrapers
    registry = ScraperRegistry()
    registry.discover()

    scrapers = registry.get_for_context(ctx)
    click.echo(f"Active scrapers: {len(scrapers)} — {[s.name for s in scrapers]}")

    if not scrapers:
        click.echo("No applicable scrapers found. Check your profile or API keys.")
        return

    # Run all scrapers
    stats = await run_all_scrapers(scrapers, ctx, store, max_concurrency=concurrency)

    # Score leads
    leads = store.get_all()
    if scoring_rubric:
        leads = score_leads(leads, scoring_rubric)
    else:
        leads = score_leads(leads)

    # Export — use dated project folder
    if not output:
        project_dir = get_project_dir(ctx.profile_name)
        output = str(project_dir / f"{ctx.profile_name}_{ctx.run_id}.{fmt}")
    out_path = Path(output)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if fmt == "csv":
        export_csv(leads, out_path)
    elif fmt == "excel":
        export_excel(leads, out_path)
    elif fmt == "json":
        export_json(leads, out_path)

    # Summary
    click.echo("\n--- Results ---")
    click.echo(f"Total leads: {len(leads)}")
    click.echo(f"New: {store.stats['new']}, Merged: {store.stats['merged']}, Skipped: {store.stats['skipped']}")
    click.echo(f"Output: {out_path}")

    for s in stats:
        click.echo(f"  {s['name']}: {s.get('new', 0)} new, {s.get('errors', 0)} errors, {s.get('duration', 0)}s")

    dedup.close()


@cli.command("list-scrapers")
def list_scrapers():
    """List all available scrapers."""
    from leadgen.scrapers.registry import ScraperRegistry

    registry = ScraperRegistry()
    registry.discover()

    all_scrapers = registry.list_all()
    click.echo(f"\n{'Name':<30} {'Category':<20} {'Strategy':<10} {'Available':<10} {'Env Vars'}")
    click.echo("-" * 100)
    for s in all_scrapers:
        avail = "Yes" if s["available"] else "NO"
        env = ", ".join(s["required_env"]) if s["required_env"] else "-"
        click.echo(f"{s['name']:<30} {s['category']:<20} {s['strategy']:<10} {avail:<10} {env}")

    available = sum(1 for s in all_scrapers if s["available"])
    click.echo(f"\nTotal: {len(all_scrapers)} scrapers ({available} available)")


@cli.command()
@click.option("--scraper", "-s", required=True, help="Scraper name")
@click.option("--query", "-q", help="Search query")
@click.option("--companies", "-c", multiple=True, help="Company names")
@click.option("--max-leads", "-m", type=int, default=100)
@click.option("--output", "-o", type=click.Path())
def scrape(scraper, query, companies, max_leads, output):
    """Run a specific scraper."""
    asyncio.run(_scrape(scraper, query, companies, max_leads, output))


async def _scrape(scraper_name, query, companies, max_leads, output):
    from leadgen.core.dedup import DeduplicationEngine
    from leadgen.core.lead_store import LeadStore
    from leadgen.core.scorer import score_leads
    from leadgen.core.exporter import export_csv
    from leadgen.core.scheduler import run_scraper
    from leadgen.scrapers.registry import ScraperRegistry

    ctx = SearchContext(
        company_names=list(companies),
        keywords=[query] if query else [],
        max_leads_per_scraper=max_leads,
        run_id=uuid.uuid4().hex[:8],
    )

    registry = ScraperRegistry()
    registry.discover()

    scraper = registry.get(scraper_name)
    if not scraper:
        click.echo(f"Scraper '{scraper_name}' not found. Use 'list-scrapers' to see available.")
        return

    dedup = DeduplicationEngine(DEDUP_DB_PATH)
    store = LeadStore(dedup)

    sem = asyncio.Semaphore(1)
    stats = await run_scraper(scraper, ctx, store, sem)

    leads = score_leads(store.get_all())
    if output:
        out_path = Path(output)
    else:
        project_dir = get_project_dir(scraper_name)
        out_path = project_dir / f"{scraper_name}_{ctx.run_id}.csv"
    export_csv(leads, out_path)

    click.echo(f"Done: {stats['new']} new leads -> {out_path}")
    dedup.close()


@cli.command("discover-linkedin")
@click.option("--names-file", "-f", type=click.Path(exists=True), help="CSV with name,company columns")
@click.option("--names", "-n", multiple=True, help="'Name,Company' pairs")
@click.option("--output", "-o", type=click.Path(), default="linkedin_urls.csv")
@click.option("--max-per-person", type=int, default=3, help="Max LinkedIn URLs per person")
def discover_linkedin(names_file, names, output, max_per_person):
    """Discover LinkedIn profile URLs via search engine dorking (safe, no ban risk)."""
    asyncio.run(_discover_linkedin(names_file, names, output, max_per_person))


async def _discover_linkedin(names_file, names, output, max_per_person):
    from leadgen.scrapers.registry import ScraperRegistry

    # Parse name,company pairs
    pairs: list[tuple[str, str]] = []
    for n in names:
        parts = n.split(",", 1)
        if len(parts) == 2:
            pairs.append((parts[0].strip(), parts[1].strip()))
        else:
            pairs.append((parts[0].strip(), ""))

    if names_file:
        with open(names_file, newline="", encoding="utf-8") as f:
            reader = csv.DictReader(f)
            for row in reader:
                name = row.get("name", row.get("full_name", "")).strip()
                company = row.get("company", row.get("company_name", "")).strip()
                if name:
                    pairs.append((name, company))

    if not pairs:
        click.echo("No names provided. Use --names or --names-file.")
        return

    click.echo(f"Looking up LinkedIn URLs for {len(pairs)} people...")

    registry = ScraperRegistry()
    registry.discover()

    # Try to use the linkedin_discoverer scraper
    li_scraper = registry.get("linkedin_discoverer")
    if not li_scraper:
        click.echo("LinkedIn discoverer scraper not available.")
        return

    results = []
    for name, company in pairs:
        ctx = SearchContext(
            company_names=[company] if company else [],
            keywords=[name],
            max_leads_per_scraper=max_per_person,
        )
        async for lead in li_scraper.scrape(ctx):
            results.append({
                "search_name": name,
                "search_company": company,
                "full_name": lead.full_name,
                "linkedin_url": lead.get_profile_url("linkedin"),
                "title": lead.title,
            })

    out_path = Path(output)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    if results:
        with open(out_path, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=results[0].keys())
            writer.writeheader()
            writer.writerows(results)

    click.echo(f"Found {len(results)} LinkedIn URLs -> {out_path}")


@cli.command()
@click.option("--input", "-i", "input_path", required=True, type=click.Path(exists=True))
@click.option("--format", "fmt", type=click.Choice(["csv", "excel", "json"]), default="csv")
@click.option("--min-score", type=float, default=0.0)
@click.option("--output", "-o", type=click.Path())
def export(input_path, fmt, min_score, output):
    """Re-export leads with filtering."""
    from leadgen.core.models import Lead, SocialProfile
    from leadgen.core.scorer import score_leads
    from leadgen.core.exporter import export_csv, export_excel, export_json

    # Load CSV
    leads = []
    with open(input_path, newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        for row in reader:
            lead = Lead(
                full_name=row.get("full_name", ""),
                email=row.get("email", ""),
                title=row.get("title", ""),
                company_name=row.get("company_name", ""),
                location=row.get("location", ""),
            )
            if row.get("linkedin_url"):
                lead.add_profile("linkedin", row["linkedin_url"])
            leads.append(lead)

    leads = score_leads(leads)

    if not output:
        output = str(OUTPUT_DIR / f"export.{fmt}")

    if fmt == "csv":
        export_csv(leads, Path(output), min_score)
    elif fmt == "excel":
        export_excel(leads, Path(output), min_score)
    elif fmt == "json":
        export_json(leads, Path(output), min_score)


@cli.command()
def stats():
    """Show stats for the dedup database."""
    from leadgen.core.dedup import DeduplicationEngine

    dedup = DeduplicationEngine(DEDUP_DB_PATH)
    click.echo(f"Total dedup keys: {dedup.count}")

    # Count by key type
    cursor = dedup.conn.execute(
        "SELECT key_type, COUNT(*) FROM dedup_keys GROUP BY key_type ORDER BY COUNT(*) DESC"
    )
    click.echo("\nBy key type:")
    for row in cursor.fetchall():
        click.echo(f"  {row[0]}: {row[1]}")

    # Count leads
    cursor = dedup.conn.execute("SELECT COUNT(*) FROM leads")
    click.echo(f"\nTotal unique leads: {cursor.fetchone()[0]}")
    dedup.close()


if __name__ == "__main__":
    cli()
