# Master Lead Gen Engine

Universal lead generation engine that scrapes and enriches leads from **134 data sources** across 22 categories. Works for any lead type: startup founders, developers, executives, designers, academics, and more.

## Quick Start

```bash
# Clone and install
git clone https://github.com/yourusername/master-leadgen.git
cd master-leadgen
pip install -e .
playwright install chromium

# Copy env file and add any API keys you have (most scrapers work without keys)
cp .env.example .env

# Run the interactive wizard
leadgen go
```

The wizard walks you through a Q&A to configure your search:

```
============================================================
   MASTER LEAD GEN ENGINE — Interactive Setup
============================================================

STEP 1: What are you looking for?
  Choose a preset or build a custom search:
    1) Dead Startup Founders
    2) SaaS Decision Makers
    3) Developer / Engineer Hiring
    4) Custom Search
  Enter number [1]:

STEP 2: Which companies or targets?
  Enter company names to search for:
    Enter comma-separated values, OR a .csv file path
  > Cushion AI, Zestimator, Finmark

STEP 3 → 8: roles, keywords, locations, categories, limits, output...

Start the search? (Y/n): y
```

## Usage

### Interactive Wizard (recommended)

```bash
# Launch the Q&A wizard — easiest way to use
leadgen go

# Or just run without a subcommand
leadgen
```

### Direct CLI Commands

```bash
# Full search using a YAML profile
leadgen search -p dead_startup_founders -c "Cushion AI" -c "Finmark"

# Search with companies from a CSV file
leadgen search -p saas_decision_makers -f companies.csv

# Run a single scraper
leadgen scrape -s github -q "machine learning" --max-leads 50

# List all 134 scrapers and their availability
leadgen list-scrapers

# Find LinkedIn profiles via search engine dorking
leadgen discover-linkedin -n "John Smith,Acme Inc" -n "Jane Doe,FooBar"

# Show dedup database stats
leadgen stats

# Re-export leads with filtering
leadgen export -i leads.csv --format excel --min-score 5.0
```

### Using a CSV input

Your CSV can have any of these column headers:
- `company_name`, `company`, `Company`, `name`, `Name`

```bash
leadgen search -p dead_startup_founders -f my_companies.csv --format excel
```

## Architecture

```
leadgen/
├── cli.py              # Click CLI + subcommands
├── wizard.py           # Interactive Q&A wizard
├── config.py           # Paths, env vars, logging
├── core/
│   ├── models.py       # Lead, SearchContext, SocialProfile
│   ├── dedup.py        # SQLite dedup engine (multi-key)
│   ├── lead_store.py   # In-memory store + dedup
│   ├── merge.py        # Cross-source lead merging
│   ├── scorer.py       # YAML-configurable scoring rubrics
│   ├── exporter.py     # CSV, Excel, JSON export
│   ├── enricher.py     # Cross-platform enrichment
│   ├── scheduler.py    # Async scraper orchestration
│   └── checkpoint.py   # Resume interrupted runs
├── net/
│   ├── http_client.py  # Async HTTP with retry/backoff
│   ├── rate_limiter.py # Token-bucket rate limiting
│   ├── browser.py      # Playwright browser pool
│   ├── ua_rotator.py   # 30+ real browser user agents
│   ├── captcha_detector.py
│   └── proxy_manager.py
├── scrapers/
│   ├── base.py         # BaseScraper abstract class
│   ├── registry.py     # Auto-discovery registry
│   └── <22 category folders with 134 scrapers>
├── profiles/
│   ├── dead_startup_founders.yaml
│   ├── saas_decision_makers.yaml
│   └── developer_hiring.yaml
└── data/
    ├── output/         # Generated lead files
    ├── cache/          # HTTP cache
    └── checkpoints/    # Resume data
```

## 134 Scrapers Across 22 Categories

| Category | Count | Examples |
|----------|-------|---------|
| Startup/VC | 13 | Crunchbase, ProductHunt, Failory, Wellfound, YC Directory |
| Developer | 12 | GitHub, GitLab, StackOverflow, Dev.to, Medium |
| Package Registries | 12 | npm, PyPI, RubyGems, crates.io, Maven, NuGet |
| Social | 9 | Twitter/X, Reddit, Mastodon, Bluesky, HN Profiles |
| News & Media | 9 | TechCrunch, Hacker News, VentureBeat, Substack |
| Email Discovery | 6 | Hunter.io, SMTP Verify, Email Permutator |
| Domain/Web | 6 | WHOIS, Wayback Machine, DNS Records, SSL Certs |
| B2B Directories | 6 | Apollo, G2, Clutch, SaaSHub, Capterra |
| Business | 6 | SEC EDGAR, OpenCorporates, GLEIF |
| Search Engines | 5 | Google CSE, Bing, DuckDuckGo, Yandex, Brave |
| Events | 5 | Meetup, Eventbrite, Luma, SpeakerDeck |
| Freelance | 5 | Upwork, Toptal, Fiverr, Contra |
| Aggregators | 5 | Clearbit, Gravatar, Keybase, Linktree |
| Review Sites | 5 | G2, Trustpilot, App Store, Play Store |
| Job Boards | 5 | HN Who's Hiring, RemoteOK, WeWorkRemotely |
| Professional | 4 | LinkedIn Dorker, Glassdoor, Xing |
| Creative | 4 | Dribbble, Behance, Figma Community, Awwwards |
| Crypto/Web3 | 4 | CoinGecko, DeFi Llama, Etherscan |
| Academic | 6 | Google Scholar, ORCID, Semantic Scholar, DBLP |
| Government | 3 | USPTO Patents, Trademarks, CourtListener |
| Healthcare | 2 | NPI Registry, Healthgrades |
| Real Estate | 2 | Zillow Agents, Realtor Agents |

**114 scrapers work without any API keys.** The remaining 20 need free-tier API keys (Google CSE, Bing, GitHub, Hunter, Apollo, etc.).

## API Keys

Most scrapers work without any keys. To unlock more, add keys to your `.env`:

| Key | Free Tier | Unlocks |
|-----|-----------|---------|
| `GOOGLE_API_KEY` + `GOOGLE_CSE_ID` | 100 queries/day | Google dorking, LinkedIn/Twitter discovery, TechCrunch search |
| `BING_API_KEY` | 1000 queries/month | Bing dorking (alternative to Google) |
| `GITHUB_TOKEN` | 5000 req/hour | GitHub org members, contributors, user search |
| `HUNTER_API_KEY` | 25 searches/month | Email discovery + verification |
| `APOLLO_API_KEY` | 50 credits/month | B2B contact enrichment |
| `CLEARBIT_API_KEY` | Free company lookups | Company enrichment (tech stack, funding, etc.) |

## Search Profiles (YAML)

Profiles define target roles, industries, scoring rubrics, and which scraper categories to use:

```yaml
# profiles/dead_startup_founders.yaml
name: dead_startup_founders
search_type: person

target_roles:
  - founder
  - ceo
  - cto

keywords:
  - shutdown
  - wound down

enabled_categories:
  - search_engines
  - startup_vc
  - news_media
  - domain_web

scoring:
  has_email: 2.0
  has_linkedin: 4.0
  tag_scores:
    founder: 4.0
    dead-startup: 3.0
```

## How It Works

1. **Wizard/CLI** builds a `SearchContext` from your inputs
2. **Registry** auto-discovers all 134 scrapers, filters to applicable ones
3. **Scheduler** runs scrapers concurrently (configurable limit)
4. Each scraper yields `Lead` objects via async generators
5. **LeadStore** deduplicates across sources using multi-key matching (LinkedIn URL, email, GitHub, name+company)
6. **Merger** combines data when the same person appears in multiple sources
7. **Scorer** ranks leads using the YAML scoring rubric
8. **Exporter** outputs to CSV (Clay-compatible), Excel, or JSON

## Requirements

- Python 3.11+
- Playwright (for browser-based scrapers)

```bash
pip install -e .
playwright install chromium
```

## License

MIT
