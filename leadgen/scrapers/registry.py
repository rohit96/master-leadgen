"""Auto-discovery scraper registry — no manual dict needed."""
from __future__ import annotations

import importlib
import inspect
import logging
import pkgutil
from pathlib import Path

from leadgen.scrapers.base import BaseScraper, ScraperCategory, ScraperStrategy
from leadgen.core.models import SearchContext

logger = logging.getLogger(__name__)


class ScraperRegistry:

    def __init__(self):
        self._scrapers: dict[str, type[BaseScraper]] = {}
        self._instances: dict[str, BaseScraper] = {}

    def discover(self, package_path: str = "leadgen.scrapers") -> None:
        """Walk all subpackages and register scrapers."""
        package = importlib.import_module(package_path)
        base_path = Path(package.__file__).parent

        for _importer, modname, _ispkg in pkgutil.walk_packages(
            [str(base_path)], prefix=f"{package_path}."
        ):
            if any(modname.endswith(x) for x in ("__init__", ".base", ".registry")):
                continue
            try:
                module = importlib.import_module(modname)
                for _attr_name, attr in inspect.getmembers(module, inspect.isclass):
                    if (
                        issubclass(attr, BaseScraper)
                        and attr is not BaseScraper
                        and not inspect.isabstract(attr)
                    ):
                        instance = attr()
                        self._scrapers[instance.name] = attr
                        self._instances[instance.name] = instance
                        logger.debug(
                            f"Registered: {instance.name} "
                            f"[{instance.category.value}] "
                            f"[{instance.strategy.value}]"
                        )
            except Exception as e:
                logger.warning(f"Could not load {modname}: {e}")

        cats = len(set(s.category for s in self._instances.values()))
        logger.info(f"Discovered {len(self._scrapers)} scrapers across {cats} categories")

    def get(self, name: str) -> BaseScraper | None:
        return self._instances.get(name)

    def get_all(self) -> list[BaseScraper]:
        return list(self._instances.values())

    def get_by_category(self, category: ScraperCategory) -> list[BaseScraper]:
        return [s for s in self._instances.values() if s.category == category]

    def get_available(self) -> list[BaseScraper]:
        return [s for s in self._instances.values() if s.is_available()]

    def get_for_context(self, ctx: SearchContext) -> list[BaseScraper]:
        candidates = self.get_available()

        if ctx.enabled_categories:
            candidates = [
                s for s in candidates
                if s.category.value in ctx.enabled_categories
            ]

        if ctx.enabled_scrapers:
            candidates = [
                s for s in candidates
                if s.name in ctx.enabled_scrapers
            ]

        if ctx.disabled_scrapers:
            candidates = [
                s for s in candidates
                if s.name not in ctx.disabled_scrapers
            ]

        candidates = [s for s in candidates if s.supports_context(ctx)]
        return candidates

    def list_all(self) -> list[dict]:
        return [
            {
                "name": s.name,
                "category": s.category.value,
                "strategy": s.strategy.value,
                "available": s.is_available(),
                "required_env": s.required_env_vars,
                "rate_limit": f"{s.rate_limit[0]} req / {s.rate_limit[1]}s",
            }
            for s in sorted(
                self._instances.values(),
                key=lambda s: (s.category.value, s.name),
            )
        ]
