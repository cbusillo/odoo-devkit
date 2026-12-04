from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from typing import NamedTuple

from .image_addons import IMAGE_ADDONS_PATH, IMMUTABLE_IMAGE, _docker, export_ide_sources
from .manifest import RepoDefinition
from .pycharm_sources import _git, _outside_project, _verify_clean_checkout, attach_build_sources
from .workspace import _ensure_managed_repo_checkout

LIVE_CHECK_INPUTS = Path("tests/live_odoo/inputs.json")
SOURCE_REVISION = re.compile(r"[0-9a-f]{40}")
SOURCE_SERIES = re.compile(r"[0-9]+\.[0-9]+")
DOCKER_ODOO_EXPORT = """
FROM scratch AS ide-sources
COPY --from=odoo-source /source/odoo/ /core/
COPY --from=community-addons /source/addons/ /addons/
"""


class BuildSources(NamedTuple):
    path: Path
    revision: str
    series: str
    addon_roots: tuple[Path, ...]


def prepare_build_ide(project: Path) -> dict[str, object]:
    if Path(_git(project, "rev-parse", "--show-toplevel")).resolve() != project:
        raise ValueError("IDE preparation requires the exact Git worktree root")
    cache_home = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    cache = _outside_project(cache_home / "odoo-devkit" / "ide", project, "IDE source cache")
    if (project / LIVE_CHECK_INPUTS).is_file():
        sources = _live_check_sources(project, cache)
    elif (project / "Dockerfile").is_file():
        sources = _docker_build_sources(project, cache)
    else:
        raise ValueError("No workspace.toml or supported Odoo build inputs in this checkout")
    return attach_build_sources(project, sources.path, sources.revision, sources.series, sources.addon_roots, cache)


def _live_check_sources(project: Path, cache: Path) -> BuildSources:
    inputs = json.loads((project / LIVE_CHECK_INPUTS).read_text(encoding="utf-8"))
    image, series, shared_ref = inputs["image"], inputs["series"], inputs["shared_ref"]
    if not IMMUTABLE_IMAGE.fullmatch(image) or not SOURCE_REVISION.fullmatch(shared_ref):
        raise ValueError("Devkit live checks require an immutable image and a full shared-addons Git revision")
    manifest = json.loads(_docker("buildx", "imagetools", "inspect", image, "--format", "{{json .Manifest}}").stdout)
    annotations = manifest.get("annotations", {})
    revision = annotations.get("io.github.cbusillo.odoo-source-revision", "")
    if annotations.get("io.github.cbusillo.odoo-series") != series or not SOURCE_REVISION.fullmatch(revision):
        raise ValueError(f"Devkit live-check image does not declare its pinned Odoo {series} source: {image}")
    export = export_ide_sources(
        cache / image.rsplit(":", 1)[1],
        f"FROM {image} AS base\nFROM scratch\nCOPY --from=base /odoo/ /core/\nCOPY --from=base {IMAGE_ADDONS_PATH}/ /addons/\n",
        _has_build_sources,
        build_options=("--platform", "linux/amd64"),
    )
    shared_repository = inputs["shared_repository"]
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", shared_repository):
        raise ValueError("Devkit live checks require a GitHub shared-addons repository")
    shared = _shared_addons(cache, shared_repository, shared_ref)
    return BuildSources(export / "core", revision, series, (export / "addons", shared))


def _shared_addons(cache: Path, repository: str, revision: str) -> Path:
    destination = cache / f"shared-{revision}"
    if not destination.exists() and not destination.is_symlink():
        with tempfile.TemporaryDirectory(prefix="shared-", dir=cache) as temporary:
            checkout = _ensure_managed_repo_checkout(
                managed_checkout_path=Path(temporary) / "checkout",
                repo_definition=RepoDefinition("shared", url=f"https://github.com/{repository}.git", ref=revision),
            )
            try:
                checkout.rename(destination)
            except OSError:
                if not destination.is_dir():
                    raise
    if destination.is_symlink():
        raise ValueError(f"Invalid shared-addons cache at {destination}")
    _verify_clean_checkout(destination, revision, "shared addons")
    return destination


def _docker_build_sources(project: Path, cache: Path) -> BuildSources:
    dockerfile = (project / "Dockerfile").read_text(encoding="utf-8")
    global_arguments = re.split(r"(?im)^FROM\s", dockerfile, maxsplit=1)[0]
    arguments = dict(re.findall(r"(?m)^ARG (ODOO_SOURCE_\w+)=([^\s]+)$", global_arguments))
    repository = arguments.get("ODOO_SOURCE_REPOSITORY", "")
    series = arguments.get("ODOO_SOURCE_REF", "")
    if not re.fullmatch(r"https://[^@?#\s]+\.git", repository) or not SOURCE_SERIES.fullmatch(series):
        raise ValueError("Dockerfile must declare an HTTPS ODOO_SOURCE_REPOSITORY and a numbered ODOO_SOURCE_REF")
    revision = (
        arguments.get("ODOO_SOURCE_REV") or _git(project, "ls-remote", "--exit-code", repository, f"refs/heads/{series}").split()[0]
    )
    if not SOURCE_REVISION.fullmatch(revision):
        raise ValueError("Docker build did not resolve a full Odoo source revision")
    inputs = hashlib.sha256(dockerfile.encode())
    for patch in sorted((project / "patches").glob("*.patch")):
        inputs.update(hashlib.sha256(patch.name.encode() + b"\0" + patch.read_bytes()).digest())
    export = export_ide_sources(
        cache / f"docker-{revision}-{inputs.hexdigest()}",
        dockerfile + "\n" + DOCKER_ODOO_EXPORT,
        _has_build_sources,
        context=project,
        build_options=("--target", "ide-sources", "--build-arg", f"ODOO_SOURCE_REV={revision}"),
    )
    return BuildSources(export / "core", revision, series, (export / "addons",))


def _has_build_sources(root: Path) -> bool:
    return (root / "core/odoo/release.py").is_file() and any((root / "addons").glob("*/__manifest__.py"))
