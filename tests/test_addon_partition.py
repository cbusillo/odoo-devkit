from __future__ import annotations

import importlib.util
import io
import json
import os
import shutil
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import ModuleType
from typing import cast
from unittest.mock import Mock, patch
from urllib.parse import urlsplit
from zipfile import ZipFile

import requests

from odoo_devkit.addon_shards import runner
from odoo_devkit.addon_shards.history import read_timing_history, timings_from_archive
from odoo_devkit.addon_shards.inventory import Inventory, read_inventory, split_classes
from odoo_devkit.addon_shards.resources import worker_capacity
from odoo_devkit.addon_shards.runner import ParallelRun
from odoo_devkit.addon_shards.suite import SuiteFinder, select_worker_suite


class AddonPartitionTests(unittest.TestCase):
    def test_reopening_clone_never_repeats_at_install(self) -> None:
        module = ModuleType("odoo.tests.loader")
        module.make_suite = lambda names, position: list(names)
        select_worker_suite(module)
        for part, expected in (("seed", ["example"]), ("0", []), ("1", [])):
            with self.subTest(part=part), patch.dict(os.environ, ADDON_TEST_PART=part):
                self.assertEqual(module.make_suite(["example"], "at_install"), expected)

    def test_frozen_browser_starts_again_and_a_dead_browser_reaches_odoo(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            Path(temporary, "common.py").write_text(
                "import unittest\n"
                "CHECK_BROWSER_SLEEP = 0.01\n"
                "_preexec = None\n"
                "class ChromeBrowser:\n"
                "    def _spawn_chrome(self, command):\n"
                "        raise unittest.SkipTest('Failed to detect chrome devtools port')\n"
            )
            spec = SuiteFinder.find_spec("odoo.tests.common", [temporary])
            assert spec
            assert spec.loader
            common = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(common)
            profile, tries = Path(temporary, "profile"), Path(temporary, "tries")
            browser = common.ChromeBrowser()
            browser.user_data_dir, browser._logger, browser.read_log = str(profile), Mock(), lambda: b"frozen"
            freeze = f"echo try >> {tries}; touch {profile}/stale; sleep 30"
            start_second = f"[ -e {tries} ] && printf '9222\\n/x' > {profile}/DevToolsActivePort; {freeze}"
            with patch("odoo_devkit.addon_shards.suite.BROWSER_START_SECONDS", 0.5):
                profile.mkdir()
                process, port = browser._spawn_chrome(["/bin/sh", "-c", start_second])
                self.addCleanup(process.wait)
                self.addCleanup(process.kill)
                self.assertEqual(port, 9222)
                self.assertEqual(tries.read_text().count("try"), 2)
                tries.unlink()
                (profile / "DevToolsActivePort").unlink()
                with self.assertRaises(unittest.SkipTest):
                    browser._spawn_chrome(["/bin/sh", "-c", freeze])
            self.assertEqual(tries.read_text().count("try"), 2)
            self.assertEqual(list(profile.iterdir()), [])

    def test_equal_counts_do_not_hide_a_browser_skip(self) -> None:
        native = "odoo.addons.example.tests.test_js"
        wrapper = f"{native}.WebSuite.test_js.browser"
        lines = [
            "odoo.service.server: Starting post tests",
            f"{native}: Starting WebSuite.test_js ...",
            f"{wrapper}: [HOOT] Starting test suites",
            f'{wrapper}: [HOOT] Running test "@example/works"',
            f"{wrapper}: [HOOT] Passed 1 test (2 assertions)",
            f"{wrapper}: [HOOT] Test suite succeeded",
            "odoo.service.server: 1 post-tests in 1s",
            "odoo.tests.result: 0 failed, 0 error(s) of 1 tests when loading database 'ci'",
        ]

        def render(messages: list[str]) -> str:
            return "\n".join(f"2026-01-01 00:00:00,000 1 INFO ci {message}" for message in messages)

        self.assertEqual(len(read_inventory(render(lines)).hoot), 1)
        for reason in ("no browser", ""):
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                read_inventory(render([*lines[:2], f"{native}: skipped WebSuite.test_js : {reason}", *lines[-2:]]))
        with self.assertRaises(ValueError):
            read_inventory(render([line for line in lines if "suite succeeded" not in line]))

    def test_class_split_preserves_phase_and_methods(self) -> None:
        prefix = "odoo.addons.example.tests.test_cases"
        messages = [
            f"{prefix}: Starting Install.test_once ...",
            "odoo.service.server: Starting post tests",
            f"{prefix}: Starting Heavy.test_one ...",
            f"{prefix}: Starting Heavy.test_two ...",
            f"{prefix}: Starting Other.test_three ...",
            "odoo.service.server: 3 post-tests in 30s",
            "odoo.tests.result: 0 failed, 0 error(s) of 4 tests when loading database 'ci'",
        ]
        log = "\n".join(f"2026-01-01 00:00:{i:02d},000 1 INFO ci {line}" for i, line in enumerate(messages))
        inventory = read_inventory(log)
        groups = split_classes(inventory.post_install, 2)
        self.assertCountEqual(groups, [inventory.post_install[:2], inventory.post_install[2:]])
        self.assertEqual(len(inventory.at_install), 1)
        assert sorted(split_classes(inventory.post_install, 4)) == sorted(groups)
        assert split_classes(inventory.post_install[:2], 4) == [inventory.post_install[:2]]
        assert not split_classes([], 4)

    @staticmethod
    def test_worker_capacity_respects_affinity_ancestor_quotas_and_memory() -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            proc, cgroups = root / "proc", root / "cgroups"
            (proc / "self").mkdir(parents=True)
            group = cgroups / "job/docker"
            group.mkdir(parents=True)
            (proc / "self/cgroup").write_text("0::/job/docker\n")
            (proc / "meminfo").write_text("MemAvailable:   16777216 kB\n")
            (group / "cpu.max").write_text("max 100000")
            (group.parent / "cpu.max").write_text("800000 100000")
            (group.parent / "memory.max").write_text(str(16 * 1024**3))
            (group.parent / "memory.current").write_text(str(2 * 1024**3))

            with patch.object(os, "sched_getaffinity", return_value=set(range(56)), create=True) as affinity:
                assert worker_capacity(proc, cgroups) == 4
                (group.parent / "cpu.max").write_text("750000 100000")
                assert worker_capacity(proc, cgroups) == 3
                affinity.return_value = {0, 1, 2, 3}
                assert worker_capacity(proc, cgroups) == 2
                (group.parent / "memory.current").write_text(str(12 * 1024**3))
                assert worker_capacity(proc, cgroups) == 1

    @staticmethod
    def test_hybrid_controller_limits_override_the_unified_process_path() -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            proc, cgroups = root / "proc", root / "cgroups"
            (proc / "self").mkdir(parents=True)
            (proc / "self/cgroup").write_text("0::/job\n4:cpu,cpuacct:/job\n5:memory:/job\n")
            (proc / "meminfo").write_text("MemAvailable:   16777216 kB\n")
            cpu, memory = cgroups / "cpu/job", cgroups / "memory/job"
            cpu.mkdir(parents=True)
            memory.mkdir(parents=True)
            (cpu / "cpu.cfs_quota_us").write_text("400000")
            (cpu / "cpu.cfs_period_us").write_text("100000")
            (memory / "memory.limit_in_bytes").write_text(str(8 * 1024**3))
            (memory / "memory.usage_in_bytes").write_text(str(4 * 1024**3))
            (memory / "memory.stat").write_text(f"total_inactive_file {2 * 1024**3}\n")
            with patch.object(os, "sched_getaffinity", return_value=set(range(56)), create=True):
                assert worker_capacity(proc, cgroups) == 2
                (memory / "memory.stat").unlink()
                assert worker_capacity(proc, cgroups) == 1

    def test_prior_worker_log_moves_a_slow_class_to_its_own_worker(self) -> None:
        logger = "odoo.addons.example.tests"
        lines = [
            ("00", "odoo.service.server: Starting post tests"),
            ("10", f"{logger}: Starting Alpha.test_first ..."),
            ("11", f"{logger}: Starting Alpha.test_second ..."),
            ("12", f"{logger}: Starting Beta.test_fast ..."),
            ("13", f"{logger}: Starting Zulu.test_slow ..."),
            ("43", "odoo.service.server: 4 post-tests in 43s"),
            ("44", "odoo.tests.result: 0 failed, 0 error(s) of 4 tests when loading database 'ci'"),
        ]
        log = "\n".join(f"2026-01-01 00:00:{seconds},000 1 INFO ci {message}" for seconds, message in lines)
        tests = read_inventory(log).post_install
        tests.append("example.tests.New.test_new")
        self.assertGreater(len(next(group for group in split_classes(tests, 2) if tests[3] in group)), 1)
        evidence = io.BytesIO()
        addons, version = ["example"], "20.0"
        with ZipFile(evidence, "w") as archive:
            archive.writestr("shards/0.log", log)
            archive.writestr("shards/0-exits.json", json.dumps({"0": 0}))
            archive.writestr("result.json", json.dumps({"state": "passed", "addons": addons, "odoo_version": version}))
        with ZipFile(evidence) as archive:
            timings = timings_from_archive(archive, addons, version)
            with self.assertRaises(ValueError):
                timings_from_archive(archive, ["other"], version)
        self.assertCountEqual(split_classes(tests, 2, timings), [[tests[3]], tests[:3] + tests[4:]])

    @staticmethod
    def test_timing_history_uses_existing_addon_artifacts_and_falls_back_without_access() -> None:
        variables = {
            "ADDON_CI_HISTORY_TOKEN": "fixture",
            "GITHUB_API_URL": "https://invalid.example",
            "GITHUB_REPOSITORY": "owner/repo",
            "GITHUB_RUN_ID": "2",
        }
        artifact = {
            "id": 60,
            "name": "addon-test-evidence",
            "expired": False,
            "size_in_bytes": 1024,
            "workflow_run": {"id": 1, "head_repository_id": 1, "repository_id": 1},
        }
        with patch.dict(os.environ, variables, clear=True), patch.object(requests, "get") as get:
            get.return_value.json.return_value = {"artifacts": [artifact]}
            with (
                patch("odoo_devkit.addon_shards.history.ZipFile"),
                patch("odoo_devkit.addon_shards.history.timings_from_archive", return_value={"example.Case": 1.0}),
            ):
                assert read_timing_history(["example"], "20.0") == {"example.Case": 1.0}
            assert get.call_args.args[0].endswith(f"/{artifact['id']}/zip")
            get.reset_mock()
            get.return_value.raise_for_status.side_effect = requests.HTTPError(response=Mock(status_code=403))
            assert not read_timing_history(["example"], "20.0")
            get.assert_called_once()
            get.reset_mock()
            with patch.dict(os.environ, ADDON_CI_HISTORY_TOKEN=""):
                assert not read_timing_history(["example"], "20.0")
            get.assert_not_called()

    @staticmethod
    def test_job_capacity_limits_the_nested_container() -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            settings = {"capacity": 2, "method_seconds": {"example.Case": 1.0}}
            (root / "settings.json").write_text(json.dumps(settings))
            evidence = root / "evidence"
            with (
                patch.object(runner, "__file__", str(root / "addon_shards/runner.py")),
                patch.object(runner, "EVIDENCE", evidence),
                patch.object(runner, "worker_capacity", return_value=4),
                patch.object(runner, "ParallelRun") as parallel,
            ):
                parallel.return_value.groups = [["example.ATest.test_a"], ["example.BTest.test_b"]]
                parallel.return_value.run.return_value = 2
                runner.main()
            assert parallel.call_args.args[1] == settings["capacity"]
            parallel.return_value.run.assert_called_once_with(settings["method_seconds"])
            assert json.loads((evidence / "counts.json").read_text())["post_install_workers"] == 2

    @staticmethod
    def test_seed_with_only_at_install_tests_finishes_without_clones() -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            args = ["--database", "ci", "--data-dir", str(root), "--limit-time-real", "60", "--db_host", "db", "--db_user", "odoo"]
            run = ParallelRun(args, 4, root)
            (root / "selection.json").write_text('{"tests": []}')
            with (
                patch.object(run, "run_parts", return_value={"seed": Inventory(at_install=["example.Case.test_install"])}) as parts,
                patch.object(run, "postgres") as postgres,
                patch.object(run, "query", return_value=["postgres", "ci"]),
            ):
                assert run.run() == 1
            parts.assert_called_once_with(["seed"])
            postgres.assert_not_called()

    def test_four_workers_launch_with_isolated_databases_files_ports_and_urls(self) -> None:
        methods = [f"example.tests.Case{i}.test_native" for i in range(7)]
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            seed_url = "http://localhost:8069"
            url_keys = ("report.url", "web.base.url")
            with closing(sqlite3.connect(root / "ci.sqlite3")) as seed, seed:
                seed.execute("CREATE TABLE ir_config_parameter (key TEXT PRIMARY KEY, value TEXT)")
                seed.executemany("INSERT INTO ir_config_parameter VALUES (?, ?)", [(key, seed_url) for key in url_keys])
            data = root / "data"
            (data / "filestore/ci").mkdir(parents=True)
            (data / "filestore/ci/attachment").write_bytes(b"seed")
            args = [
                "--database",
                "ci",
                "--data-dir",
                str(data),
                "--limit-time-real",
                "60",
                "--db_host",
                "db",
                "--db_user",
                "odoo",
                "--init",
                "example",
            ]
            run = ParallelRun(args, 4, root)
            suite_loader = ModuleType("odoo.tests.loader")
            tests = [Mock(spec=unittest.TestCase) for _ in methods]
            for test, name in zip(tests, methods, strict=True):
                test.id.return_value = f"odoo.addons.{name}"
            suite_loader.make_suite = lambda names, position: unittest.TestSuite(tests if names == ["example"] else [])
            select_worker_suite(suite_loader)
            executed: list[str] = []
            ports = set()
            databases = set()
            temp_dirs = set()

            def postgres(program: str, *command_args: str, sql_input: str | None = None) -> None:
                database_path = root / f"{command_args[-1]}.sqlite3"
                if program == "createdb":
                    shutil.copyfile(root / f"{command_args[1]}.sqlite3", database_path)
                if program == "psql" and sql_input is not None:
                    variable = next(arg.removeprefix("--set=") for arg in command_args if arg.startswith("--set="))
                    parameter_name, _, value = variable.partition("=")
                    with closing(sqlite3.connect(database_path)) as clone, clone:
                        clone.execute(sql_input.replace(f":'{parameter_name}'", f":{parameter_name}"), {parameter_name: value})

            def launch(argv: list[str], *, env: dict[str, str], **_: object) -> Mock:
                part = env["ADDON_TEST_PART"]
                with patch.dict(os.environ, env):
                    suite = cast(
                        list[unittest.TestCase], list(suite_loader.make_suite(["example"] if part == "seed" else [], "post_install"))
                    )
                if part == "seed":
                    self.assertEqual(suite, [])
                else:
                    self.assertTrue(suite)
                    executed.extend(case.id().removeprefix("odoo.addons.") for case in suite)
                    self.assertNotIn("--init", argv)
                    db = argv[argv.index("--database") + 1]
                    self.assertNotEqual(db, run.seed)
                    databases.add(db)
                    port = argv[argv.index("--http-port") + 1]
                    ports.add(port)
                    with closing(sqlite3.connect(root / f"{db}.sqlite3")) as clone_db:
                        parameters = dict(clone_db.execute("SELECT key, value FROM ir_config_parameter"))
                    for key in url_keys:
                        self.assertEqual(urlsplit(parameters[key]).port, int(port), f"shard {part} {key}")
                    temp_dirs.add(env["TMPDIR"])
                    clone = Path(argv[argv.index("--data-dir") + 1]) / "filestore" / db / "attachment"
                    self.assertEqual(clone.read_bytes(), b"seed")
                    clone.write_text(part)
                process = Mock()
                process.poll.return_value = process.wait.return_value = 0
                return process

            with (
                patch.object(subprocess, "Popen", side_effect=launch),
                patch.object(run, "validate", return_value=Inventory()),
                patch.object(run, "postgres", side_effect=postgres) as postgres_mock,
                patch.object(run, "query", return_value=["postgres", "ci"]),
                patch("odoo_devkit.addon_shards.runner.EVIDENCE", root),
            ):
                self.assertEqual(run.run(), len(methods))
            self.assertEqual(len(databases), 4)
            self.assertEqual(len(ports), len(databases))
            self.assertEqual(len(temp_dirs), len(databases))
            self.assertCountEqual(executed, methods)
            self.assertEqual((data / "filestore/ci/attachment").read_bytes(), b"seed")
            for database in databases:
                postgres_mock.assert_any_call("createdb", "-T", "ci", database)
                postgres_mock.assert_any_call("dropdb", "--force", database)
