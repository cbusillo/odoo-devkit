from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from itertools import pairwise
from statistics import mean

PARALLEL_WORKERS = (2, 4)

_NATIVE = re.compile(r" INFO (\S+) odoo\.addons\.([\w.]+): Starting ([\w.]+) \.\.\.$")
_BROWSER = re.compile(r" INFO (\S+) (odoo\.addons\.[\w.]+)\.browser: (.*)$")
_RESULT = re.compile(r" odoo\.tests\.result: (\d+) failed, (\d+) error\(s\) of (\d+) tests when loading database '([^']+)'$")
_POST_END = re.compile(r" odoo\.service\.server: (\d+) post-tests in ")
_SKIP = re.compile(r" odoo\.(?:addons\.[\w.]+|tests\.result): skipped .+ :(?: |$)")


@dataclass
class Inventory:
    database: str = ""
    at_install: list[str] = field(default_factory=list)
    post_install: list[str] = field(default_factory=list)
    hoot: list[str] = field(default_factory=list)
    tours: list[str] = field(default_factory=list)
    post_install_timestamps: list[str] = field(default_factory=list)


def same_inventory(actual: list[str], expected: list[str], label: str) -> None:
    seen, wanted = Counter(actual), Counter(expected)
    if seen != wanted:
        raise ValueError(f"{label}: missing {dict(wanted - seen)}, extra or repeated {dict(seen - wanted)}")


def read_inventory(log: str) -> Inventory:
    inventory = Inventory()
    post = False
    post_counts = []
    summaries = []
    databases = set()
    contexts = []
    successes = []
    passed: dict[str, int] = {}
    counts: Counter[str] = Counter()
    for line in log.splitlines():
        line = line.rstrip()
        if line.endswith(" odoo.service.server: Starting post tests"):
            if post:
                raise ValueError("Repeated post-install phase")
            post = True
        test = _NATIVE.search(line)
        terminal = _POST_END.search(line)
        if terminal or (post and test):
            inventory.post_install_timestamps.append(" ".join(line.split(maxsplit=2)[:2]))
        if test:
            database, module, method = test.groups()
            databases.add(database)
            name = f"{module}.{method}"
            (inventory.post_install if post else inventory.at_install).append(name)
        if terminal:
            post_counts.append(int(terminal[1]))
        if result := _RESULT.search(line):
            summaries.append(result.groups())
        if _SKIP.search(line):
            raise ValueError(f"Skipped native test: {line}")
        if browser := _BROWSER.search(line):
            database, wrapper, message = browser.groups()
            if message.startswith("[HOOT]") or message == "tour succeeded":
                databases.add(database)
            if message == "tour succeeded":
                inventory.tours.append(wrapper)
            elif message == "[HOOT] Starting test suites":
                contexts.append(wrapper)
            elif item := re.fullmatch(r'\[HOOT] Running test "(.*)"', message):
                counts[wrapper] += 1
                inventory.hoot.append(f"{wrapper} {item[1]}")
            elif total := re.fullmatch(r"\[HOOT] Passed (\d+) tests? \(.*\)", message):
                if wrapper in passed:
                    raise ValueError(f"Repeated HOOT summary for {wrapper}")
                passed[wrapper] = int(total[1])
            elif message == "[HOOT] Test suite succeeded":
                successes.append(wrapper)
            elif re.match(r"\[HOOT] (?:Failed|Skipped|Test suite failed)", message, re.I):
                raise ValueError(f"{wrapper}: {message}")
    if not post or post_counts != [len(inventory.post_install)] or len(summaries) != 1:
        raise ValueError("Missing or inconsistent native phase totals")
    failed, errors, count, inventory.database = summaries[0]
    if int(failed) or int(errors) or int(count) != len(inventory.at_install) + len(inventory.post_install):
        raise ValueError(f"Failed or inconsistent native summary: {summaries[0]}")
    if databases - {inventory.database} or dict(counts) != passed:
        raise ValueError("Database or HOOT result differs from its terminal summary")
    same_inventory(contexts, list(counts), "HOOT suites started")
    same_inventory(successes, list(counts), "HOOT suites passed")
    native = Counter(f"odoo.addons.{name}" for name in inventory.at_install + inventory.post_install)
    if any(native[wrapper] != 1 for wrapper in {*contexts, *inventory.tours}):
        raise ValueError("Browser results lack a unique native test")
    return inventory


def class_method_seconds(log: str) -> dict[str, float]:
    inventory = read_inventory(log)
    if not inventory.post_install:
        return {}
    starts = [datetime.fromisoformat(stamp) for stamp in inventory.post_install_timestamps]
    intervals: dict[str, list[float]] = {}
    for test, (start, end) in zip(inventory.post_install, pairwise(starts), strict=True):
        seconds = (end - start).total_seconds()
        if seconds < 0:
            raise ValueError("Addon timing timestamps went backwards")
        intervals.setdefault(test.rsplit(".", 1)[0], []).append(seconds)
    return {group: max(mean(times), 0.001) for group, times in intervals.items()}


def split_classes(tests: list[str], workers: int, method_seconds: dict[str, float] | None = None) -> list[list[str]]:
    if workers not in PARALLEL_WORKERS:
        raise ValueError(f"Unsupported parallel worker count: {workers}")
    loads = [0.0] * workers
    owners = {}
    counts = Counter(name.rsplit(".", 1)[0] for name in tests)
    timings = method_seconds or {}
    known = {group: timings[group] for group in counts if group in timings}
    fallback = sum(known[group] * counts[group] for group in known) / sum(counts[group] for group in known) if known else 1.0
    weights = {group: count * known.get(group, fallback) for group, count in counts.items()}
    for group, weight in sorted(weights.items(), key=lambda item: (-item[1], item[0])):
        slot = loads.index(min(loads))
        owners[group] = slot
        loads[slot] += weight
    shards: list[list[str]] = [[] for _ in loads]
    for name in tests:
        shards[owners[name.rsplit(".", 1)[0]]].append(name)
    if not all(shards):
        raise ValueError(f"Need at least {workers} nonempty post-install classes")
    return shards
