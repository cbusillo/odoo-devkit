from __future__ import annotations

import os
import shlex
import signal
import subprocess
import tempfile
import time
import unittest
from contextlib import suppress
from pathlib import Path
from unittest.mock import patch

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
                    assert progress in str(failure)
                assert not destination.exists()
            finally:
                stop_fixture_child(child_pid_file)
