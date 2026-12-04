from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from typing import NamedTuple

from .image_addons import GIT_CONTEXT, IMAGE_ADDONS_PATH, IMMUTABLE_IMAGE, _docker, export_ide_sources
from .pycharm_sources import _git, _outside_project, attach_build_sources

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
    image_annotations = manifest.get("annotations", {})
    revision = image_annotations.get("io.github.cbusillo.odoo-source-revision", "")
    if image_annotations.get("io.github.cbusillo.odoo-series") != series or not SOURCE_REVISION.fullmatch(revision):
        raise ValueError(f"Devkit live-check image does not declare its pinned Odoo {series} source: {image}")
    shared_context = f"https://github.com/{inputs['shared_repository']}.git#{shared_ref}"
    if not GIT_CONTEXT.fullmatch(shared_context):
        raise ValueError("Devkit live checks require a GitHub shared-addons repository")
    export = export_ide_sources(
        cache / f"{image.rsplit(':', 1)[1]}-{shared_ref}",
        f"FROM {image} AS base\nFROM scratch\nCOPY --from=base /odoo/ /core/\n"
        f"COPY --from=base {IMAGE_ADDONS_PATH}/ /addons/\nCOPY --from=shared / /shared/\n",
        _has_live_check_sources,
        build_options=("--platform", "linux/amd64", "--build-context", f"shared={shared_context}"),
    )
    return BuildSources(export / "core", revision, series, (export / "addons", export / "shared"))


def _has_live_check_sources(root: Path) -> bool:
    return _has_build_sources(root) and (root / "shared/launchplane_settings/__manifest__.py").is_file()


def _docker_build_sources(project: Path, cache: Path) -> BuildSources:
    dockerfile = (project / "Dockerfile").read_text(encoding="utf-8")
    global_arguments = re.split(r"(?im)^FROM\s", dockerfile, maxsplit=1)[0]
    arguments = dict(re.findall(r"(?m)^ARG (ODOO_SOURCE_\w+)=(\S+)$", global_arguments))
    repository = arguments.get("ODOO_SOURCE_REPOSITORY", "")
    series = arguments.get("ODOO_SOURCE_REF", "")
    if not re.fullmatch(r"https://[^@?#\s]+\.git", repository) or not SOURCE_SERIES.fullmatch(series):
        raise ValueError("Dockerfile must declare an HTTPS ODOO_SOURCE_REPOSITORY and a numbered ODOO_SOURCE_REF")
    revision = (
        arguments.get("ODOO_SOURCE_REV") or _git(project, "ls-remote", "--exit-code", repository, f"refs/heads/{series}").split()[0]
    )
    if not SOURCE_REVISION.fullmatch(revision):
        raise ValueError("Docker build did not resolve a full Odoo source revision")
    inputs = hashlib.sha256((dockerfile + DOCKER_ODOO_EXPORT).encode())
    for path in sorted((project / "patches").glob("*.patch")) + [project / ".dockerignore"]:
        if path.is_file():
            inputs.update(hashlib.sha256(path.name.encode() + b"\0" + path.read_bytes()).digest())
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
