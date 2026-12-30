from __future__ import annotations

import hashlib
import os
import shlex
import signal
import subprocess
import tarfile
import tempfile
import time
import unittest
from contextlib import suppress
from pathlib import Path
from unittest.mock import patch

from odoo_devkit import image_addons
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


class IdeCacheTest(unittest.TestCase):
    def setUp(self) -> None:
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.cache = self.home / ".cache" / image_addons.IDE_CACHE_DIRECTORY
        self.cache.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"HOME": str(self.home)}))
        os.environ.pop("XDG_CACHE_HOME", None)
        self.enterContext(patch.object(image_addons, "_docker", side_effect=self.build_archive))

    @staticmethod
    def build_archive(*arguments: str) -> None:
        output = Path(arguments[arguments.index("--output") + 1].split(",dest=", 1)[1])
        with tarfile.open(output, "w") as archive:
            root = archive.gettarinfo(str(output.parent), arcname=".")
            assert root is not None
            root.mtime = 0
            archive.addfile(root)
            archive.addfile(tarfile.TarInfo("source.py"))

    def path_for(self, label: str) -> Path:
        return self.cache / f"git-{hashlib.sha256(label.encode()).hexdigest()}"

    @staticmethod
    def old_folder(path: Path, *, age: int = image_addons.EXPORT_RETENTION + image_addons.DAY) -> Path:
        path.mkdir()
        (path / "source.py").touch()
        then = time.time() - age
        os.utime(path, (then, then))
        return path

    @staticmethod
    def export(path: Path) -> Path:
        return export_ide_sources(path, "FROM scratch\n", lambda root: (root / "source.py").is_file())

    def test_configured_cache_expires_only_old_managed_folders(self) -> None:
        stale = self.old_folder(self.path_for("stale"))
        used = self.old_folder(self.path_for("used"))
        foreign = self.old_folder(self.cache / "git-not-a-digest")
        interrupted = self.old_folder(self.cache / f"{image_addons.EXTRACT_PREFIX}abcdefgh", age=2 * image_addons.DAY)
        recent_export = self.old_folder(self.path_for("recent"), age=2 * image_addons.DAY)
        recent_extract = self.old_folder(self.cache / f"{image_addons.EXTRACT_PREFIX}ijklmnop", age=image_addons.DAY // 2)
        outside = self.old_folder(self.home / "outside")
        link = self.path_for("linked")
        link.symlink_to(outside, target_is_directory=True)

        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.home / ".cache")}):
            self.export(used)
            new = self.export(self.path_for("new"))
            self.export(self.path_for("other"))

        assert new.is_dir()
        assert not stale.exists()
        assert not interrupted.exists()
        assert (used / "source.py").is_file()
        assert foreign.is_dir()
        assert recent_export.is_dir()
        assert recent_extract.is_dir()
        assert link.is_symlink()
        assert (outside / "source.py").is_file()

    def test_configured_cache_location_can_be_a_symlink(self) -> None:
        stale = self.old_folder(self.path_for("stale"))
        moved = self.cache.rename(self.home / "relocated")
        self.cache.symlink_to(moved, target_is_directory=True)

        with patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.home / ".cache")}):
            self.export(self.path_for("new").resolve())

        assert self.cache.is_symlink()
        assert not stale.exists()

    def test_default_cache_keeps_old_exports(self) -> None:
        stale = self.old_folder(self.path_for("saved-project"))

        self.export(self.path_for("new"))

        assert (stale / "source.py").is_file()
