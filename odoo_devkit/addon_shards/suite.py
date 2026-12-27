from __future__ import annotations

import importlib.machinery
import json
import os
import runpy
import sys
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from types import ModuleType
from typing import cast
from unittest import TestCase, TestSuite

BROWSER_START_SECONDS = 60


def select_worker_suite(module: ModuleType) -> None:
    original = module.make_suite

    def make_suite(module_names: Sequence[str], position: str = "at_install") -> TestSuite:
        part = os.environ["ADDON_TEST_PART"]
        if position != "post_install":
            return original(module_names if part == "seed" else [], position)
        directory = Path(os.environ["ADDON_TEST_WORK"])
        selection = directory / "selection.json"
        expected: list[str] = []
        if part != "seed":
            discovered = json.loads(selection.read_text())
            module_names = discovered["modules"]
            expected = discovered["tests"]
        suite = original(module_names, position)
        tests = cast(list[TestCase], list(suite))
        ids = [test.id().removeprefix("odoo.addons.") for test in tests]
        if part == "seed":
            selection.write_text(json.dumps({"modules": list(module_names), "tests": ids}))
            return type(suite)([])
        if Counter(ids) != Counter(expected):
            raise ValueError("Worker post-install discovery differs from the seed")
        groups = json.loads((directory / "groups.json").read_text())
        selected = set(groups[int(part)])
        return type(suite)([test for name, test in zip(ids, tests, strict=True) if name in selected])

    module.make_suite = make_suite


def allow_slow_browser_start(module: ModuleType) -> None:
    """Odoo skips a test when Chrome takes over 10 seconds to start, which a busy host can exceed."""
    module.CHECK_BROWSER_ITERATIONS = round(BROWSER_START_SECONDS / module.CHECK_BROWSER_SLEEP)
    module.BROWSER_WAIT = BROWSER_START_SECONDS


ADJUSTMENTS = {"odoo.tests.common": allow_slow_browser_start, "odoo.tests.loader": select_worker_suite}


class ShardLoader(importlib.machinery.SourceFileLoader):
    def exec_module(self, module: ModuleType) -> None:
        super().exec_module(module)
        ADJUSTMENTS[module.__name__](module)


class SuiteFinder:
    @staticmethod
    def find_spec(
        fullname: str, path: Sequence[str] | None, target: ModuleType | None = None
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname not in ADJUSTMENTS:
            return None
        spec = importlib.machinery.PathFinder.find_spec(fullname, path, target)
        if not spec or not spec.origin:
            raise ImportError(f"Cannot locate {fullname}")
        spec.loader = ShardLoader(fullname, spec.origin)
        return spec


if __name__ == "__main__":
    sys.meta_path.insert(0, SuiteFinder())
    sys.argv[0] = "/odoo/odoo-bin.source"
    runpy.run_path(sys.argv[0], run_name="__main__")
