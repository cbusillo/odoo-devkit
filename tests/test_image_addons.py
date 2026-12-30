from __future__ import annotations

import fcntl
import hashlib
import os
import shlex
import signal
import subprocess
import tarfile
import tempfile
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from pathlib import Path
from threading import Event
from unittest.mock import patch

from odoo_devkit import ide_cache, image_addons
from odoo_devkit.ide_cache import DAY, EXPORT_RETENTION, EXTRACT_PREFIX, IDE_CACHE_DIRECTORY, RETENTION_START, IdeCache
from odoo_devkit.image_addons import export_ide_sources


def process_is_running(pid: int) -> bool:
    result = subprocess.run(  # noqa: S603
        ["/bin/ps", "-o", "stat=", "-p", str(pid)], capture_output=True, text=True, check=False
    )
    status = result.stdout.strip()
    return bool(status) and not status.startswith("Z")


def stop_fixture_child(pid_file: Path) -> None:
    if pid_file.exists():
        pid = int(pid_file.read_text())
        if process_is_running(pid):
            with suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)


class ImageAddonExportTest(unittest.TestCase):
    def test_rejected_tar_member_leaves_no_export(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "sources"
            link_name = "outside-source-link"

            def build_archive(*arguments: str) -> None:
                output = arguments[arguments.index("--output") + 1]
                path = Path(output.split(",dest=", 1)[1])
                link = path.with_name(link_name)
                link.symlink_to("/outside")
                with tarfile.open(path, "w") as archive:
                    archive.addfile(tarfile.TarInfo("__manifest__.py"))
                    archive.add(link, arcname=link.name)

            with patch.object(image_addons, "_docker", side_effect=build_archive):
                try:
                    export_ide_sources(destination, "FROM scratch\n", lambda root: (root / "__manifest__.py").is_file())
                except ValueError as error:
                    message = str(error)
                else:
                    self.fail("Expected the export to reject the absolute link")

            assert link_name in message
            assert not destination.exists()
            assert list(destination.parent.iterdir()) == []

    def test_failed_export_reports_docker_error_on_last_line(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            docker = root / "docker"
            progress = "#7 exporting files"
            reason = "ERROR: export failed: no space left on device"
            details = "View build details: docker-desktop://dashboard/build/example"
            docker.write_text(
                f"#!/bin/sh\nprintf '%s\n' {shlex.quote(progress)} {shlex.quote(reason)} '' {shlex.quote(details)} >&2\nexit 1\n"
            )
            docker.chmod(0o755)

            with patch.dict(os.environ, {"PATH": f"{root}{os.pathsep}{os.environ['PATH']}"}):
                try:
                    export_ide_sources(root / "sources", "FROM scratch\n", Path.is_dir)
                except ValueError as error:
                    lines = str(error).splitlines()
                else:
                    self.fail("Expected Docker to fail the export")

            assert progress in lines[:-1]
            assert details in lines[:-1]
            assert reason in lines[-1]

    def test_export_timeout_stops_buildx_child_and_reports_its_progress(self) -> None:
        self.check_export_cleanup(cancel=False)

    def test_export_cancel_stops_buildx_child(self) -> None:
        self.check_export_cleanup(cancel=True)

    def check_export_cleanup(self, *, cancel: bool) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            child_pid_file = root / "buildx.pid"
            pending_pid_file = shlex.quote(str(root / "buildx.pending"))
            progress = "#7 exporting to client directory"
            docker = root / "docker"
            docker.write_text(
                f"#!/bin/sh\nsleep 30 &\nprintf '%s\\n' \"$!\" > {pending_pid_file}\n"
                f"printf '%s\\n' {shlex.quote(progress)} >&2\n"
                f"mv {pending_pid_file} {shlex.quote(str(child_pid_file))}\nwait\n"
            )
            docker.chmod(0o755)
            destination = root / "sources"
            communicate = subprocess.Popen.communicate

            def expire_export(process: subprocess.Popen[str], timeout: float | None = None, **kwargs: str | None) -> tuple[str, str]:
                if timeout is not None:
                    ready_deadline = time.monotonic() + 5
                    while not child_pid_file.exists() and time.monotonic() < ready_deadline:
                        time.sleep(0.02)
                    assert child_pid_file.exists(), "The export fixture never started"
                    if cancel:
                        raise KeyboardInterrupt
                return communicate(process, kwargs.get("input"), timeout=min(timeout, 1) if timeout is not None else None)

            try:
                with (
                    patch.dict(os.environ, {"PATH": f"{root}{os.pathsep}{os.environ['PATH']}"}),
                    patch.object(subprocess.Popen, "communicate", expire_export),
                ):
                    try:
                        export_ide_sources(destination, "FROM scratch\n", Path.is_dir)
                    except (ValueError, KeyboardInterrupt) as error:
                        failure = error
                    else:
                        self.fail("Expected the export to time out")

                child_pid = int(child_pid_file.read_text())
                deadline = time.monotonic() + 2
                while process_is_running(child_pid) and time.monotonic() < deadline:
                    time.sleep(0.02)
                assert not process_is_running(child_pid), f"Export child {child_pid} survived cleanup"
                if cancel:
                    assert isinstance(failure, KeyboardInterrupt)
                else:
                    assert isinstance(failure.__cause__, subprocess.TimeoutExpired)
                    lines = str(failure).splitlines()
                    assert progress in lines[:-1]
                    assert "timed out" in lines[-1]
                assert not destination.exists()
            finally:
                stop_fixture_child(child_pid_file)


class InspectorCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cache_home = self.root / "prepared"
        self.project = self.root / "runs" / "test-run" / "project"
        self.path = self.cache_home / IDE_CACHE_DIRECTORY
        self.path.mkdir(parents=True)
        self.project.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.project.parent / "home")}))
        self.enterContext(patch.object(image_addons, "_docker", side_effect=self.build_archive))

    @staticmethod
    def build_archive(*arguments: str) -> None:
        output = arguments[arguments.index("--output") + 1]
        with tarfile.open(output.split(",dest=", 1)[1], "w") as archive:
            archive.addfile(tarfile.TarInfo("source.py"))

    def cache(self) -> IdeCache:
        return IdeCache.for_project(self.project, self.cache_home, self.path)

    def export(self, name: str, cache: IdeCache) -> Path:
        return export_ide_sources(self.path / name, "FROM scratch\n", lambda path: (path / "source.py").is_file(), cache=cache)

    @staticmethod
    def git_name(label: str) -> str:
        return f"git-{hashlib.sha256(label.encode()).hexdigest()}"

    @staticmethod
    def age(path: Path, seconds: int) -> None:
        then = time.time() - seconds
        os.utime(path, (then, then), follow_symlinks=False)

    def fixture(self, name: str, age: int) -> Path:
        folder = self.path / name
        folder.mkdir()
        (folder / "source.py").touch()
        self.age(folder, age)
        return folder

    def test_first_preparation_keeps_existing_exports_and_next_build_uses_grace_period(self) -> None:
        old = self.fixture(self.git_name("legacy"), EXPORT_RETENTION + DAY)
        interrupted = self.fixture(f"{EXTRACT_PREFIX}abcdefgh", 2 * DAY)

        first = self.cache()
        self.export(self.git_name("first"), first)
        self.export(self.git_name("first-other"), first)
        assert old.is_dir()
        assert interrupted.is_dir()

        self.export(self.git_name("next"), self.cache())
        assert old.is_dir()
        assert not interrupted.exists()

    def test_new_export_prunes_only_stale_managed_directories(self) -> None:
        old = self.fixture(self.git_name("retired"), EXPORT_RETENTION + DAY)
        used = self.fixture(self.git_name("used"), EXPORT_RETENTION + DAY)
        foreign = self.fixture(f"{self.git_name('foreign')}-extra", EXPORT_RETENTION + DAY)
        recent_extract = self.fixture(f"{EXTRACT_PREFIX}ijklmnop", DAY // 2)
        unrelated_extract = self.fixture(f"{EXTRACT_PREFIX}notes", 2 * DAY)
        foreign_file = self.path / self.git_name("file")
        foreign_file.touch()
        target = self.root / "outside"
        target.mkdir()
        readable = target / "keep.txt"
        readable.touch()
        (old / "nested-link").symlink_to(target, target_is_directory=True)
        read_only = old / "read-only"
        read_only.mkdir()
        (read_only / "source.py").touch()
        read_only.chmod(0o500)

        def restore_permissions() -> None:
            if read_only.exists():
                read_only.chmod(0o700)

        self.addCleanup(restore_permissions)
        self.age(old, EXPORT_RETENTION + DAY)
        link = self.path / self.git_name("linked")
        link.symlink_to(target, target_is_directory=True)

        self.export(used.name, self.cache())
        self.age(self.path / RETENTION_START, EXPORT_RETENTION + DAY)
        self.export(self.git_name("new"), self.cache())

        assert not old.exists()
        assert used.is_dir()
        assert foreign.is_dir()
        assert recent_extract.is_dir()
        assert unrelated_extract.is_dir()
        assert foreign_file.is_file()
        assert link.is_symlink()
        assert readable.is_file()

    def test_interactive_project_never_expires_copies(self) -> None:
        stale = self.fixture(self.git_name("saved-project"), EXPORT_RETENTION + DAY)
        self.export(self.git_name("initialize"), self.cache())
        self.age(self.path / RETENTION_START, EXPORT_RETENTION + DAY)

        interactive = IdeCache.for_project(self.root / "checkout", self.cache_home, self.path)
        self.export(self.git_name("interactive"), interactive)

        assert stale.is_dir()

    def test_interrupted_removal_leaves_a_clean_cache_miss(self) -> None:
        stale = self.fixture(self.git_name("retired"), EXPORT_RETENTION + DAY)
        self.export(self.git_name("initialize"), self.cache())
        self.age(self.path / RETENTION_START, EXPORT_RETENTION + DAY)

        def fail_partway(_folder: int, staging: str) -> None:
            source = self.path / staging / "retired" / "source.py"
            source.unlink()
            message = "fixture removal failure"
            raise OSError(message)

        with patch.object(ide_cache, "_remove_tree", side_effect=fail_partway) as remove:
            assert self.export(self.git_name("new"), self.cache()).is_dir()
        remove.assert_called_once()
        assert not stale.exists()
        assert (self.export(stale.name, self.cache()) / "source.py").is_file()

    def test_concurrent_preparations_leave_exports_available_to_an_older_devkit(self) -> None:
        current = self.fixture(self.git_name("reused"), EXPORT_RETENTION + DAY)
        unused = self.fixture(self.git_name("unused"), EXPORT_RETENTION + DAY)
        self.export(self.git_name("initialize"), self.cache())
        self.age(self.path / RETENTION_START, EXPORT_RETENTION + DAY)
        older_run = self.project.parent.with_name("older-run")
        older_run.mkdir()
        building = Event()
        finish = Event()

        def build_when_reused(*arguments: str) -> None:
            building.set()
            assert finish.wait(5), "The cache hit did not complete during the other build"
            self.build_archive(*arguments)

        run = os.open(older_run, os.O_RDONLY | os.O_DIRECTORY)
        try:
            fcntl.flock(run, fcntl.LOCK_SH)
            with (
                patch.object(image_addons, "_docker", side_effect=build_when_reused),
                ThreadPoolExecutor(max_workers=2) as workers,
            ):
                new = workers.submit(self.export, self.git_name("new"), self.cache())
                try:
                    assert building.wait(5), "The cache miss did not start building"
                    assert (current / "source.py").is_file()
                    reused = workers.submit(self.export, current.name, self.cache()).result(timeout=5)
                finally:
                    finish.set()
                assert new.result(timeout=5).is_dir()
            assert unused.is_dir()
        finally:
            os.close(run)

        self.export(self.git_name("after-older-run"), self.cache())
        assert (reused / "source.py").is_file()
        assert not unused.exists()
