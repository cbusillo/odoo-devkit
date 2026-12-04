from __future__ import annotations

import json
import re
import subprocess
import tempfile
from pathlib import Path

from .runtime_environment import sanitized_subprocess_environment

GIT_CONTEXT = re.compile(r"(https://[^@?#\s]+\.git)#([0-9a-fA-F]{40})")
IMMUTABLE_IMAGE = re.compile(r"[a-zA-Z0-9./:_-]+@sha256:[0-9a-f]{64}")
IMAGE_ADDONS_DIRECTORY = Path("sources/image-addons")
IMAGE_ADDONS_PATH = "/opt/launchplane/addons"


def read_compose_build(project: Path, compose_file: str, service: str) -> dict[str, object]:
    compose_path = _project_file(project, compose_file)
    result = _docker(
        "compose",
        "-f",
        str(compose_path),
        "config",
        "--format",
        "json",
        "--no-interpolate",
        "--no-env-resolution",
        "--no-consistency",
    )
    build = json.loads(result.stdout).get("services", {}).get(service, {}).get("build")
    if not isinstance(build, dict):
        raise ValueError(f"Compose service {service!r} in {compose_file} has no build definition")
    return build


def read_base_image(project: Path, build: dict[str, object], stage: str) -> str:
    if "dockerfile_inline" in build:
        raise ValueError("IDE image addons require a Dockerfile in the tenant checkout")
    context = build.get("context")
    filename = build.get("dockerfile", "Dockerfile")
    if not isinstance(context, str) or not isinstance(filename, str):
        raise ValueError("IDE image addons require a local Compose context and Dockerfile")
    dockerfile = _project_file(project, Path(context) / filename)
    for line in dockerfile.read_text(encoding="utf-8").splitlines():
        fields = line.split()
        if len(fields) == 4 and fields[0].lower() == "from" and fields[2].lower() == "as" and fields[3] == stage:
            if IMMUTABLE_IMAGE.fullmatch(fields[1]):
                return fields[1]
            break
    raise ValueError(f"Dockerfile stage {stage!r} in {dockerfile} must use a literal digest-pinned FROM image")


def image_addons_path(image: str) -> Path:
    return IMAGE_ADDONS_DIRECTORY / image.rsplit(":", 1)[1]


def materialize_image_addons(workspace: Path, image: str) -> Path:
    if IMMUTABLE_IMAGE.fullmatch(image) is None:
        raise ValueError("IDE image addons require an immutable image")
    destination = workspace / image_addons_path(image)
    if destination.is_symlink() or (destination.exists() and not _has_addon(destination)):
        raise ValueError(f"Invalid image addon materialization at {destination}; remove it and retry")
    if destination.is_dir():
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="extract-", dir=destination.parent) as temporary:
        root = Path(temporary)
        output = root / "out"
        (root / "Dockerfile").write_text(
            f"FROM {image} AS base\nFROM scratch\nCOPY --from=base {IMAGE_ADDONS_PATH}/ /\n", encoding="utf-8"
        )
        _docker("buildx", "build", "--output", f"type=local,dest={output}", str(root))
        if not _has_addon(output):
            raise ValueError(f"Image {image} contains no Odoo modules at {IMAGE_ADDONS_PATH}")
        try:
            output.rename(destination)
        except OSError:
            if destination.is_symlink() or not _has_addon(destination):
                raise
    return destination


def _has_addon(path: Path) -> bool:
    return any(manifest.is_file() for manifest in path.glob("*/__manifest__.py"))


def _project_file(project: Path, name: str | Path) -> Path:
    path = (project / name).resolve()
    if not path.is_relative_to(project) or not path.is_file():
        raise ValueError(f"Expected an image build file inside the tenant checkout: {name}")
    return path


def _docker(*arguments: str) -> subprocess.CompletedProcess[str]:
    result = subprocess.run(
        ["docker", *arguments], capture_output=True, text=True, env=sanitized_subprocess_environment(), timeout=600
    )
    if result.returncode:
        raise ValueError(f"Docker {arguments[0]} could not resolve IDE addon sources: {result.stderr.strip()[-2000:]}")
    return result
