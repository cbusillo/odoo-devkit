from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import tomllib
from dataclasses import replace
from pathlib import Path
from typing import NamedTuple

from .base_python import BASE_PYTHON_CATALOG_PATH, DEFAULT_ODOO_PLATFORM, parse_base_python_catalog
from .ide_cache import IDE_CACHE_DIRECTORY, IdeCache
from .image_addons import GIT_CONTEXT, IMAGE_ADDONS_PATH, IMMUTABLE_IMAGE, _docker, export_ide_sources
from .manifest import RepoDefinition, WorkspaceManifest
from .pycharm_sources import RUNTIME_SCRIPTS, _git, _outside_project, attach_build_sources, tenant_ide_project
from .runtime_environment import sanitized_subprocess_environment

LIVE_CHECK_INPUTS = Path("tests/live_odoo/inputs.json")
QUALITY_METADATA = Path(".github/github.json")
SOURCE_REVISION = re.compile(r"[0-9a-f]{40}")
SOURCE_SERIES = re.compile(r"[0-9]+\.[0-9]+")
PSYCOPG_BINARY = "psycopg2-binary"
IDE_PYTHON_PACKAGES = ("requests", "werkzeug", "lxml", "pillow", PSYCOPG_BINARY)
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
    image: str | None = None
    platform: str = DEFAULT_ODOO_PLATFORM


def prepare_build_ide(
    project: Path, manifest: WorkspaceManifest | None = None, *, path_variables_file: Path | None = None
) -> dict[str, object]:
    if Path(_git(project, "rev-parse", "--show-toplevel")).resolve() != project:
        raise ValueError("IDE preparation requires the exact Git worktree root")
    if manifest is not None and tenant_ide_project(manifest) != project:
        raise ValueError("IDE preparation requires the manifest in the exact tenant Git worktree")
    cache_home = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    cache_path = _outside_project(cache_home / IDE_CACHE_DIRECTORY, project, "IDE source cache")
    cache = IdeCache.for_project(project, cache_home, cache_path)
    runtime_scripts = None
    checkout_local_metadata = manifest is not None
    if manifest is not None:
        sources, runtime_scripts = _tenant_build_sources(manifest, cache)
    elif (project / LIVE_CHECK_INPUTS).is_file():
        sources = _live_check_sources(project, cache)
    elif image := _addon_test_image(project):
        sources = _image_build_sources(cache, image)
        checkout_local_metadata = True
    elif (project / "Dockerfile").is_file():
        sources = _docker_build_sources(project, cache)
    else:
        raise ValueError("No workspace.toml or supported Odoo build inputs in this checkout")
    pyproject = project / "pyproject.toml"
    if image := sources.image:
        if not pyproject.is_file():
            _prepare_image_environment(project, cache, image, sources.platform, tenant_project=False)
        elif manifest is not None and _has_python_project(pyproject):
            _prepare_image_environment(project, cache, image, sources.platform, tenant_project=True)
    return attach_build_sources(
        project,
        sources.path,
        sources.revision,
        sources.series,
        sources.addon_roots,
        cache_path,
        runtime_scripts=runtime_scripts,
        path_variables_file=path_variables_file,
        checkout_local_metadata=checkout_local_metadata,
    )


def _has_python_project(pyproject: Path) -> bool:
    config = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    return "project" in config or "workspace" in config.get("tool", {}).get("uv", {})


def _addon_test_image(project: Path) -> str | None:
    metadata = project / QUALITY_METADATA
    if not metadata.is_file():
        return None
    document = json.loads(metadata.read_text(encoding="utf-8"))
    quality_gate = document.get("qualityGate", {}) if isinstance(document, dict) else None
    test = quality_gate.get("test", {}) if isinstance(quality_gate, dict) else None
    image = test.get("addonImage") if isinstance(test, dict) else None
    if image is not None and not isinstance(image, str):
        raise ValueError("Expected qualityGate.test.addonImage to name a pinned Odoo image")
    return image


def _tenant_build_sources(manifest: WorkspaceManifest, cache: IdeCache) -> tuple[BuildSources, Path | None]:
    compose_image = manifest.addon_image
    image = compose_image.reference if compose_image else manifest.build.base_runtime_image
    platform = (compose_image.platform if compose_image else None) or DEFAULT_ODOO_PLATFORM
    if not image:
        raise ValueError("Tenant IDE preparation requires build.base_runtime_image or a pinned Compose base stage")
    addons = tuple(repo for repo in (manifest.shared_addons_repo, *manifest.addon_repos) if repo is not None)
    addon_contexts = tuple((_repo_context(repo, "addons"), repo.modules) for repo in addons)
    devkit = manifest.devkit_repo
    runtime = manifest.runtime_repo or devkit
    if (
        runtime
        and devkit
        and not (runtime.url or runtime.repository)
        and runtime.name == devkit.name
        and runtime.path == devkit.path
    ):
        runtime = replace(runtime, url=devkit.url, repository=devkit.repository)
    runtime_context = _repo_context(runtime, "runtime") if runtime else None
    sources = _image_build_sources(cache, image, manifest.build.odoo_version, platform=platform)
    addon_roots = tuple(_export_git_sources(cache, context, modules=modules) for context, modules in addon_contexts)
    scripts = _export_git_sources(cache, runtime_context, source_path=f"/{RUNTIME_SCRIPTS}/") if runtime_context else None
    return sources._replace(addon_roots=(*sources.addon_roots, *addon_roots)), scripts


def _repo_context(repo: RepoDefinition, label: str) -> str:
    url = repo.url or (f"https://github.com/{repo.repository}.git" if repo.repository else "")
    context = f"{url}#{repo.ref}"
    if not GIT_CONTEXT.fullmatch(context):
        raise ValueError(f"Tenant IDE preparation requires a Git repository and full commit for {label}")
    return context


def _export_git_sources(cache: IdeCache, context: str, *, source_path: str = "/", modules: tuple[str, ...] = ()) -> Path:
    copies = (
        "".join(f"COPY --from=dependency /{module}/ /{module}/\n" for module in modules)
        if modules
        else f"COPY --from=dependency {source_path} /\n"
    )
    digest = hashlib.sha256(f"{context}\n{copies}".encode()).hexdigest()

    def has_sources(root: Path) -> bool:
        if modules:
            return all((root / module / "__manifest__.py").is_file() for module in modules)
        return root.is_dir() and any(root.iterdir())

    return export_ide_sources(
        cache.path / f"git-{digest}",
        f"FROM scratch\n{copies}",
        has_sources,
        cache=cache,
        build_options=("--build-context", f"dependency={context}"),
    )


def _live_check_sources(project: Path, cache: IdeCache) -> BuildSources:
    inputs = json.loads((project / LIVE_CHECK_INPUTS).read_text(encoding="utf-8"))
    shared = _repo_context(
        RepoDefinition(name="shared", repository=inputs["shared_repository"], ref=inputs["shared_ref"]), "shared addons"
    )
    sources = _image_build_sources(cache, inputs["image"], inputs["series"])
    return sources._replace(addon_roots=(*sources.addon_roots, _export_git_sources(cache, shared)))


def _image_build_sources(
    cache: IdeCache, image: str, series: str | None = None, *, platform: str = DEFAULT_ODOO_PLATFORM
) -> BuildSources:
    if not IMMUTABLE_IMAGE.fullmatch(image):
        raise ValueError("IDE preparation requires an immutable Odoo image")
    manifest = json.loads(_docker("buildx", "imagetools", "inspect", image, "--format", "{{json .Manifest}}").stdout)
    image_annotations = manifest.get("annotations", {})
    revision = image_annotations.get("io.github.cbusillo.odoo-source-revision", "")
    image_series = image_annotations.get("io.github.cbusillo.odoo-series", "")
    if not SOURCE_SERIES.fullmatch(image_series) or not SOURCE_REVISION.fullmatch(revision) or (series and image_series != series):
        raise ValueError(f"Image does not declare its pinned Odoo {series or 'source'} revision: {image}")
    export = export_ide_sources(
        cache.path / f"image-{image.rsplit(':', 1)[1]}-{platform.replace('/', '-')}",
        f"FROM {image} AS base\nFROM scratch\nCOPY --from=base /odoo/ /core/\nCOPY --from=base {IMAGE_ADDONS_PATH}/ /addons/\n",
        _has_build_sources,
        cache=cache,
        build_options=("--platform", platform),
    )
    return BuildSources(export / "core", revision, image_series, (export / "addons",), image, platform)


def _prepare_image_environment(project: Path, cache: IdeCache, image: str, platform: str, *, tenant_project: bool) -> None:
    metadata = export_ide_sources(
        cache.path / f"python-{image.rsplit(':', 1)[1]}-{platform.replace('/', '-')}",
        f"FROM {image} AS base\nFROM scratch\nCOPY --from=base /venv/pyvenv.cfg /pyvenv.cfg\n"
        f"COPY --from=base {BASE_PYTHON_CATALOG_PATH} /constraints.txt\n",
        lambda root: (root / "pyvenv.cfg").is_file() and (root / "constraints.txt").is_file(),
        cache=cache,
        build_options=("--platform", platform),
    )
    constraints = metadata / "constraints.txt"
    catalog = parse_base_python_catalog(constraints.read_text(encoding="utf-8"), image=image, platform=platform)
    environment = project / ".venv"
    if environment.is_symlink():
        message = f"Refusing to prepare a symlinked virtual environment: {environment}"
        raise ValueError(message)
    if tenant_project:
        _prepare_tenant_environment(project, environment, catalog.requirements)
        return

    config = (metadata / "pyvenv.cfg").read_text(encoding="utf-8")
    version = re.search(r"(?m)^version_info = ([0-9]+\.[0-9]+\.[0-9]+)$", config)
    if version is None:
        raise ValueError(f"Image does not declare a Python version: {image}")
    if not environment.exists():
        _run_environment_command(project, "uv", "venv", "--no-project", "--no-config", "--python", version[1], str(environment))
    interpreter = environment / "bin/python"
    actual = _run_environment_command(project, str(interpreter), "-I", "-c", "import platform; print(platform.python_version())")
    if actual != version[1]:
        raise ValueError(
            f"Expected Python {version[1]} in {environment}, found {actual}; move the old .venv aside and rerun preparation"
        )
    _run_environment_command(
        project,
        "uv",
        "pip",
        "install",
        "--no-config",
        "--python",
        str(interpreter),
        "--constraint",
        str(constraints),
        *IDE_PYTHON_PACKAGES,
    )


def _prepare_tenant_environment(project: Path, environment: Path, image_requirements: tuple[str, ...]) -> None:
    interpreter = environment / "bin/python"
    if not interpreter.is_file() or not (environment / "pyvenv.cfg").is_file():
        message = f"Run uv sync before preparing the tenant virtual environment: {environment}"
        raise ValueError(message)
    packages = json.loads(
        _run_environment_command(project, "uv", "pip", "list", "--no-config", "--python", str(interpreter), "--format", "json")
    )
    installed = {re.sub(r"[-_.]+", "-", package["name"]).lower(): package["version"] for package in packages}
    image_versions = _package_versions(image_requirements)
    if "psycopg2" in image_versions:
        image_versions.setdefault(PSYCOPG_BINARY, image_versions["psycopg2"])
    for name, image_version in image_versions.items():
        if name in installed and installed[name] != image_version:
            sys.stderr.write(f"Keeping installed {name}=={installed[name]} (Odoo image uses {image_version})\n")
    available = set(installed)
    if "psycopg2" in available:
        available.add(PSYCOPG_BINARY)
    if missing := tuple(name for name in IDE_PYTHON_PACKAGES if name not in available):
        _install_missing_tenant_packages(project, interpreter, installed, image_versions, missing)


def _package_versions(requirements: tuple[str, ...]) -> dict[str, str]:
    versions: dict[str, str] = {}
    for line in requirements:
        name, separator, version = line.partition("==")
        if separator:
            versions[name] = version
    return versions


def _install_missing_tenant_packages(
    project: Path, interpreter: Path, installed: dict[str, str], image_versions: dict[str, str], missing: tuple[str, ...]
) -> None:
    with tempfile.TemporaryDirectory(prefix="odoo-ide-python-") as temporary:
        root = Path(temporary)
        requirements = root / "missing.in"
        constraints = root / "installed.txt"
        resolution = root / "resolved.txt"
        requirements.write_text("\n".join(missing) + "\n", encoding="utf-8")
        constraints.write_text("".join(f"{name}=={version}\n" for name, version in installed.items()), encoding="utf-8")
        resolution.write_text("".join(f"{name}=={version}\n" for name, version in image_versions.items()), encoding="utf-8")
        environment = ("--no-config", "--python", str(interpreter))
        _run_environment_command(
            project,
            "uv",
            "pip",
            "compile",
            *environment,
            "--no-annotate",
            "--no-header",
            "--only-binary",
            PSYCOPG_BINARY,
            "--only-binary",
            "lxml",
            "--only-binary",
            "pillow",
            "--constraint",
            str(constraints),
            "--output-file",
            str(resolution),
            str(requirements),
        )
        resolved = _package_versions(tuple(resolution.read_text(encoding="utf-8").splitlines()))
        for name, version in resolved.items():
            if name not in installed and name in image_versions and version != image_versions[name]:
                sys.stderr.write(f"Using compatible {name}=={version} (Odoo image uses {image_versions[name]})\n")
        _run_environment_command(project, "uv", "pip", "install", *environment, "--no-deps", "--requirement", str(resolution))


def _run_environment_command(project: Path, *command: str) -> str:
    try:
        result = subprocess.run(
            command, cwd=project, env=sanitized_subprocess_environment(), capture_output=True, text=True, timeout=600
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"Python environment preparation timed out: {command[0]}") from error
    if result.returncode:
        raise ValueError(f"Cannot prepare Python environment: {result.stderr.strip()}")
    return result.stdout.strip()


def _docker_build_sources(project: Path, cache: IdeCache) -> BuildSources:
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
        cache.path / f"docker-{revision}-{inputs.hexdigest()}",
        dockerfile + "\n" + DOCKER_ODOO_EXPORT,
        _has_build_sources,
        cache=cache,
        context=project,
        build_options=("--target", "ide-sources", "--build-arg", f"ODOO_SOURCE_REV={revision}"),
    )
    return BuildSources(export / "core", revision, series, (export / "addons",))


def _has_build_sources(root: Path) -> bool:
    return (root / "core/odoo/release.py").is_file() and any((root / "addons").glob("*/__manifest__.py"))
