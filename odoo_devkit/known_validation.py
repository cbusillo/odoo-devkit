import http.client
import json
import os
import sys
import urllib.request
from collections.abc import Callable, Iterable
from dataclasses import dataclass

FULL_VALIDATION_STEP = "Run full addon validation"
MAX_SAME_TREE_COMMITS = 6
COMPARE_FILE_LIMIT = 300
NULL_SHA = "0" * 40

Transport = Callable[[str], object]


class UnsureLookup(Exception):
    pass


@dataclass(frozen=True)
class Decision:
    known: bool
    reason: str


def is_outside_addon_validation(path: str) -> bool:
    if path.startswith("addons/"):
        return False
    if path.startswith(
        (
            "docs/",
            ".github/ISSUE_TEMPLATE/",
            ".idea/",
            ".run/",
            "scripts/ops/",
            "scripts/qualification/",
            "scripts/ci/fixtures/",
        )
    ):
        return True
    directory, _, name = path.rpartition("/")
    if directory == "scripts/ci" and name.startswith("test_") and name.endswith(".py"):
        return True
    return path.endswith(".md") or path in {
        "renovate.json",
        "scripts/regenerate-shopify-orders.py",
        "scripts/workspace-status",
        "scripts/workspace-sync",
    }


def _base_relation_is_safe(status: object, *, base_may_diverge: bool) -> bool:
    return status == "ahead" or (base_may_diverge and status == "diverged")


def _changed_paths(transport: Transport, repository: str, base: str, head: str, *, base_may_diverge: bool) -> list[str] | None:
    if not base or base == NULL_SHA:
        return None
    payload = transport(f"/repos/{repository}/compare/{base}...{head}")
    if not isinstance(payload, dict):
        return None
    files = payload.get("files")
    if not isinstance(files, list) or not files or len(files) >= COMPARE_FILE_LIMIT:
        return None
    if not _base_relation_is_safe(payload.get("status"), base_may_diverge=base_may_diverge):
        return None
    paths: list[str] = []
    for entry in files:
        if not isinstance(entry, dict) or not isinstance(entry.get("filename"), str):
            return None
        paths.append(entry["filename"])
        if isinstance(entry.get("previous_filename"), str):
            paths.append(entry["previous_filename"])
    return paths


def _commit(transport: Transport, repository: str, sha: str) -> tuple[str, list[str]]:
    payload = transport(f"/repos/{repository}/git/commits/{sha}")
    if not isinstance(payload, dict):
        raise UnsureLookup(f"commit {sha} unreadable")
    tree = payload.get("tree", {}).get("sha") if isinstance(payload.get("tree"), dict) else None
    parents = payload.get("parents")
    if not isinstance(tree, str) or not isinstance(parents, list):
        raise UnsureLookup(f"commit {sha} unreadable")
    return tree, [parent["sha"] for parent in parents if isinstance(parent, dict) and isinstance(parent.get("sha"), str)]


def _same_tree_commits(transport: Transport, repository: str, head: str) -> Iterable[str]:
    tree, parents = _commit(transport, repository, head)
    yield head
    seen = {head}
    pending = list(parents)
    while pending and len(seen) < MAX_SAME_TREE_COMMITS:
        sha = pending.pop(0)
        if sha in seen:
            continue
        seen.add(sha)
        parent_tree, grandparents = _commit(transport, repository, sha)
        if parent_tree == tree:
            yield sha
            pending.extend(grandparents)


def _validation_passed(transport: Transport, repository: str, job_name: str, sha: str, current_run: str) -> bool:
    runs = transport(f"/repos/{repository}/actions/workflows/build.yml/runs?head_sha={sha}&per_page=50")
    if not isinstance(runs, dict) or not isinstance(runs.get("workflow_runs"), list):
        raise UnsureLookup(f"runs for {sha} unreadable")
    for run in runs["workflow_runs"]:
        if (
            not isinstance(run, dict)
            or str(run.get("id")) == current_run
            or run.get("head_sha") != sha
            or run.get("event") not in {"push", "pull_request"}
            or (run.get("head_repository") or {}).get("full_name") != repository
        ):
            continue
        jobs = transport(f"/repos/{repository}/actions/runs/{run['id']}/jobs?filter=all&per_page=100")
        if not isinstance(jobs, dict) or not isinstance(jobs.get("jobs"), list):
            raise UnsureLookup(f"jobs for run {run['id']} unreadable")
        if any(_full_validation_passed(job, job_name) for job in jobs["jobs"]):
            return True
    return False


def _full_validation_passed(job: object, name: str) -> bool:
    if not isinstance(job, dict) or job.get("name") != name or job.get("conclusion") != "success":
        return False
    steps = job.get("steps")
    return isinstance(steps, list) and any(
        isinstance(step, dict) and step.get("name") == FULL_VALIDATION_STEP and step.get("conclusion") == "success" for step in steps
    )


def decide(
    transport: Transport,
    *,
    repository: str,
    job_name: str,
    head: str,
    base: str,
    current_run: str,
    base_may_diverge: bool,
) -> Decision:
    try:
        for sha in _same_tree_commits(transport, repository, head):
            if _validation_passed(transport, repository, job_name, sha, current_run):
                return Decision(True, f"skipped: already validated at {sha}")
        paths = _changed_paths(transport, repository, base, head, base_may_diverge=base_may_diverge)
    except (UnsureLookup, KeyError, TypeError, ValueError) as error:
        return Decision(False, f"runs: lookup unsure ({error})")
    if paths is not None and all(is_outside_addon_validation(path) for path in paths):
        return Decision(True, f"skipped: only paths outside addon validation changed since {base} ({len(paths)} files)")
    return Decision(False, "runs: no passed validation for this tree and addon inputs may have changed")


def github_transport(api_url: str, token: str) -> Transport:
    def get(path: str) -> object:
        request = urllib.request.Request(
            api_url + path,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                return json.load(response)
        except (OSError, http.client.HTTPException, ValueError) as error:
            raise UnsureLookup(f"{path}: {error}") from error

    return get


def main() -> int:
    environment = os.environ
    decision = decide(
        github_transport(environment.get("GITHUB_API_URL", "https://api.github.com"), environment["GH_TOKEN"]),
        repository=environment["GITHUB_REPOSITORY"],
        job_name=environment["VALIDATION_JOB"],
        head=environment["SOURCE_COMMIT"],
        base=environment.get("CHANGE_BASE", ""),
        current_run=environment.get("GITHUB_RUN_ID", ""),
        base_may_diverge=environment.get("GITHUB_EVENT_NAME") == "pull_request",
    )
    with open(environment["GITHUB_OUTPUT"], "a") as output:
        output.write(f"known={'true' if decision.known else 'false'}\n")
    with open(environment["GITHUB_STEP_SUMMARY"], "a") as summary:
        summary.write(f"Addon validation {decision.reason}\n")
    print(f"Addon validation {decision.reason}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
