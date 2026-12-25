import base64
import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from threading import Event
from typing import Any, TextIO
from unittest.mock import patch

from odoo_devkit import addon_ci
from odoo_devkit.addon_ci import command, discover_addons, fetch_source, test_result
from odoo_devkit.addon_ci_runner import RunnerSlot
from odoo_devkit.base_python import BasePythonCatalog
from odoo_devkit.dependency_workspace import derive_base_python_lock
from tests.git_fixture import commit_fixture_repository, init_fixture_repository


class AddonCiTests(unittest.TestCase):
    def test_tenant_preparation_uses_workspace_python_with_a_broader_ci_range(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name in ("runtime-python", "addon-tests"):
                catalog = root / "docker" / name
                catalog.mkdir(parents=True)
                (catalog / "pyproject.toml").write_text('[project]\nrequires-python=">=3.13,<3.15"\n')
                (catalog / "uv.lock").write_text("version=1\n")
            tenant = root / "source"
            tenant.mkdir()
            (tenant / "workspace.toml").write_text("""schema_version=1
tenant="fixture"
workspace={name="fixture",python="3.13"}
repos={tenant={name="fixture",path="."}}
runtime={context="fixture",instance="local",database="fixture",addons_paths=[]}
ide={mode="tenant_repo",focus_paths=[],attached_paths=[]}
""")
            manifest = addon_ci.load_workspace_manifest(tenant / "workspace.toml")
            context = root / "context"
            context.mkdir()
            image = "registry.invalid/base@sha256:" + "a" * 64
            with (
                patch.object(addon_ci, "ROOT", root),
                patch.object(addon_ci, "command", return_value=subprocess.CompletedProcess([], 0, "", "")) as command_mock,
                patch.object(addon_ci, "derive_base_python_lock") as derive,
                patch.object(addon_ci, "stage_publishable_dependency_workspace"),
                patch.object(addon_ci, "read_base_python_catalogs", return_value=()),
                patch("odoo_devkit.local_runtime.resolve_image_digest", return_value=image.split("@", 1)[1]),
            ):
                addon_ci.build_test_image(image, tenant, context, "fixture:test")
            installation = next(
                call.args[0] for call in command_mock.call_args_list if call.args[0][:3] == ["uv", "python", "install"]
            )
            self.assertEqual(installation[3], manifest.workspace.python_version)
            self.assertTrue(derive.called)
            for call in derive.call_args_list:
                self.assertEqual(call.kwargs["python_version"], manifest.workspace.python_version)

    def test_copied_inputs_keep_current_code_without_credentials_or_masked_addons(self) -> None:
        for tracked in (False, True):
            with self.subTest(tracked=tracked), tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                source = root / "tenant"
                source.mkdir()
                (source / ".gitignore").write_text(".env*\n.venv/\n")
                (source / "current.py").write_text("original\n")
                (source / "addons").mkdir()
                (source / "addons/old.py").write_text("must be masked\n")
                if tracked:
                    init_fixture_repository(source)
                    commit_fixture_repository(source)
                (source / "current.py").write_text("working change\n")
                (source / "new.py").write_text("new test input\n")
                (source / ".env.private").write_text("synthetic credential sentinel\n")
                (source / ".venv").mkdir()
                (source / ".venv/cache").write_text("synthetic cache\n")
                selected = root / "selected"
                selected.mkdir()
                (selected / "new.py").write_text("selected addon\n")
                output = root / "evidence"
                output.mkdir()
                copied = root / "copied"
                copied.mkdir()

                def capture_copy(arguments: list[str], copied_root: Path = copied) -> subprocess.CompletedProcess[str]:
                    payload = Path(arguments[-2])
                    destination = copied_root / arguments[-1].split(":", 1)[1].lstrip("/")
                    shutil.copytree(payload, destination, dirs_exist_ok=True)
                    return subprocess.CompletedProcess(arguments, 0)

                with patch.object(addon_ci, "command", side_effect=capture_copy):
                    addon_ci.copy_test_inputs([(source, "/opt/project"), (selected, "/opt/project/addons")], "fixture", output)
                project = copied / "opt/project"
                self.assertEqual((project / "current.py").read_text(), "working change\n")
                self.assertEqual((project / "new.py").read_text(), "new test input\n")
                self.assertEqual((project / "addons/new.py").read_text(), "selected addon\n")
                self.assertFalse((project / "addons/old.py").exists())
                for excluded in (".git", ".env.private", ".venv"):
                    self.assertFalse((project / excluded).exists())

    def test_addon_image_uses_derived_frozen_inputs_and_keeps_source_locks(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            image = "registry.invalid/base@sha256:" + "a" * 64
            catalog = BasePythonCatalog(image, "linux/amd64", ("idna==3.10",))
            fixture = root / "fixture"
            for name in ("runtime-python", "addon-tests"):
                source = fixture / "docker" / name
                source.mkdir(parents=True)
                (source / "pyproject.toml").write_text(
                    '[project]\nname="fixture"\nversion="0"\nrequires-python=">=3.13"\n'
                    'dependencies=["idna>=3"]\n[tool.uv]\npackage=false\n'
                )
                subprocess.run(["uv", "lock", "--no-config"], cwd=source, check=True, capture_output=True)
            context = root / "context"
            context.mkdir()
            source = fixture / "docker/runtime-python"
            source_lock = (source / "uv.lock").read_bytes()
            reference = root / "reference"
            shutil.copytree(source, reference)
            derive_base_python_lock(staged_root=reference, catalogs=(catalog,), python_version=">=3.13")
            tenant = root / "source"
            shutil.copytree(source, tenant)
            with (tenant / "pyproject.toml").open("a") as project:
                project.write("[tool.uv.workspace]\nmembers=[]\n")
            (tenant / "addons" / "pure").mkdir(parents=True)
            (tenant / "addons/pure/__manifest__.py").write_text("{}\n")
            (tenant / "workspace.toml").write_text("""schema_version=1
tenant="fixture"
[workspace]
name="fixture"
python="3.13"
[repos.tenant]
name="fixture"
path="."
[repos.devkit]
name="devkit"
path="../absent-devkit"
[repos.shared_addons]
name="shared"
path="../absent-shared"
[runtime]
context="fixture"
instance="local"
database="fixture"
addons_paths=[]
[ide]
mode="tenant_repo"
focus_paths=[]
attached_paths=[]
""")
            support = root / "shared-addons"
            support.mkdir()
            (support / "README.md").write_text("fixture\n")
            subprocess.run(["uv", "lock", "--no-config"], cwd=tenant, check=True, capture_output=True)
            for checkout in (tenant, support):
                init_fixture_repository(checkout)
                commit_fixture_repository(checkout)
            original_command = addon_ci.command
            docker_calls = []

            def execute(args: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                if args[:2] == ["docker", "build"]:
                    docker_calls.append(args)
                    return subprocess.CompletedProcess(args, 0, "", "")
                if args[:3] == ["uv", "python", "install"]:
                    return subprocess.CompletedProcess(args, 0, "", "")
                return original_command(args, **kwargs)

            with (
                patch.object(addon_ci, "ROOT", fixture),
                patch.object(addon_ci, "command", side_effect=execute),
                patch("odoo_devkit.addon_ci.read_base_python_catalogs", return_value=(catalog,)),
                patch("odoo_devkit.local_runtime.resolve_image_digest", return_value=image.split("@", 1)[1]),
            ):
                addon_ci.build_test_image("registry.invalid/base:mutable", tenant, context, "fixture:test", support_root=support)
            self.assertIn(f"BASE_IMAGE={image}", docker_calls[0])
            self.assertEqual((context / "runtime-python/uv.lock").read_bytes(), (reference / "uv.lock").read_bytes())
            self.assertIn(catalog.requirements[0], (context / "requirements.txt").read_text())
            self.assertEqual((source / "uv.lock").read_bytes(), source_lock)

    def test_source_auth_is_ephemeral_to_git_and_absent_from_other_children(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, patch.dict(os.environ, {"ADDON_CI_SOURCE_TOKEN": "synthetic-read-token"}):
            subprocess.run(["git", "init", "--quiet", temporary], check=True)
            header = fetch_source(["git", "-C", temporary, "config", "--get", "http.https://github.com/.extraheader"], capture=True)
            authorization = header.stdout.strip().removeprefix("AUTHORIZATION: basic ")
            self.assertEqual(base64.b64decode(authorization).decode().split(":", 1)[1], os.environ["ADDON_CI_SOURCE_TOKEN"])
            local_header = subprocess.run(
                ["git", "-C", temporary, "config", "--local", "--get", "http.https://github.com/.extraheader"],
                capture_output=True,
                text=True,
            )
            self.assertEqual(local_header.returncode, 1)
            child = command(
                ["uv", "run", "--no-project", "python", "-c", "import os; print('ADDON_CI_SOURCE_TOKEN' in os.environ)"],
                capture=True,
            )
            self.assertEqual(child.stdout.strip(), "False")

    def test_install_selection_includes_addons_without_tests_and_excludes_uninstallable(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for name, installable in (("tested", True), ("no_tests", True), ("retired", False)):
                addon = root / name
                addon.mkdir()
                (addon / "__manifest__.py").write_text(repr({"installable": installable}))
            self.assertEqual(discover_addons(root), ["no_tests", "tested"])

    def test_full_tenant_validation_installs_startup_addons_and_leaves_optional_support_available(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            tenant = root / "tenant"
            owned = tenant / "addons"
            support = root / "support"
            platform = root / "platform"
            platform.mkdir()
            for parent, names in (
                (owned, ("owned_one", "owned_two")),
                (support, ("declared", "optional", "launchplane_settings", "disable_odoo_online")),
            ):
                for name in names:
                    addon = parent / name
                    addon.mkdir(parents=True)
                    (addon / "__manifest__.py").write_text("{}\n")
            (tenant / "workspace.toml").write_text("""schema_version=1
tenant="fixture"
workspace={name="fixture",python="3.13"}
repos={tenant={name="fixture",path="."}}
runtime={context="fixture",instance="local",database="fixture",addons_paths=[]}
ide={mode="tenant_repo",focus_paths=[],attached_paths=[]}
""")
            (platform / "stack.toml").write_text("""schema_version=1
odoo_version="20.0"
addons_path=[]
contexts.fixture={install_modules=["declared", "native_startup"],instances={local={install_modules_add=["optional"]}}}
""")
            image_addon_roots = ["/opt/enterprise"]
            requested = {"owned_one", "owned_two", "declared", "native_startup", "launchplane_settings", "disable_odoo_online"}
            installed = requested | {"transitive_support"}

            def docker_command(args: list[str], *, capture: bool = False) -> subprocess.CompletedProcess[str]:
                if args[:2] == ["docker", "exec"] and args[3] == "psql":
                    return subprocess.CompletedProcess(args, 0, "\n".join(sorted(installed)), "")
                probe = " ".join(["20.0", *image_addon_roots]) if "/venv/bin/python" in args else "20.0"
                return subprocess.CompletedProcess(args, 0, probe if capture else "", "")

            def capture_fixture(args: list[str], **_options: object) -> subprocess.CompletedProcess[str]:
                if args[:2] == ["docker", "cp"]:
                    (Path(args[3]) / "counts.json").write_text('{"tests": 2, "post_install_workers": 2}')
                return subprocess.CompletedProcess(args, 0, "", "")

            def run_fixture(output: Path) -> None:
                addon_ci.run_tests(
                    image="fixture",
                    version="20.0",
                    addons_root=owned,
                    support_root=support,
                    tenant=tenant,
                    output=output,
                    timeout=60,
                )

            with (
                patch.object(addon_ci, "ROOT", root),
                patch.object(addon_ci, "build_test_image"),
                patch.object(addon_ci, "command", side_effect=docker_command) as command_mock,
                patch.object(addon_ci, "copy_test_inputs") as copy,
                patch.object(subprocess, "run", side_effect=capture_fixture),
            ):
                run_fixture(root / "results")
                invocation = next(call.args[0] for call in command_mock.call_args_list if call.args[0][:2] == ["docker", "create"])
                self.assertIn("--init", invocation[: invocation.index("--entrypoint")])
                self.assertEqual(
                    set(invocation[invocation.index("--init", invocation.index("--entrypoint")) + 1].split(",")), requested
                )
                self.assertEqual(set(invocation[invocation.index("--test-tags") + 1].split(",")), {"/owned_one", "/owned_two"})
                self.assertIn((support, "/opt/extra_addons"), copy.call_args.args[0])
                addons_path = invocation[invocation.index("--addons-path") + 1]
                self.assertEqual(
                    addons_path.split(","),
                    ["/opt/project/addons", "/opt/extra_addons", "/opt/enterprise", "/odoo/addons", "/odoo/odoo/addons"],
                )
                self.assertIn(f"ODOO_ADDONS_PATH={addons_path}", invocation)
                evidence = json.loads((root / "results/result.json").read_text())
                self.assertEqual(set(evidence["installed_addons"]), installed)
                assert evidence["post_install_workers"] == 2

                image_addon_roots.clear()
                with (
                    patch.object(addon_ci, "stage_parallel_tests", side_effect=RuntimeError("captured parallel staging")),
                    self.assertRaisesRegex(RuntimeError, "captured parallel staging"),
                ):
                    run_fixture(root / "next-run")
                invocation = next(
                    call.args[0] for call in reversed(command_mock.call_args_list) if call.args[0][:2] == ["docker", "create"]
                )
                self.assertIn("addon_shards.runner", invocation)
                self.assertNotIn("/opt/enterprise", invocation[invocation.index("--addons-path") + 1].split(","))

                installed.remove("native_startup")
                with self.assertRaisesRegex(ValueError, "Odoo did not install required addons: native_startup"):
                    run_fixture(root / "missing-module")

    @staticmethod
    def test_staging_transfers_the_jobs_capacity_and_worker_modules() -> None:
        with tempfile.TemporaryDirectory() as temporary:
            output = Path(temporary) / "results"

            def check_bundle(args: list[str]) -> None:
                scripts = Path(args[2])
                settings = json.loads((scripts / "settings.json").read_text())
                assert settings["capacity"] == capacity
                assert (scripts / "addon_shards/resources.py").is_file()

            capacity = 2
            with (
                patch.object(addon_ci.sys, "platform", "linux"),
                patch.object(addon_ci, "worker_capacity", return_value=capacity),
                patch.object(addon_ci, "command", side_effect=check_bundle) as copy,
            ):
                addon_ci.stage_parallel_tests("fixture", output, {})
            copy.assert_called_once()

    def test_no_addons_fails(self) -> None:
        with tempfile.TemporaryDirectory() as temporary, self.assertRaises(ValueError):
            discover_addons(Path(temporary))

    def test_only_completed_nonempty_success_passes(self) -> None:
        self.assertEqual(test_result("0 failed, 0 error(s) of 12 tests", 0)["tests"], 12)
        for log, exit_code in (
            ("1 failed, 0 error(s) of 12 tests", 0),
            ("0 failed, 1 error(s) of 12 tests", 0),
            ("0 failed, 0 error(s) of 0 tests", 0),
            ("0 failed, 0 error(s) of 12 tests", 1),
            ("Modules loaded", 0),
        ):
            with self.subTest(log=log, exit_code=exit_code), self.assertRaises(ValueError):
                test_result(log, exit_code)

    def test_browser_startup_skip_fails_with_native_reason_and_counts(self) -> None:
        reason = "Failed to detect chrome devtools port after 4.5s."
        summary = "0 failed, 0 error(s) of 3 tests"
        for logger, test in (
            ("odoo.addons.web.tests.test_js", "MobileWebSuite.test_unit_mobile"),
            ("odoo.tests.suite", "setUpClass (odoo.addons.example.tests.BrowserSuite)"),
        ):
            with self.subTest(test=test):
                skipped = f"INFO addon_ci {logger}: skipped {test} : {reason}"
                with self.assertRaises(addon_ci.TestRunError) as raised:
                    test_result(f"{skipped}\n{summary}", 0)
                self.assertIn(test, str(raised.exception))
                self.assertIn(reason, str(raised.exception))
                self.assertEqual(raised.exception.counts, {"failed": 0, "errors": 0, "tests": 3})

    def test_conditional_browser_skip_and_startup_warning_preserve_success(self) -> None:
        log = (
            "WARNING addon_ci odoo.tests.common: DevToolsActivePort not found\n"
            "INFO addon_ci odoo.addons.web.tests.test_js: skipped MobileWebSuite.test_feature : optional feature disabled\n"
            "0 failed, 0 error(s) of 3 tests"
        )
        self.assertEqual(test_result(log, 0)["tests"], 3)

    def test_log_check_reports_only_unmatched_warning_and_error_records(self) -> None:
        log = (
            "2026-12-09 22:45:40,196 20 INFO addon_ci odoo.modules.loading: loading 1 modules...\n"
            "2026-12-09 22:45:40,197 20 WARNING addon_ci odoo.addons.mail.controllers.attachment: markdown2 is not installed\n"
            "2026-12-09 22:45:41,001 20 ERROR addon_ci odoo.sql_db: bad query: UPDATE res_partner SET name=name\n"
            "ERROR: cannot execute UPDATE in a read-only transaction\n"
            "\n"
            "2026-12-09 22:45:42,002 20 CRITICAL addon_ci odoo.service.server: Failed to initialize database `x`.\n"
            "2026-12-09 22:45:43,003 20 INFO addon_ci odoo.tests.stats: done\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            ignore_file = Path(temporary) / "log-ignore"
            ignore_file.write_text(
                "# Accepted until the image decision\nWARNING .* markdown2 is not installed\n\nread-only transaction\n"
            )
            ignore = addon_ci.read_log_ignore(ignore_file)
        unexpected = addon_ci.unexpected_log_records([log, log], ignore)
        self.assertEqual(len(unexpected), 2)
        self.assertTrue(all("CRITICAL" in record and "loading 1 modules" not in record for record in unexpected))
        self.assertEqual(len(addon_ci.unexpected_log_records([log], [])), 3)

    def test_runner_fails_on_an_unmatched_warning_in_serial_or_shard_logs(self) -> None:
        warning = "2026-12-10 12:00:00,000 7 WARNING addon_ci odoo.addons.owned.models: owned warning\n"
        summary = "2026-12-10 12:00:01,000 7 INFO addon_ci odoo.tests.stats: 0 failed, 0 error(s) of 2 tests\n"
        empty_seed = (
            "2026-12-10 12:00:01,000 7 WARNING ? odoo.tests.result: "
            "0 failed, 0 error(s) of 0 tests when loading database 'addon_ci'\n"
        )
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            addon = root / "addons/owned"
            addon.mkdir(parents=True)
            (addon / "__manifest__.py").write_text("{}\n")
            accept, reject = root / "accept", root / "reject"
            accept.write_text("owned warning\n")
            reject.write_text("# nothing accepted\n")

            def docker_command(args: list[str], *, capture: bool = False) -> subprocess.CompletedProcess[str]:
                if args[:3] == ["docker", "image", "inspect"] and "--format" not in args:
                    return subprocess.CompletedProcess(args, 0, '[{"Id": "fixture", "RepoDigests": []}]', "")
                return subprocess.CompletedProcess(args, 0, ("owned" if "psql" in args else "20.0") if capture else "", "")

            def run_process(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
                if args[:2] == ["docker", "start"]:
                    kwargs["stdout"].write(warning + summary if devkit_checks else "Completed post-install workers\n")
                elif args[:2] == ["docker", "cp"]:
                    shards = Path(args[3])
                    (shards / "seed.log").write_text(empty_seed)
                    (shards / "0.log").write_text(warning)
                    (shards / "counts.json").write_text('{"tests": 2, "post_install_workers": 1}')
                return subprocess.CompletedProcess(args, 0, "", "")

            with (
                patch.object(addon_ci, "build_test_image"),
                patch.object(addon_ci, "command", side_effect=docker_command),
                patch.object(addon_ci, "copy_test_inputs"),
                patch.object(addon_ci, "stage_parallel_tests"),
                patch("odoo_devkit.addon_shards.history.read_timing_history", return_value={}),
                patch.object(subprocess, "run", side_effect=run_process),
            ):
                for devkit_checks in (True, False):
                    for ignore, passes in ((reject, False), (accept, True)):
                        output = root / f"{devkit_checks}-{ignore.name}"
                        with self.subTest(devkit_checks=devkit_checks, ignore=ignore.name):
                            run = addon_ci.run_tests
                            arguments = {"image": "fixture", "version": "20.0", "addons_root": addon.parent, "support_root": None}
                            arguments |= {"tenant": None, "output": output, "timeout": 60, "devkit_checks": devkit_checks}
                            if passes:
                                run(**arguments, log_ignore=ignore)
                            else:
                                with self.assertRaisesRegex(ValueError, "1 WARNING or ERROR records"):
                                    run(**arguments, log_ignore=ignore)
                            evidence = json.loads((output / "result.json").read_text())
                            self.assertEqual(evidence["unexpected_log_records"], 0 if passes else 1)

    @staticmethod
    def test_runner_attach_inherits_slot_lock() -> None:
        with tempfile.TemporaryFile(mode="w") as log, patch.object(subprocess, "Popen") as popen:
            popen.return_value.__enter__.return_value.poll.return_value = 0
            lock_fd = log.fileno()
            assert addon_ci.attach_on_runner("suite", log, 5, Event(), lock_fd=lock_fd) == 0
            assert popen.call_args.kwargs["pass_fds"] == (lock_fd,)

    def test_cached_suite_ignores_another_slot_and_preserves_crashed_resources(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            addon = root / "addons/owned"
            addon.mkdir(parents=True)
            (addon / "__manifest__.py").write_text("{}")

            def assert_cleanup(*, disconnected: bool, other_slot: int | None = 1) -> None:
                slot = RunnerSlot(index=0, count=2, lock_fd=42)
                stale = other_slot in (None, slot.index)
                foreign_labels = (
                    {"odoo-addon-ci=foreign"}
                    if other_slot is None
                    else {"odoo-addon-ci-run=foreign", f"odoo-addon-ci-slot={other_slot}"}
                )
                resources = {
                    "foreign-container": ("container", foreign_labels),
                    "foreign-network": ("network", foreign_labels),
                }

                def docker_command(
                    args: list[str], *, pass_fds: tuple[int, ...] = (), **_options: object
                ) -> subprocess.CompletedProcess[str]:
                    output = ""
                    labels = {args[index + 1] for index, arg in enumerate(args) if arg == "--label"}
                    match args[1:3]:
                        case ["run", "--rm"]:
                            assert pass_fds == (slot.lock_fd,)
                            output = "20.0"
                        case ["run" | "create", _]:
                            assert pass_fds == (slot.lock_fd,)
                            resources[args[args.index("--name") + 1]] = ("container", labels)
                        case ["network", "create"]:
                            assert pass_fds == (slot.lock_fd,)
                            resources[args[-1]] = ("network", labels)
                        case [kind, "ls"]:
                            label = args[args.index("--filter") + 1].removeprefix("label=")
                            output = "\n".join(
                                name
                                for name, (resource_kind, resource_labels) in resources.items()
                                if resource_kind == kind
                                and (label in resource_labels or any(key.partition("=")[0] == label for key in resource_labels))
                            )
                        case [_, "rm"]:
                            for name in args[3:]:
                                if not name.startswith("--"):
                                    del resources[name]
                        case ["image", "inspect"]:
                            output = args[3]
                    return subprocess.CompletedProcess(args, 0, output, "")

                def attach(_container: str, log_file: TextIO, _timeout: int, canceled: Event, *, lock_fd: int) -> int:
                    assert lock_fd == slot.lock_fd
                    if disconnected:
                        canceled.set()
                        raise InterruptedError("fixture disconnected")
                    log_file.write("1 failed, 0 error(s) of 1 tests\n")
                    return 1

                expected = RuntimeError if stale else InterruptedError if disconnected else addon_ci.TestRunError
                with (
                    patch.object(addon_ci, "command", side_effect=docker_command),
                    patch.object(addon_ci, "copy_test_inputs"),
                    patch.object(addon_ci, "attach_on_runner", side_effect=attach),
                    patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")),
                    self.assertRaises(expected) as failure,
                ):
                    addon_ci.run_tests(
                        image="sha256:" + "a" * 64,
                        version="20.0",
                        addons_root=addon.parent,
                        support_root=None,
                        tenant=None,
                        output=root / f"{disconnected}-{other_slot}",
                        timeout=60,
                        cached_database="sha256:" + "b" * 64,
                        canceled=Event(),
                        runner_slot=slot,
                    )
                if stale:
                    assert "still present" in str(failure.exception)
                assert set(resources) == {"foreign-container", "foreign-network"}

            for interrupted in (False, True):
                with self.subTest(interrupted=interrupted):
                    assert_cleanup(disconnected=interrupted)

            for stale_slot in (0, None):
                with self.subTest(stale_slot=stale_slot):
                    assert_cleanup(disconnected=False, other_slot=stale_slot)
