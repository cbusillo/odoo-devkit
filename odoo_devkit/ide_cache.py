from __future__ import annotations

import fcntl
import os
import re
import shutil
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from pathlib import Path

IDE_CACHE_DIRECTORY = Path("odoo-devkit/ide")
DAY = 24 * 60 * 60
EXPORT_RETENTION = 14 * DAY
EXTRACT_PREFIX = "extract-"
EXTRACT_NAME = re.compile(rf"{EXTRACT_PREFIX}[a-z0-9_]{{8}}")
EXPORT_NAME = re.compile(r"(?:git-[0-9a-f]{64}|docker-[0-9a-f]{40}-[0-9a-f]{64}|(?:image|python)-[0-9a-f]{64}(?:-[a-z0-9_]+){2,3})")
OPEN_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
RETENTION_START = ".retention-start"


class IdeCache:
    def __init__(self, path: Path, *, inspector: bool) -> None:
        self.path = path
        self.inspector = inspector
        self.started_retention = False

    @classmethod
    def for_project(cls, project: Path, cache_home: Path, path: Path) -> IdeCache:
        inspector = (
            cache_home.name == "prepared"
            and project.parent.parent == cache_home.parent / "runs"
            and Path.home() == project.parent / "home"
            and path == cache_home / IDE_CACHE_DIRECTORY
        )
        return cls(path, inspector=inspector)

    @contextmanager
    def locked(self) -> Iterator[int | None]:
        if not self.inspector:
            yield None
            return
        self.path.mkdir(parents=True, exist_ok=True)
        folder = os.open(self.path, OPEN_DIRECTORY)
        try:
            fcntl.flock(folder, fcntl.LOCK_EX)
            with suppress(FileExistsError):
                marker = os.open(RETENTION_START, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode=0o600, dir_fd=folder)
                os.close(marker)
                self.started_retention = True
            yield folder
        finally:
            os.close(folder)

    def used(self, folder: int | None, name: str, *, created: bool = False) -> None:
        if folder is None:
            return
        export = os.open(name, OPEN_DIRECTORY, dir_fd=folder)
        try:
            os.utime(export)
        finally:
            os.close(export)
        if created and not self.started_retention:
            with suppress(OSError):
                _prune(folder)


def _prune(folder: int) -> None:
    start = os.stat(RETENTION_START, dir_fd=folder, follow_symlinks=False)
    if not stat.S_ISREG(start.st_mode):
        return
    now = time.time()
    for name in os.listdir(folder):
        with suppress(OSError):
            _prune_entry(folder, name, now, start.st_mtime)


def _prune_entry(folder: int, name: str, now: float, started: float) -> None:
    exported = EXPORT_NAME.fullmatch(name) is not None
    if not exported and not EXTRACT_NAME.fullmatch(name):
        return
    status = os.stat(name, dir_fd=folder, follow_symlinks=False)
    if not stat.S_ISDIR(status.st_mode):
        return
    modified = max(status.st_mtime, started) if exported else status.st_mtime
    retention = EXPORT_RETENTION if exported else DAY
    if now - modified > retention:
        _remove_tree(folder, name)


def _remove_tree(folder: int, name: str) -> None:
    try:
        shutil.rmtree(name, dir_fd=folder)
    except PermissionError:
        for _, _, _, directory in os.fwalk(name, dir_fd=folder, follow_symlinks=False):
            mode = stat.S_IMODE(os.fstat(directory).st_mode)
            if mode & stat.S_IRWXU != stat.S_IRWXU:
                os.fchmod(directory, mode | stat.S_IRWXU)
        shutil.rmtree(name, dir_fd=folder)
