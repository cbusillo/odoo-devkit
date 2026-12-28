from __future__ import annotations

import importlib.machinery
import json
import os
import runpy
import shutil
import signal
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from types import ModuleType
from typing import Any, cast
from unittest import TestCase, TestSuite

BROWSER_START_SECONDS = 20
EARLY_BROWSER_STARTS = 2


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


def start_browser(command: Sequence[str], profile: Path, module: ModuleType) -> tuple[subprocess.Popen[bytes], int] | None:
    process = subprocess.Popen(
        command,
        stderr=subprocess.DEVNULL,
        preexec_fn=module._preexec,
        start_new_session=True,
        env={**os.environ, "TMPDIR": str(profile)},
    )
    port_file = profile / "DevToolsActivePort"
    give_up_at = time.monotonic() + BROWSER_START_SECONDS
    while time.monotonic() < give_up_at and process.poll() is None:
        if port_file.is_file() and port_file.stat().st_size >= 5:
            return process, int(port_file.read_text().splitlines()[0])
        time.sleep(module.CHECK_BROWSER_SLEEP)
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)
    process.wait()
    return None


def retry_frozen_browser_start(module: ModuleType) -> None:
    """Chrome normally starts within a second but sometimes freezes. Start it again before Odoo's own try, which reports a failure."""
    odoo_start = module.ChromeBrowser._spawn_chrome

    def spawn(browser: Any, command: Sequence[str]) -> tuple[subprocess.Popen[bytes], int]:
        profile = Path(browser.user_data_dir)
        for attempt in range(1, EARLY_BROWSER_STARTS + 1):
            if started := start_browser(command, profile, module):
                return started
            browser._logger.info("Chrome did not start on try %s. Its log:\n%s", attempt, browser.read_log().decode())
            for leftover in profile.iterdir():
                shutil.rmtree(leftover) if leftover.is_dir() and not leftover.is_symlink() else leftover.unlink()
        return odoo_start(browser, command)

    module.ChromeBrowser._spawn_chrome = spawn


ADJUSTMENTS = {"odoo.tests.common": retry_frozen_browser_start, "odoo.tests.loader": select_worker_suite}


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
