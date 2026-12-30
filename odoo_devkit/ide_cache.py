from __future__ import annotations

import fcntl
import os
import re
import shutil
import stat
import tempfile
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


@contextmanager
def _open_directory(path: Path | str, *, parent: int | None = None) -> Iterator[int]:
    folder = os.open(path, OPEN_DIRECTORY, dir_fd=parent)
    try:
        yield folder
    finally:
        os.close(folder)


class IdeCache:
    def __init__(self, path: Path, run: Path | None) -> None:
        self.path = path
        self.run = run
        self.started_retention = False

    @classmethod
    def for_project(cls, project: Path, cache_home: Path, path: Path) -> IdeCache:
        inspector = (
            cache_home.name == "prepared"
            and project.parent.parent == cache_home.parent / "runs"
            and Path.home() == project.parent / "home"
            and path == cache_home / IDE_CACHE_DIRECTORY
        )
        return cls(path, project.parent if inspector else None)

    @contextmanager
    def locked(self) -> Iterator[int | None]:
        if self.run is None:
            yield None
            return
        self.path.mkdir(parents=True, exist_ok=True)
        with _open_directory(self.path) as folder:
            fcntl.flock(folder, fcntl.LOCK_EX)
            with suppress(FileExistsError):
                marker = os.open(RETENTION_START, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode=0o600, dir_fd=folder)
                os.close(marker)
                self.started_retention = True
            yield folder

    @staticmethod
    def used(folder: int | None, name: str) -> None:
        if folder is not None:
            with _open_directory(name, parent=folder) as export:
                os.utime(export)

    def prune_before_build(self) -> None:
        if self.run is None or self.started_retention:
            return
        retired: list[str] = []
        with _open_directory(self.path) as folder:
            with suppress(OSError):
                self._retire_expired(folder, self.run, retired)
            for name in retired:
                with suppress(OSError):
                    _remove_tree(folder, name)

    def _retire_expired(self, folder: int, run: Path, retired: list[str]) -> None:
        with _open_directory(run.parent.parent) as inspector, _open_directory("runs", parent=inspector) as runs:
            fcntl.flock(inspector, fcntl.LOCK_EX | fcntl.LOCK_NB)
            if _another_inspection_is_running(runs, run.name):
                return
            fcntl.flock(folder, fcntl.LOCK_EX)
            try:
                start = os.stat(RETENTION_START, dir_fd=folder, follow_symlinks=False)
                if not stat.S_ISREG(start.st_mode):
                    return
                now = time.time()
                for name in os.listdir(folder):
                    with suppress(OSError):
                        if _expired(folder, name, now, start.st_mtime):
                            retired.append(self._move_to_extract(folder, name))
            finally:
                fcntl.flock(folder, fcntl.LOCK_UN)

    def _move_to_extract(self, folder: int, name: str) -> str:
        staging = Path(tempfile.mkdtemp(prefix=EXTRACT_PREFIX, dir=self.path)).name
        with _open_directory(staging, parent=folder) as target:
            os.rename(name, "retired", src_dir_fd=folder, dst_dir_fd=target)
        return staging


def _another_inspection_is_running(runs: int, own_run: str) -> bool:
    for name in os.listdir(runs):
        if name == own_run:
            continue
        try:
            with _open_directory(name, parent=runs) as run:
                fcntl.flock(run, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except (FileNotFoundError, NotADirectoryError):
            continue
        except BlockingIOError:
            return True
    return False


def _expired(folder: int, name: str, now: float, started: float) -> bool:
    exported = EXPORT_NAME.fullmatch(name) is not None
    if not exported and not EXTRACT_NAME.fullmatch(name):
        return False
    status = os.stat(name, dir_fd=folder, follow_symlinks=False)
    if not stat.S_ISDIR(status.st_mode):
        return False
    modified = max(status.st_mtime, started) if exported else status.st_mtime
    retention = EXPORT_RETENTION if exported else DAY
    return now - modified > retention


def _remove_tree(folder: int, name: str) -> None:
    try:
        shutil.rmtree(name, dir_fd=folder)
    except PermissionError:
        for _, _, _, directory in os.fwalk(name, dir_fd=folder, follow_symlinks=False):
            mode = stat.S_IMODE(os.fstat(directory).st_mode)
            if mode & stat.S_IRWXU != stat.S_IRWXU:
                os.fchmod(directory, mode | stat.S_IRWXU)
        shutil.rmtree(name, dir_fd=folder)
