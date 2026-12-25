import argparse
import http.client
import json
import os
import re
import sys
import time
import tomllib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

PAGE_SIZE = 100
DELETE_INTERVAL = 1
SHA256 = re.compile(r"sha256:[0-9a-f]{64}")


@dataclass(frozen=True)
class Version:
    id: int
    digest: str
    tags: tuple[str, ...]

    @classmethod
    def from_api(cls, row: dict[str, Any]) -> "Version":
        version_id = row["id"]
        digest = row["name"]
        tags = row["metadata"]["container"]["tags"]
        if type(version_id) is not int or version_id <= 0 or not isinstance(digest, str) or not SHA256.fullmatch(digest):
            msg = "Invalid GHCR version identity"
            raise ValueError(msg)
        if not isinstance(tags, list) or any(not isinstance(tag, str) or not tag for tag in tags):
            msg = "Incomplete GHCR version tags"
            raise ValueError(msg)
        return cls(version_id, digest, tuple(tags))


def candidates(versions: list[Version], closed: set[int], prefix: str) -> list[Version]:
    pattern = re.compile(rf"{re.escape(prefix)}-pr-([1-9][0-9]*)-[0-9a-f]{{40}}")
    return [
        version
        for version in versions
        if version.tags and all((match := pattern.fullmatch(tag)) is not None and int(match[1]) in closed for tag in version.tags)
    ]


def github_request(path: str, token: str, *, method: str = "GET") -> tuple[Any, str]:
    connection = http.client.HTTPSConnection("api.github.com", timeout=30)
    try:
        connection.request(
            method,
            path,
            headers={
                "Accept": "application/vnd.github+json",
                "Authorization": f"Bearer {token}",
                "User-Agent": "odoo-devkit-ghcr-cleanup",
                "X-GitHub-Api-Version": "2022-11-28",
            },
        )
        response = connection.getresponse()
        if response.status != (200 if method == "GET" else 204):
            msg = f"GitHub API {response.status} for {method} {path}"
            raise RuntimeError(msg)
        return (json.load(response), response.getheader("Link", "")) if method == "GET" else (None, "")
    finally:
        connection.close()


def pages(path: str, token: str) -> Iterator[dict[str, Any]]:
    separator = "&" if "?" in path else "?"
    seen: set[int] = set()
    expects_items = False
    for page in range(1, 10_001):
        batch, links = github_request(f"{path}{separator}per_page={PAGE_SIZE}&page={page}", token)
        has_next = 'rel="next"' in links
        if not isinstance(batch, list) or len(batch) > PAGE_SIZE or (not batch and (expects_items or has_next)):
            msg = "Invalid GitHub inventory page"
            raise ValueError(msg)
        for row in batch:
            if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] in seen:
                msg = "Missing or repeated GitHub inventory identity"
                raise ValueError(msg)
            seen.add(row["id"])
            yield row
        expects_items = has_next
        if not has_next and len(batch) < PAGE_SIZE:
            return
    msg = "GitHub inventory did not end"
    raise ValueError(msg)


def closed_numbers(pulls: Iterable[dict[str, Any]]) -> set[int]:
    numbers: set[int] = set()
    for pull in pulls:
        number = pull.get("number")
        if pull.get("state") != "closed" or type(number) is not int or number <= 0 or number in numbers:
            msg = "Invalid or repeated closed pull request"
            raise ValueError(msg)
        numbers.add(number)
    return numbers


def main() -> None:
    parser = argparse.ArgumentParser(description="Report GHCR cleanup candidates for the checked-out product")
    parser.add_argument("--delete", action="store_true", help="Delete versions whose tags all belong to closed PR builds")
    args = parser.parse_args()
    delete_token = os.environ.get("GITHUB_DELETE_TOKEN", "") if args.delete else ""
    if args.delete and not delete_token.strip():
        parser.error("--delete requires GITHUB_DELETE_TOKEN")
    token = os.environ["GITHUB_TOKEN"]
    owner, package = os.environ["GITHUB_REPOSITORY"].lower().split("/")
    context = tomllib.loads(Path("workspace.toml").read_text())["runtime"]["context"]
    owner_path, package_name = quote(owner, safe=""), quote(package, safe="")
    repository = f"{owner_path}/{package_name}"
    repo, _ = github_request(f"/repos/{repository}", token)
    owner_type = {"User": "users", "Organization": "orgs"}[repo["owner"]["type"]]
    package_path = f"/{owner_type}/{owner_path}/packages/container/{package_name}"
    versions_path = f"{package_path}/versions"
    package_info, _ = github_request(package_path, token)
    closed = closed_numbers(pages(f"/repos/{repository}/pulls?state=closed", token))
    versions = [Version.from_api(row) for row in pages(versions_path, token)]
    version_count = package_info["version_count"]
    if type(version_count) is not int or version_count != len(versions):
        msg = "GHCR version count changed or inventory was incomplete"
        raise ValueError(msg)
    image = f"ghcr.io/{owner}/{package}"
    selected = candidates(versions, closed, context)
    if args.delete:
        for index, version in enumerate(selected):
            if index:
                time.sleep(DELETE_INTERVAL)
            github_request(f"{versions_path}/{version.id}", delete_token, method="DELETE")
            sys.stdout.write(f"Deleted {version.id} {version.digest}\n")
            sys.stdout.flush()
    lines = [
        f"GHCR cleanup for {image}",
        f"Closed pull requests: {len(closed)}",
        f"Total versions: {len(versions)}",
        f"Deleted versions: {len(selected) if args.delete else 0}",
        f"{'Deleted' if args.delete else 'Candidate'} versions: {len(selected)}",
        *(f"- {version.id} {version.digest} ({', '.join(version.tags)})" for version in selected),
    ]
    report = "\n".join(lines)
    sys.stdout.write(f"{report}\n")
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a") as output:
            output.write(f"{report}\n")


if __name__ == "__main__":
    main()
