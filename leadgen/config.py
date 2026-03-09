"""Configuration, paths, and logging setup."""
from __future__ import annotations

import logging
import os
import re
from datetime import date
from pathlib import Path

from dotenv import load_dotenv

# Load .env from project root
PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")

# Directories
DATA_DIR = PROJECT_ROOT / "leadgen" / "data"
OUTPUT_DIR = DATA_DIR / "output"
CHECKPOINT_DIR = DATA_DIR / "checkpoints"
CACHE_DIR = DATA_DIR / "cache"
PROFILES_DIR = PROJECT_ROOT / "leadgen" / "profiles"
DEDUP_DB_PATH = DATA_DIR / "dedup.db"

# Ensure dirs exist
for d in (OUTPUT_DIR, CHECKPOINT_DIR, CACHE_DIR):
    d.mkdir(parents=True, exist_ok=True)


def get_env(key: str, default: str = "") -> str:
    return os.getenv(key, default)


def get_project_dir(project_name: str) -> Path:
    """Create and return a dated project output directory.

    Format: YYYY-MM-DD_project-name/
    Example: 2025-01-15_react-developers-us/

    Slugifies the project name (lowercase, hyphens, no special chars).
    """
    slug = re.sub(r"[^a-z0-9]+", "-", project_name.lower()).strip("-")
    folder_name = f"{date.today().isoformat()}_{slug}"
    project_dir = OUTPUT_DIR / folder_name
    project_dir.mkdir(parents=True, exist_ok=True)
    return project_dir


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    fmt = "%(asctime)s [%(levelname)s] %(name)s: %(message)s"
    datefmt = "%H:%M:%S"

    logging.basicConfig(level=level, format=fmt, datefmt=datefmt)

    # File handler
    fh = logging.FileHandler(PROJECT_ROOT / "leadgen.log")
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter(fmt, datefmt=datefmt))
    logging.getLogger().addHandler(fh)

    # Quiet noisy libs
    for lib in ("httpx", "httpcore", "playwright", "urllib3"):
        logging.getLogger(lib).setLevel(logging.WARNING)
