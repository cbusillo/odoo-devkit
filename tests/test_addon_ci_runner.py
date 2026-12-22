from __future__ import annotations

import fcntl
import io
import os
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from threading import Event, Thread
from unittest.mock import patch

from odoo_devkit import addon_ci, addon_ci_runner
from tests.git_fixture import commit_fixture_repository, init_fixture_repository


def make_locks(root: Path) -> Path:
    lock_dir = root / "existing-queue"
    lock_dir.mkdir()
    (lock_dir / "slots").write_text("2")
    for name in ("queue.lock", "slot-0.lock", "slot-1.lock"):
        (lock_dir / name).touch()
    return lock_dir


class AddonRunnerTests(unittest.TestCase):
    @staticmethod
    def test_runner_without_configuration_fails_before_docker_or_transport() -> None:
        with (
            patch.dict(os.environ, clear=True),
            patch.object(subprocess, "Popen") as popen,
            patch("sys.stderr", new_callable=io.StringIO) as stderr,
        ):
            status = 0
            try:
                addon_ci.main(["--runner", "--image", "fixture", "--addons-root", ".", "--output", "unused"])
            except SystemExit as error:
                status = error.code
        assert status != 0
        assert addon_ci_runner.CONFIG_ENV in stderr.getvalue()
        popen.assert_not_called()

    def test_existing_slot_blocks_admission_and_all_slots_stay_locked_through_run(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            lock_dir = make_locks(Path(temporary))
            entered, released, cancel = Event(), Event(), Event()

            def run() -> None:
                with addon_ci_runner.lock_runner(lock_dir, cancel):
                    entered.set()
                    released.wait(5)

            with (lock_dir / "slot-1.lock").open("rb") as legacy:
                fcntl.flock(legacy, fcntl.LOCK_EX)
                job = Thread(target=run)
                job.start()
                assert not entered.wait(0.4)
            try:
                assert entered.wait(5)
                for index in range(2):
                    with (lock_dir / f"slot-{index}.lock").open("rb") as slot:
                        try:
                            fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except BlockingIOError:
                            continue
                        self.fail(f"legacy slot {index} was available during the suite")
            finally:
                released.set()
                cancel.set()
                job.join(6)
            assert not job.is_alive()
            with (lock_dir / "slot-1.lock").open("rb") as slot:
                fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)

    @staticmethod
    def test_sparse_checkout_supplies_only_materialized_tracked_files() -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary).resolve()
            init_fixture_repository(root)
            for addon in ("selected", "omitted"):
                (root / addon).mkdir()
                (root / addon / "__manifest__.py").write_text("{}")
            commit_fixture_repository(root)
            subprocess.run(["git", "-C", str(root), "sparse-checkout", "set", "selected"], check=True)  # noqa: S603, S607
            assert not (root / "omitted").exists()
            with tarfile.open(fileobj=io.BytesIO(), mode="w") as bundle:
                addon_ci_runner.add_tracked_tree(bundle, root, "support")
                assert bundle.getnames() == ["support/selected/__manifest__.py"]
                (root / "untracked").touch()
                message = ""
                try:
                    addon_ci_runner.add_tracked_tree(bundle, root, "support")
                except ValueError as error:
                    message = str(error)
                assert "untracked" in message

    def test_suite_failure_and_client_disconnect_remove_guest_workspace(self) -> None:
        fixture = """
import subprocess
import sys
from pathlib import Path
from threading import Event

def main(argv: list[str], *, cached_database: str, canceled: Event) -> None:
    marker = Path(argv[0])
    marker.write_text(str(Path.cwd()))
    scratch = Path("owned-workload-state")
    scratch.touch()
    output = Path("output")
    output.mkdir()
    (output / "result.json").write_text(argv[1])
    subprocess.run([sys.executable, "-c", "print('child stdout')"], check=True)
    try:
        if argv[1] == "fail":
            raise ValueError("fixture suite failed")
        if canceled.wait(10):
            raise InterruptedError
        raise RuntimeError("fixture did not see disconnect")
    finally:
        scratch.unlink()
        marker.with_suffix(".cleaned").touch()
"""
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            lock_dir = make_locks(root)
            payload = io.BytesIO()
            with tarfile.open(fileobj=payload, mode="w") as bundle:
                bundle.addfile(tarfile.TarInfo("odoo_devkit/__init__.py"))
                source = fixture.encode()
                info = tarfile.TarInfo("odoo_devkit/addon_ci.py")
                info.size = len(source)
                bundle.addfile(info, io.BytesIO(source))
            for mode, expected_code in (("fail", 1), ("disconnect", 130)):
                with self.subTest(mode=mode):
                    marker = root / mode
                    job = [
                        sys.executable,
                        str(addon_ci_runner.__file__),
                        str(lock_dir),
                        str(payload.tell()),
                        "cached",
                        str(marker),
                        mode,
                    ]
                    with (
                        tempfile.TemporaryFile() as evidence,
                        subprocess.Popen(job, stdin=subprocess.PIPE, stdout=evidence, stderr=subprocess.PIPE) as process,  # noqa: S603
                    ):
                        assert process.stdin is not None
                        assert process.stderr is not None
                        process.stdin.write(payload.getvalue())
                        process.stdin.flush()
                        deadline = time.monotonic() + 5
                        while not marker.exists() and process.poll() is None and time.monotonic() < deadline:
                            time.sleep(0.02)
                        if mode == "disconnect":
                            process.stdin.close()
                        assert process.wait(timeout=12) == expected_code, process.stderr.read().decode()
                        assert "child stdout" in process.stderr.read().decode()
                        evidence.seek(0)
                        with tarfile.open(fileobj=evidence, mode="r") as results:
                            result = results.extractfile("./result.json")
                            assert result is not None
                            assert result.read().decode() == mode
                    assert marker.with_suffix(".cleaned").is_file()
                    assert not Path(marker.read_text()).exists()
                    with (lock_dir / "slot-0.lock").open("rb") as slot:
                        fcntl.flock(slot, fcntl.LOCK_EX | fcntl.LOCK_NB)
