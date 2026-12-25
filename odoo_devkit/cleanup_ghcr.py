import argparse
import http.client
import json
import os
import re
import tomllib
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import quote

PAGE_SIZE = 100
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
            raise ValueError("Invalid GHCR version identity")
        if not isinstance(tags, list) or any(not isinstance(tag, str) or not tag for tag in tags):
            raise ValueError("Incomplete GHCR version tags")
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
            raise RuntimeError(f"GitHub API {response.status} for {method} {path}")
        return (json.load(response), response.getheader("Link", "")) if method == "GET" else (None, "")
    finally:
        connection.close()


def pages(path: str, token: str) -> Iterator[dict[str, Any]]:
    separator = "&" if "?" in path else "?"
    seen: set[int] = set()
    for page in range(1, 10_001):
        batch, links = github_request(f"{path}{separator}per_page={PAGE_SIZE}&page={page}", token)
        if not isinstance(batch, list) or len(batch) > PAGE_SIZE or (not batch and 'rel="next"' in links):
            raise ValueError("Invalid GitHub inventory page")
        for row in batch:
            if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] in seen:
                raise ValueError("Missing or repeated GitHub inventory identity")
            seen.add(row["id"])
            yield row
        if 'rel="next"' not in links and len(batch) < PAGE_SIZE:
            return
    raise ValueError("GitHub inventory did not end")


def closed_numbers(pulls: Iterable[dict[str, Any]]) -> set[int]:
    numbers: set[int] = set()
    for pull in pulls:
        number = pull.get("number")
        if pull.get("state") != "closed" or type(number) is not int or number <= 0 or number in numbers:
            raise ValueError("Invalid or repeated closed pull request")
        numbers.add(number)
    return numbers


def protected_versions(inventory_path: Path, image: str, product: str, versions: list[Version]) -> set[str]:
    payload = json.loads(inventory_path.read_text())
    inventory = payload["protected_artifacts"]
    if (
        payload["status"] != "ok"
        or inventory["schema_version"] != 1
        or inventory["context"] != ""
        or inventory["product"] != product
        or inventory["warnings"] != []
    ):
        raise ValueError("Expected a complete, warning-free product protection inventory")
    references: set[str] = set()
    for field in ("artifact_ids", "image_references", "image_digests"):
        values = inventory[field]
        if not isinstance(values, list) or any(not isinstance(value, str) or not value for value in values):
            raise ValueError("Incomplete Launchplane protection inventory")
        references.update(values)
    references.update(
        reference.rsplit("@", 1)[-1] for reference in tuple(references) if reference.startswith(f"{image}:") and "@" in reference
    )
    known_references = set().union(*(image_references(image, version) for version in versions))
    for reference in references:
        if reference.startswith(f"{image}:") and "@" not in reference and reference not in known_references:
            raise ValueError("Protected image tag absent from the registry inventory")
    return references


def image_references(image: str, version: Version) -> set[str]:
    return {version.digest, f"{image}@{version.digest}", *(f"{image}:{tag}" for tag in version.tags)}


def main() -> None:
    parser = argparse.ArgumentParser(description="Report GHCR cleanup candidates for the checked-out product")
    parser.add_argument("--protected-artifacts", type=Path, help="Complete Launchplane product protection API response")
    parser.add_argument("--product", help="Launchplane product selector for the protection response")
    parser.add_argument("--delete", action="store_true", help="Delete candidates outside the supplied protection inventory")
    args = parser.parse_args()
    if bool(args.protected_artifacts) != bool(args.product):
        parser.error("--protected-artifacts and --product must be used together")
    if args.delete and args.protected_artifacts is None:
        parser.error("--delete requires a protection inventory")
    delete_token = os.environ.get("GITHUB_DELETE_TOKEN", "")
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
    if package_info["version_count"] != len(versions):
        raise ValueError("GHCR version count changed or inventory was incomplete")
    image = f"ghcr.io/{owner}/{package}"
    selected = candidates(versions, closed, context)
    if args.protected_artifacts is not None:
        protected = protected_versions(args.protected_artifacts, image, args.product, versions)
        selected = [version for version in selected if protected.isdisjoint(image_references(image, version))]
    if args.delete:
        for version in selected:
            github_request(f"{versions_path}/{version.id}", delete_token, method="DELETE")
    lines = [
        f"GHCR cleanup for {image}",
        f"Closed pull requests: {len(closed)}",
        f"Total versions: {len(versions)}",
        f"Deleted versions: {len(selected) if args.delete else 0}",
        f"{'Deleted' if args.delete else 'Candidate'} versions: {len(selected)}",
        *(f"- {version.id} {version.digest} ({', '.join(version.tags)})" for version in selected),
    ]
    report = "\n".join(lines)
    print(report)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a") as output:
            output.write(f"{report}\n")


if __name__ == "__main__":
    main()
