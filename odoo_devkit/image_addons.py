from __future__ import annotations

import json
import os
import re
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

from .runtime_environment import sanitized_subprocess_environment

GIT_CONTEXT = re.compile(r"(https://[^@?#\s]+\.git)#([0-9a-fA-F]{40})")
IMMUTABLE_IMAGE = re.compile(r"[a-zA-Z0-9./:_-]+@sha256:[0-9a-f]{64}")
IMAGE_ADDONS_DIRECTORY = Path("sources/image-addons")
IMAGE_ADDONS_PATH = "/opt/launchplane/addons"
IDE_CACHE_DIRECTORY = Path("odoo-devkit/ide")
EXTRACT_PREFIX = "extract-"
EXTRACT_NAME = re.compile(rf"{EXTRACT_PREFIX}[a-z0-9_]{{8}}")
EXPORT_NAME = re.compile(r"git-[0-9a-f]{64}|docker-[0-9a-f]{40}-[0-9a-f]{64}|(?:image|python)-[0-9a-f]{64}(?:-[a-z0-9_]+){2,3}")
DAY = 24 * 60 * 60
EXPORT_RETENTION = 14 * DAY


@dataclass(frozen=True)
class ImageAddonSource:
    reference: str
    platform: str | None

    @property
    def relative_path(self) -> Path:
        digest = self.reference.rsplit(":", 1)[1]
        return IMAGE_ADDONS_DIRECTORY / (f"{digest}-{self.platform.replace('/', '-')}" if self.platform else digest)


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
    service_config = json.loads(result.stdout).get("services", {}).get(service, {})
    build = service_config.get("build")
    if not isinstance(build, dict):
        raise ValueError(f"Compose service {service!r} in {compose_file} has no build definition")
    if "platform" in service_config:
        return {**build, "platforms": [service_config["platform"]]}
    return build


def read_base_image(project: Path, build: dict[str, object], stage: str) -> ImageAddonSource:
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
                platforms = build.get("platforms", [])
                if not isinstance(platforms, list) or any(
                    not isinstance(platform, str) or not re.fullmatch(r"[a-z0-9_]+/[a-z0-9_]+(?:/[a-z0-9_]+)?", platform)
                    for platform in platforms
                ):
                    raise ValueError("Expected literal build platforms for IDE image addons")
                return ImageAddonSource(fields[1], next(iter(platforms), None))
            break
    raise ValueError(f"Dockerfile stage {stage!r} in {dockerfile} must use a literal digest-pinned FROM image")


def materialize_image_addons(workspace: Path, source: ImageAddonSource) -> Path:
    image = source.reference
    if IMMUTABLE_IMAGE.fullmatch(image) is None:
        raise ValueError("IDE image addons require an immutable image")
    destination = workspace / source.relative_path
    return export_ide_sources(
        destination,
        f"FROM {image} AS base\nFROM scratch\nCOPY --from=base {IMAGE_ADDONS_PATH}/ /\n",
        _has_addon,
        build_options=("--platform", source.platform) if source.platform else (),
        missing_sources=f"Image {image} contains no Odoo modules at {IMAGE_ADDONS_PATH}",
    )


def export_ide_sources(
    destination: Path,
    dockerfile: str,
    valid: Callable[[Path], bool],
    *,
    context: Path | None = None,
    build_options: tuple[str, ...] = (),
    missing_sources: str = "BuildKit did not export the expected IDE sources",
) -> Path:
    cache_home = os.environ.get("XDG_CACHE_HOME")
    expire_cache = bool(cache_home and destination.parent == (Path(cache_home) / IDE_CACHE_DIRECTORY).expanduser().resolve())
    if expire_cache and destination.is_dir(follow_symlinks=False):
        with suppress(OSError):
            os.utime(destination, follow_symlinks=False)
    if destination.is_symlink() or (destination.exists() and not valid(destination)):
        message = f"Invalid IDE source export at {destination}; remove it and retry"
        raise ValueError(message)
    if destination.is_dir():
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    if expire_cache:
        with suppress(OSError):
            _prune_exports(destination.parent)
    with tempfile.TemporaryDirectory(prefix=EXTRACT_PREFIX, dir=destination.parent) as temporary:
        root = Path(temporary)
        output = root / "out"
        archive_path = root / "out.tar"
        build_file = root / "Dockerfile"
        build_file.write_text(dockerfile, encoding="utf-8")
        _docker(
            "buildx",
            "build",
            "--progress",
            "plain",
            *build_options,
            "--file",
            str(build_file),
            "--output",
            f"type=tar,dest={archive_path}",
            str(context or root),
        )
        output.mkdir(mode=0o700)
        try:
            with tarfile.open(archive_path, "r:") as archive:
                archive.extractall(output, filter="data")
        except tarfile.TarError as error:
            message = f"Cannot unpack IDE sources: {error}"
            raise ValueError(message) from error
        if not valid(output):
            raise ValueError(missing_sources)
        if expire_cache:
            os.utime(output, follow_symlinks=False)
        try:
            output.rename(destination)
        except OSError:
            if destination.is_symlink() or not valid(destination):
                raise
    return destination


def _prune_exports(cache: Path) -> None:
    now = time.time()
    for entry in list(cache.iterdir()):
        if EXPORT_NAME.fullmatch(entry.name):
            retention = EXPORT_RETENTION
        elif EXTRACT_NAME.fullmatch(entry.name):
            retention = DAY
        else:
            continue
        with suppress(OSError):
            status = entry.lstat()
            if stat.S_ISDIR(status.st_mode) and now - status.st_mtime > retention:
                staging = Path(tempfile.mkdtemp(prefix=EXTRACT_PREFIX, dir=cache))
                try:
                    entry.rename(staging / entry.name)
                finally:
                    shutil.rmtree(staging)


def _has_addon(path: Path) -> bool:
    return any(manifest.is_file() for manifest in path.glob("*/__manifest__.py"))


def _project_file(project: Path, name: str | Path) -> Path:
    path = (project / name).resolve()
    if not path.is_relative_to(project) or not path.is_file():
        raise ValueError(f"Expected an image build file inside the tenant checkout: {name}")
    return path


def _docker(*arguments: str) -> subprocess.CompletedProcess[str]:
    command = ["docker", *arguments]
    operation = "exporting IDE sources" if arguments[:2] == ("buildx", "build") else "resolving IDE addon sources"
    with subprocess.Popen(  # noqa: S603
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=sanitized_subprocess_environment(),
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=600)
        except BaseException as error:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            if not isinstance(error, subprocess.TimeoutExpired):
                raise
            progress = (error.stderr or b"").decode(errors="replace").strip()[-2000:]
            raise ValueError(f"{progress}\nDocker {arguments[0]} timed out while {operation}".lstrip()) from error
    if process.returncode:
        lines = stderr.strip()[-2000:].splitlines()
        reason_index = next((index for index in range(len(lines) - 1, -1, -1) if lines[index].startswith("ERROR:")), -1)
        detail = f": {lines.pop(reason_index)}" if lines else ""
        progress = "\n".join(lines)
        raise ValueError(f"{progress}\nDocker {arguments[0]} failed while {operation} (exit {process.returncode}){detail}".lstrip())
    return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
