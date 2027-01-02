from __future__ import annotations

import contextlib
import http.server
import io
import json
import os
import platform
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import unittest
import zipfile
from pathlib import Path
from unittest import mock
from xml.etree import ElementTree

from odoo_devkit import build_ide, workspace
from odoo_devkit.cli import build_parser
from odoo_devkit.local_runtime import resolve_manifest_container_addons_paths, resolve_manifest_pycharm_addons_paths
from odoo_devkit.manifest import RepoDefinition, load_workspace_manifest
from odoo_devkit.pycharm_sources import INSPECTION_PROFILE, prepare_odoo_sources
from tests.git_fixture import commit_fixture_repository, init_fixture_repository

SHARED_PROFILE = Path(__file__).resolve().parent.parent / INSPECTION_PROFILE


def idea_files(project: Path) -> dict[Path, tuple[bytes, int]]:
    return {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in (project / ".idea").rglob("*") if path.is_file()}


def required_element(root: ElementTree.ElementTree | ElementTree.Element, path: str) -> ElementTree.Element:
    element = root.find(path)
    assert element is not None, path
    return element


class ForbiddenIndex(http.server.BaseHTTPRequestHandler):
    # noinspection PyPep8Naming
    def do_GET(self) -> None:
        self.send_error(403)


class OdooSourcesTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.root = Path(self.temporary_directory.name).resolve()
        self.project = self.root / "tenant"
        self.source = self.root / "odoo 19"
        for path in (self.project, self.source):
            init_fixture_repository(path)
        (self.source / "odoo").mkdir()
        (self.source / "odoo" / "addons" / "base").mkdir(parents=True)
        (self.source / "odoo" / "addons" / "base" / "__manifest__.py").write_text("{}\n")
        (self.source / "odoo" / "release.py").write_text("version_info = (19, 0, 0, FINAL, 0, '')\n")
        (self.source / "addons" / "web").mkdir(parents=True)
        (self.source / "addons" / "web" / "__manifest__.py").write_text("{}\n")
        self.git(self.source, "add", ".")
        self.git(self.source, "commit", "-qm", "Source fixture")
        self.commit = self.git(self.source, "rev-parse", "HEAD")
        (self.project / ".gitignore").write_text(".idea/\n")
        (self.project / "pyproject.toml").write_text('[project]\nname = "tenant-dependencies"\nversion = "0.1.0"\n')
        self.manifest_path = self.project / "workspace.toml"
        self.manifest_path.write_text(
            'schema_version = 1\ntenant = "test"\n'
            '[workspace]\nname = "test"\npython = "3.13"\n'
            '[repos.tenant]\nname = "tenant"\npath = "."\n'
            '[runtime]\ncontext = "test"\ninstance = "local"\ndatabase = "test"\naddons_paths = []\n'
            '[ide]\nmode = "tenant_repo"\nfocus_paths = ["addons"]\nattached_paths = []\n'
        )

    @staticmethod
    def git(path: Path, *arguments: str) -> str:
        return subprocess.run(["git", "-C", str(path), *arguments], check=True, capture_output=True, text=True).stdout.strip()

    def prepare(
        self, *, expected_commit: str | None = None, expected_series: str = "19.0", path_variables_file: Path | None = None
    ) -> dict[str, object]:
        return prepare_odoo_sources(
            manifest=load_workspace_manifest(self.manifest_path),
            source_path=self.source,
            expected_commit=expected_commit or self.commit,
            expected_series=expected_series,
            path_variables_file=path_variables_file,
        )

    def make_addon_repository(self) -> tuple[Path, str]:
        upstream = self.root / "upstream"
        init_fixture_repository(upstream)
        for name in ("selected", "ignored"):
            (upstream / name).mkdir()
            (upstream / name / "__manifest__.py").write_text("{}\n")
        self.git(upstream, "add", ".")
        self.git(upstream, "commit", "-qm", "Add upstream addons")
        return upstream, self.git(upstream, "rev-parse", "HEAD")

    def test_build_context_attaches_only_selected_modules_to_workspace_and_ide(self) -> None:
        addons, commit = self.make_addon_repository()
        url = "https://github.com/example/addons.git"
        self.manifest_path.write_text(
            self.manifest_path.read_text()
            + '\n[ide.image_addons]\ncompose_file = "compose.yaml"\nservice = "odoo"\n'
            + '\n[[repos.addons]]\nname = "extra"\nbuild_context = "extra"\nmodules = ["selected"]\n'
        )
        real_git = workspace._run_git_command

        def use_local_upstream(path: Path | None, *arguments: str) -> None:
            if arguments[0] == "clone":
                destination = arguments[-1]
                real_git(path, *arguments[:-2], str(addons), destination)
                real_git(Path(destination), "remote", "set-url", "origin", url)
            elif arguments[0] == "fetch":
                real_git(path, *arguments[:-2], str(addons), commit)
            else:
                real_git(path, *arguments)

        build = {"additional_contexts": {"extra": f"{url}#{commit}"}}
        with (
            mock.patch("odoo_devkit.manifest.read_compose_build", return_value=build),
            mock.patch.object(workspace, "_run_git_command", side_effect=use_local_upstream),
            mock.patch.dict("os.environ", {"ODOO_WORKSPACE_ROOT": str(self.root / "workspaces")}),
        ):
            manifest = load_workspace_manifest(self.manifest_path)
            result = workspace.sync_workspace(manifest=manifest, devkit_repo_path=SHARED_PROFILE.parent.parent.parent)
            checkout = result.workspace_path / "sources/addons-extra"
            self.assertEqual(self.git(checkout, "rev-parse", "HEAD"), commit)
            self.assertTrue((checkout / "selected" / "__manifest__.py").is_file())
            self.assertFalse((checkout / "ignored").exists())
            self.assertIn(f"addons_path = {checkout}", result.generated_odoo_conf_path.read_text())
            self.assertEqual(resolve_manifest_container_addons_paths(manifest=manifest), ())
            self.assertEqual(resolve_manifest_pycharm_addons_paths(manifest=manifest), (str(checkout),))
            self.assertTrue(
                workspace.workspace_status(manifest=manifest, devkit_repo_path=SHARED_PROFILE.parent.parent.parent)["current"]
            )
            prepared = self.prepare()
            module_path = prepared["module_path"]
            assert isinstance(module_path, str)
            module = ElementTree.parse(module_path)
            self.assertIn(checkout.as_uri(), [content.get("url") for content in module.findall("./component/content")])
            self.assertFalse(self.prepare()["changed"])

    def test_resetting_module_selection_restores_the_managed_checkout(self) -> None:
        upstream, commit = self.make_addon_repository()
        checkout = self.root / "shared"
        self.git(self.root, "clone", str(upstream), str(checkout))
        self.git(checkout, "sparse-checkout", "set", "--cone", "selected")
        self.assertFalse((checkout / "ignored").exists())
        repository = RepoDefinition(name="shared", url=str(upstream), ref=commit)
        workspace._ensure_managed_repo_checkout(managed_checkout_path=checkout, repo_definition=repository)
        self.assertTrue((checkout / "ignored" / "__manifest__.py").is_file())

    def test_shared_addons_cannot_override_the_compose_commit(self) -> None:
        self.manifest_path.write_text(
            self.manifest_path.read_text()
            + '\n[ide.image_addons]\ncompose_file = "compose.yaml"\nservice = "odoo"\n'
            + '\n[repos.shared_addons]\nname = "shared"\nbuild_context = "shared"\n'
            + f'ref = "{self.commit}"\n'
        )
        different_commit = ("1" if self.commit[0] == "0" else "0") + self.commit[1:]
        build = {"additional_contexts": {"shared": f"https://github.com/example/addons.git#{different_commit}"}}
        with (
            mock.patch("odoo_devkit.manifest.read_compose_build", return_value=build),
            self.assertRaisesRegex(ValueError, "disagrees with Compose build context"),
        ):
            self.prepare()
        self.assertFalse((self.project / ".idea").exists())

    def test_cli_creates_exact_project_and_repeated_preparation_does_not_rewrite(self) -> None:
        arguments = build_parser().parse_args(
            [
                "workspace",
                "prepare-ide",
                "--manifest",
                str(self.manifest_path),
                "--odoo-source",
                str(self.source),
                "--odoo-commit",
                self.commit,
                "--odoo-series",
                "19.0",
            ]
        )
        with contextlib.redirect_stdout(io.StringIO()) as output:
            arguments.handler(arguments)
        summary = json.loads(output.getvalue())
        self.assertEqual(summary["project_path"], str(self.project))
        self.assertEqual(summary["odoo_commit"], self.commit)
        self.assertEqual(summary["odoo_series"], arguments.odoo_series)
        module_path = Path(summary["module_path"])
        module = ElementTree.parse(module_path)
        content_urls = [content.get("url") for content in module.findall("./component/content")]
        self.assertEqual(module.getroot().get("external.system.id"), "pyproject.toml")
        self.assertEqual(module_path.name, "tenant-dependencies.iml")
        self.assertEqual(content_urls, [f"file://{self.project}", f"file://{self.source}"])
        self.assertEqual((self.project / INSPECTION_PROFILE).read_bytes(), SHARED_PROFILE.read_bytes())
        before = idea_files(self.project)
        self.assertFalse(self.prepare()["changed"])
        self.assertEqual(before, idea_files(self.project))

    def write_ide_archive(self, arguments: tuple[str, ...], file: Path, *, include_core: bool) -> None:
        output = arguments[arguments.index("--output") + 1].split(",dest=", 1)[1]
        contents = b"{}"
        with tarfile.open(output, "w") as archive:
            if include_core:
                for directory in ("odoo", "addons"):
                    archive.add(self.source / directory, arcname=f"core/{directory}")
            member = tarfile.TarInfo(file.as_posix())
            member.size = len(contents)
            archive.addfile(member, io.BytesIO(contents))

    def test_docker_preparation_without_manifest_uses_the_build_revision(self) -> None:
        self.manifest_path.unlink()
        scripts = self.project / "docker/scripts"
        scripts.mkdir(parents=True)
        dockerfile = self.project / "Dockerfile"
        dockerfile.write_text(
            "ARG ODOO_SOURCE_REPOSITORY=https://example.test/odoo.git\nARG ODOO_SOURCE_REF=19.0\nFROM scratch AS odoo-source\n"
        )
        addon_manifest = Path("addons/image_addon/__manifest__.py")

        def build(*build_arguments: str) -> None:
            self.assertIn(f"ODOO_SOURCE_REV={self.commit}", build_arguments)
            self.assertEqual(Path(build_arguments[-1]), self.project)
            self.write_ide_archive(build_arguments, addon_manifest, include_core=True)

        arguments = build_parser().parse_args(["workspace", "prepare-ide"])
        with (
            contextlib.chdir(self.project),
            mock.patch.object(build_ide, "_git", side_effect=[str(self.project), f"{self.commit}\trefs/heads/19.0"]) as git,
            mock.patch("odoo_devkit.image_addons._docker", side_effect=build),
            mock.patch.dict("os.environ", {"XDG_CACHE_HOME": str(self.root / "cache")}),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            arguments.handler(arguments)
        git.assert_called_with(self.project, "ls-remote", "--exit-code", "https://example.test/odoo.git", "refs/heads/19.0")
        result = json.loads(output.getvalue())
        self.assertEqual(result["odoo_commit"], self.commit)
        self.assertTrue((Path(result["pinned_roots"][0]).parent / addon_manifest).is_file())
        module = ElementTree.parse(result["module_path"])
        self.assertEqual(
            {content.get("url") for content in module.findall("./component/content")},
            {f"file://{self.project}", f"file://{result['odoo_source_path']}", f"file://{result['pinned_roots'][0]}"},
        )
        self.assertIn(f"file://{scripts}", {source.get("url") for source in module.findall("./component/content/sourceFolder")})
        self.assertFalse((self.project / ".venv").exists())
        self.assertFalse((self.project / INSPECTION_PROFILE).exists())

    def test_tenant_preparation_uses_build_pins_in_a_checkout_without_local_paths(self) -> None:
        _, shared_commit = self.make_addon_repository()
        image = f"ghcr.io/example/runtime@sha256:{'a' * 64}"
        self.manifest_path.write_text(
            self.manifest_path.read_text()
            + f'\n[build]\nodoo_version = "19.0"\nbase_runtime_image = "{image}"\n'
            + '\n[repos.shared_addons]\nname = "shared"\nrepository = "example/addons"\npath = "../missing-addons"\n'
            + f'ref = "{shared_commit}"\n'
            + '\n[repos.devkit]\nname = "runtime"\nrepository = "example/runtime"\npath = "../missing-runtime"\n'
            + f'ref = "{shared_commit}"\n'
            + '\n[repos.runtime]\nname = "runtime"\npath = "../missing-runtime"\n'
            + f'ref = "{self.commit}"\n'
        )
        tracked_settings = self.project / ".idea/tenant-dependencies.iml"
        tracked_settings.parent.mkdir()
        tracked_settings.write_text('<module version="4"><component name="PyDocumentationSettings"/></module>')
        (self.project / ".gitignore").unlink()
        self.git(self.project, "add", "--force", str(tracked_settings))
        before = tracked_settings.read_bytes()
        exports = {
            None: Path("addons/image_addon/__manifest__.py"),
            f"dependency=https://github.com/example/addons.git#{shared_commit}": Path("shared_addon/__manifest__.py"),
            f"dependency=https://github.com/example/runtime.git#{self.commit}": Path("odoo_addon_paths.py"),
        }

        def build(*build_args: str) -> None:
            context = next((argument for argument in build_args if argument.startswith("dependency=")), None)
            dockerfile = Path(build_args[build_args.index("--file") + 1]).read_text()
            if context is None:
                self.assertIn(f"FROM {image} AS base", dockerfile)
            elif context.endswith(f"runtime.git#{self.commit}"):
                self.assertIn("COPY --from=dependency /docker/scripts/ /", dockerfile)
            self.write_ide_archive(build_args, exports[context], include_core=context is None)

        metadata = subprocess.CompletedProcess(
            [],
            0,
            stdout=json.dumps(
                {
                    "annotations": {
                        "io.github.cbusillo.odoo-source-revision": self.commit,
                        "io.github.cbusillo.odoo-series": "19.0",
                    }
                }
            ),
        )
        arguments = build_parser().parse_args(["workspace", "prepare-ide"])
        with (
            contextlib.chdir(self.project),
            mock.patch.dict("os.environ", {"XDG_CACHE_HOME": str(self.root / "cache")}),
            mock.patch.object(build_ide, "_docker", return_value=metadata) as inspect,
            mock.patch("odoo_devkit.image_addons._docker", side_effect=build) as export,
            mock.patch.object(build_ide, "_prepare_image_environment"),
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            arguments.handler(arguments)
            result = json.loads(output.getvalue())
            module = ElementTree.parse(result["module_path"])
            self.assertEqual(result["odoo_commit"], self.commit)
            inspect.assert_called_once_with("buildx", "imagetools", "inspect", image, "--format", "{{json .Manifest}}")
            self.assertEqual(export.call_count, len(exports))
            self.assertEqual(tracked_settings.read_bytes(), before)
            self.assertEqual(
                {file.name for path in result["pinned_roots"] for file in Path(path).iterdir()},
                {"image_addon", "shared_addon", "odoo_addon_paths.py"},
            )
            self.assertIn(
                f"file://{result['pinned_roots'][-1]}",
                {root.get("url") for root in module.findall("./component/content/sourceFolder")},
            )
            self.assertFalse((self.project / INSPECTION_PROFILE).exists())
            output.truncate(0)
            output.seek(0)
            arguments.handler(arguments)
            self.assertFalse(json.loads(output.getvalue())["changed"])
            self.assertEqual(export.call_count, len(exports))
            manager = required_element(module, "./component")
            manager.remove(manager.findall("content")[-1])
            module.write(result["module_path"])
            self.git(self.project, "add", "--force", result["module_path"])
            with self.assertRaisesRegex(SystemExit, "Refusing to write.*tracked"):
                arguments.handler(arguments)

    def test_shared_addons_preparation_reads_the_addon_test_image(self) -> None:
        self.manifest_path.unlink()
        (self.project / "pyproject.toml").unlink()
        image = f"ghcr.io/example/devtools@sha256:{'a' * 64}"
        (self.project / "Dockerfile").write_text("FROM scratch\n")
        metadata = self.project / ".github/github.json"
        metadata.parent.mkdir()
        metadata.write_text(json.dumps({"qualityGate": {"test": {"addonImage": image}}}))

        def export(destination: Path, dockerfile: str, *_: object, **_options: object) -> Path:
            self.assertIn(f"FROM {image} AS base", dockerfile)
            if destination.exists():
                return destination
            if "/venv/pyvenv.cfg" in dockerfile:
                destination.mkdir()
                (destination / "pyvenv.cfg").write_text("version_info = 3.14.1\n")
                (destination / "constraints.txt").write_text("requests==2.31.0\nwerkzeug==3.0.0\n")
            else:
                shutil.copytree(self.source, destination / "core", ignore=shutil.ignore_patterns(".git"))
            return destination

        def run_environment(project: Path, *command: str) -> str:
            self.assertEqual(project, self.project)
            if command[:2] == ("uv", "venv"):
                self.assertEqual(command[command.index("--python") + 1], "3.14.1")
                interpreter = Path(command[-1]) / "bin/python"
                interpreter.parent.mkdir(parents=True)
                interpreter.touch()
                (Path(command[-1]) / "pyvenv.cfg").touch()
                return ""
            self.assertEqual(Path(command[0]), self.project / ".venv/bin/python")
            return "3.14.1"

        image_metadata = subprocess.CompletedProcess(
            [],
            0,
            stdout=json.dumps(
                {
                    "annotations": {
                        "io.github.cbusillo.odoo-source-revision": self.commit,
                        "io.github.cbusillo.odoo-series": "19.0",
                    }
                }
            ),
        )
        arguments = build_parser().parse_args(["workspace", "prepare-ide"])
        with (
            contextlib.chdir(self.project),
            mock.patch.dict("os.environ", {"XDG_CACHE_HOME": str(self.root / "cache")}),
            mock.patch.object(build_ide, "_docker", return_value=image_metadata),
            mock.patch.object(build_ide, "export_ide_sources", side_effect=export),
            mock.patch.object(build_ide, "_run_environment_command", side_effect=run_environment) as run,
            mock.patch.object(build_ide, "_install_image_packages") as install,
            contextlib.redirect_stdout(io.StringIO()) as output,
        ):
            arguments.handler(arguments)
            self.assertEqual(json.loads(output.getvalue())["odoo_commit"], self.commit)
            marker = self.project / ".venv" / "marker"
            marker.write_text("keep existing environment")
            run.reset_mock()
            arguments.handler(arguments)
            self.assertFalse(any(call.args[1:3] == ("uv", "venv") for call in run.call_args_list))
            self.assertEqual(marker.read_text(), "keep existing environment")
            run.reset_mock(side_effect=True)
            run.return_value = "3.14.2"
            with self.assertRaisesRegex(SystemExit, "move the old .venv aside"):
                arguments.handler(arguments)
            run.assert_called_once()
            self.assertEqual(marker.read_text(), "keep existing environment")
        self.assertTrue((self.project / ".venv/bin/python").is_file())
        self.assertEqual(install.call_count, 2)
        self.assertFalse((self.project / INSPECTION_PROFILE).exists())

    def test_live_check_preparation_refuses_missing_image_source_revision(self) -> None:
        self.manifest_path.unlink()
        inputs = self.project / build_ide.LIVE_CHECK_INPUTS
        inputs.parent.mkdir(parents=True)
        inputs.write_text(
            json.dumps(
                {
                    "series": "19.0",
                    "image": f"ghcr.io/example/runtime@sha256:{'a' * 64}",
                    "shared_ref": self.commit,
                    "shared_repository": "example/addons",
                }
            )
        )
        metadata = subprocess.CompletedProcess([], 0, stdout='{"annotations":{"io.github.cbusillo.odoo-series":"19.0"}}')
        with (
            mock.patch.object(build_ide, "_docker", return_value=metadata),
            mock.patch.object(build_ide, "export_ide_sources") as export,
            mock.patch.dict("os.environ", {"XDG_CACHE_HOME": str(self.root / "cache")}),
            self.assertRaisesRegex(ValueError, "does not declare its pinned Odoo"),
        ):
            build_ide.prepare_build_ide(self.project)
        export.assert_not_called()
        self.assertFalse((self.project / ".idea").exists())

    def pinned_checkouts(self) -> tuple[Path, Path]:
        shared = self.root / "shared-addons"
        runtime = self.root / "runtime"
        for checkout, file in (
            (shared, Path("house_standard") / "__manifest__.py"),
            (runtime, Path("docker") / "scripts" / "odoo_addon_paths.py"),
        ):
            init_fixture_repository(checkout)
            (checkout / file).parent.mkdir(parents=True)
            (checkout / file).write_text("{}\n")
            commit_fixture_repository(checkout)
        self.manifest_path.write_text(
            self.manifest_path.read_text()
            + f'[repos.shared_addons]\nname = "shared"\nref = "{self.git(shared, "rev-parse", "HEAD")}"\n'
            + f'[repos.runtime]\nname = "runtime"\nref = "{self.git(runtime, "rev-parse", "HEAD")}"\n'
        )
        return shared, runtime

    def test_pinned_shared_addons_and_runtime_scripts_are_attached_once(self) -> None:
        shared, runtime = self.pinned_checkouts()
        summary = prepare_odoo_sources(
            manifest=load_workspace_manifest(self.manifest_path),
            source_path=self.source,
            expected_commit=self.commit,
            expected_series="19.0",
            shared_addons_source=shared,
            runtime_source=runtime,
            shared_profile=SHARED_PROFILE,
        )
        module_path = summary["module_path"]
        assert isinstance(module_path, str)
        content_urls = [content.get("url") for content in ElementTree.parse(module_path).findall("./component/content")]
        self.assertEqual(content_urls[1:], [f"file://{self.source}", f"file://{shared}", f"file://{runtime / 'docker' / 'scripts'}"])
        arguments = build_parser().parse_args(
            [
                "workspace",
                "prepare-ide",
                "--manifest",
                str(self.manifest_path),
                "--odoo-source",
                str(self.source),
                "--odoo-commit",
                self.commit,
                "--odoo-series",
                "19.0",
                "--shared-addons-source",
                str(shared),
                "--runtime-source",
                str(runtime),
            ]
        )
        with contextlib.redirect_stdout(io.StringIO()) as output:
            arguments.handler(arguments)
        self.assertFalse(json.loads(output.getvalue())["changed"])

    def test_pinned_checkout_off_its_ref_or_without_a_pin_writes_nothing(self) -> None:
        shared, _runtime = self.pinned_checkouts()
        (shared / "house_standard" / "__manifest__.py").write_text("{'version': '2'}\n")
        commit_fixture_repository(shared, "Move past the pin")
        with self.assertRaisesRegex(ValueError, "shared addons source commit mismatch"):
            prepare_odoo_sources(
                manifest=load_workspace_manifest(self.manifest_path),
                source_path=self.source,
                expected_commit=self.commit,
                expected_series="19.0",
                shared_addons_source=shared,
            )
        self.assertFalse((self.project / ".idea").exists())
        self.manifest_path.write_text(self.manifest_path.read_text().split("[repos.shared_addons]")[0])
        with self.assertRaisesRegex(ValueError, "pins no shared addons ref"):
            prepare_odoo_sources(
                manifest=load_workspace_manifest(self.manifest_path),
                source_path=self.source,
                expected_commit=self.commit,
                expected_series="19.0",
                shared_addons_source=shared,
            )
        self.assertFalse((self.project / ".idea").exists())

    def prepare_pinned(self, shared: Path | None = None, runtime: Path | None = None) -> dict[str, object]:
        return prepare_odoo_sources(
            manifest=load_workspace_manifest(self.manifest_path),
            source_path=self.source,
            expected_commit=self.commit,
            expected_series="19.0",
            shared_addons_source=shared,
            runtime_source=runtime,
            shared_profile=SHARED_PROFILE,
        )

    def test_another_checkout_of_a_pinned_repository_must_be_reconciled_first(self) -> None:
        shared, runtime = self.pinned_checkouts()
        self.prepare_pinned(shared, runtime)
        moved = self.root / "shared-addons-next"
        subprocess.run(["git", "clone", "--quiet", str(shared), str(moved)], check=True, capture_output=True)
        module_path = self.project / ".idea" / "tenant-dependencies.iml"
        before = module_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "different shared addons checkout"):
            self.prepare_pinned(moved, runtime)
        self.assertEqual(module_path.read_bytes(), before)
        module = ElementTree.parse(module_path)
        ElementTree.SubElement(required_element(module, "./component"), "content", {"url": f"file://{runtime / 'docker'}"})
        module.write(module_path)
        self.assertFalse(self.prepare_pinned(shared, runtime)["changed"])

    def test_runtime_scripts_symlinked_outside_the_checkout_are_not_attached(self) -> None:
        _shared, runtime = self.pinned_checkouts()
        outside = self.root / "outside-scripts"
        outside.mkdir()
        scripts = runtime / "docker" / "scripts"
        for child in scripts.iterdir():
            child.unlink()
        scripts.rmdir()
        scripts.symlink_to(outside, target_is_directory=True)
        commit_fixture_repository(runtime, "Point scripts elsewhere")
        self.manifest_path.write_text(
            self.manifest_path.read_text().rsplit('ref = "', 1)[0] + f'ref = "{self.git(runtime, "rev-parse", "HEAD")}"\n'
        )
        with self.assertRaisesRegex(ValueError, "inside it"):
            self.prepare_pinned(runtime=runtime)
        self.assertFalse((self.project / ".idea").exists())

    def test_failed_profile_write_restores_an_existing_module(self) -> None:
        shared, _runtime = self.pinned_checkouts()
        self.prepare()
        module_path = self.project / ".idea" / "tenant-dependencies.iml"
        before = module_path.read_bytes()
        from odoo_devkit.atomic_files import atomic_write_bytes

        def fail_profile(*, path: Path, content: bytes) -> None:
            if path.name == INSPECTION_PROFILE.name:
                raise PermissionError("injected profile write failure")
            atomic_write_bytes(path=path, content=content)

        with mock.patch("odoo_devkit.pycharm_sources.atomic_write_bytes", side_effect=fail_profile):
            with self.assertRaisesRegex(PermissionError, "injected"):
                self.prepare_pinned(shared)
        self.assertEqual(module_path.read_bytes(), before)
        self.assertFalse((self.project / INSPECTION_PROFILE).exists())

    def test_existing_module_preserves_sdk_roots_comments_and_other_ide_files(self) -> None:
        self.prepare()
        module_path = self.project / ".idea" / "tenant-dependencies.iml"
        module = ElementTree.parse(module_path)
        manager = required_element(module, "./component")
        manager.remove(manager.findall("content")[1])
        ElementTree.SubElement(manager, "orderEntry", {"type": "jdk", "jdkName": "Owner SDK"})
        ElementTree.SubElement(manager, "content", {"url": (self.root / "shared-addons").as_uri()})
        manager.append(ElementTree.Comment(" keep my project settings "))
        module.write(module_path)
        workspace_path = self.project / ".idea" / "workspace.xml"
        workspace_path.write_bytes(b"owner state must not change\n")
        modules_bytes = (self.project / ".idea" / "modules.xml").read_bytes()
        self.assertTrue(self.prepare()["changed"])
        contents = module_path.read_text()
        self.assertIn("Owner SDK", contents)
        self.assertIn("shared-addons", contents)
        self.assertIn("keep my project settings", contents)
        self.assertEqual(workspace_path.read_bytes(), b"owner state must not change\n")
        self.assertEqual((self.project / ".idea" / "modules.xml").read_bytes(), modules_bytes)

    def test_wrong_commit_series_or_mutable_ref_writes_nothing(self) -> None:
        for overrides, message in (
            ({"expected_commit": "a" * 40}, "commit mismatch"),
            ({"expected_commit": "19.0"}, "full 40-character"),
            ({"expected_series": "18.0"}, "series mismatch"),
        ):
            with self.subTest(overrides=overrides), self.assertRaisesRegex(ValueError, message):
                self.prepare(**overrides)
            self.assertFalse((self.project / ".idea").exists())

    def test_dirty_dependency_is_rejected_without_modifying_it(self) -> None:
        release_path = self.source / "odoo" / "release.py"
        release_path.write_text("version_info = (18, 0, 0, FINAL, 0, '')\n")
        with self.assertRaisesRegex(ValueError, "local changes"):
            self.prepare()
        self.assertIn("18, 0", release_path.read_text())
        self.assertFalse((self.project / ".idea").exists())

    def test_unignored_or_tracked_metadata_is_not_overwritten(self) -> None:
        (self.project / ".gitignore").write_text("")
        with self.assertRaisesRegex(ValueError, "Git-ignored"):
            self.prepare()
        self.assertFalse((self.project / ".idea").exists())
        (self.project / ".gitignore").write_text(".idea/\n")
        self.prepare()
        module_path = self.project / ".idea" / "tenant-dependencies.iml"
        module = ElementTree.parse(module_path)
        manager = required_element(module, "./component")
        manager.remove(manager.findall("content")[1])
        module.write(module_path)
        self.git(self.project, "add", "-f", ".idea/tenant-dependencies.iml")
        before = module_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "tracked"):
            self.prepare()
        self.assertEqual(module_path.read_bytes(), before)

    def test_foreign_module_and_main_checkout_remain_untouched(self) -> None:
        self.prepare()
        foreign = self.root / "main-checkout"
        foreign.mkdir()
        foreign_module = foreign / "main.iml"
        foreign_module.write_text('<module type="PYTHON_MODULE" />')
        modules_path = self.project / ".idea" / "modules.xml"
        modules = ElementTree.parse(modules_path)
        ElementTree.SubElement(required_element(modules, "./component/modules"), "module", {"filepath": "$OTHER_PROJECT$/main.iml"})
        modules.write(modules_path)
        variables_path = self.root / "path.macros.xml"
        variables = ElementTree.Element("application")
        component = ElementTree.SubElement(variables, "component", {"name": "PathMacrosImpl"})
        ElementTree.SubElement(component, "macro", {"name": "OTHER_PROJECT", "value": str(foreign)})
        ElementTree.ElementTree(variables).write(variables_path)
        before = modules_path.read_bytes()
        self.assertFalse(self.prepare(path_variables_file=variables_path)["changed"])
        self.assertEqual(modules_path.read_bytes(), before)
        self.assertEqual(foreign_module.read_text(), '<module type="PYTHON_MODULE" />')

    def test_multiple_local_modules_fail_before_writing(self) -> None:
        self.prepare()
        other_module = self.project / ".idea" / "other.iml"
        other_module.write_text(
            '<module type="PYTHON_MODULE"><component name="NewModuleRootManager">'
            '<content url="file://$MODULE_DIR$" /></component></module>'
        )
        modules_path = self.project / ".idea" / "modules.xml"
        modules = ElementTree.parse(modules_path)
        ElementTree.SubElement(required_element(modules, "./component/modules"), "module", {"filepath": str(other_module)})
        modules.write(modules_path)
        before = {path: path.read_bytes() for path in modules_path.parent.iterdir()}
        with self.assertRaisesRegex(ValueError, "exactly one"):
            self.prepare()
        self.assertEqual(before, {path: path.read_bytes() for path in before})

    def test_symlinked_idea_and_manifest_targeting_another_checkout_are_rejected(self) -> None:
        foreign = self.root / "foreign"
        foreign.mkdir()
        (self.project / ".idea").symlink_to(foreign, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "symlinked .idea"):
            self.prepare()
        self.assertEqual(list(foreign.iterdir()), [])
        self.manifest_path.write_text(self.manifest_path.read_text().replace('path = "."', 'path = "../foreign"'))
        with self.assertRaisesRegex(ValueError, "exact tenant"):
            self.prepare()

    def test_existing_different_odoo_root_requires_explicit_reconciliation(self) -> None:
        self.prepare()
        other_source = self.root / "other-odoo"
        (other_source / "odoo").mkdir(parents=True)
        (other_source / "odoo" / "release.py").write_text("version_info = (18, 0)\n")
        module_path = self.project / ".idea" / "tenant-dependencies.iml"
        module = ElementTree.parse(module_path)
        module.findall("./component/content")[1].set("url", other_source.as_uri())
        module.write(module_path)
        before = module_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "different Odoo source"):
            self.prepare()
        self.assertEqual(module_path.read_bytes(), before)

    def test_symlinked_module_is_not_followed(self) -> None:
        self.prepare()
        module_path = self.project / ".idea" / "tenant-dependencies.iml"
        original = module_path.read_bytes()
        saved_module = self.project / ".idea" / "owner.iml"
        module_path.rename(saved_module)
        module_path.symlink_to(saved_module)
        with self.assertRaisesRegex(ValueError, "symlinked module"):
            self.prepare()
        self.assertEqual(saved_module.read_bytes(), original)

    def test_pycharm_serialized_module_paths_remain_idempotent(self) -> None:
        self.prepare()
        module_path = self.project / ".idea" / "tenant-dependencies.iml"
        module = ElementTree.parse(module_path)
        contents = module.findall("./component/content")
        contents[0].set("url", "file://$MODULE_DIR$")
        contents[1].set("url", "file://$MODULE_DIR$/../odoo 19")
        module.write(module_path)
        original = module_path.read_bytes()
        self.assertFalse(self.prepare()["changed"])
        self.assertEqual(module_path.read_bytes(), original)

    def test_home_macro_and_literal_percent_characters_are_not_rewritten(self) -> None:
        source = self.root / "odoo 19%20#é"
        self.source.rename(source)
        self.source = source
        self.prepare()
        module_path = self.project / ".idea" / "tenant-dependencies.iml"
        module = ElementTree.parse(module_path)
        contents = module.findall("./component/content")
        self.assertEqual(contents[1].get("url"), f"file://{source}")
        contents[1].set("url", f"file://$USER_HOME$/{source.name}")
        module.write(module_path)
        original = module_path.read_bytes()
        with mock.patch("odoo_devkit.pycharm_sources.Path.home", return_value=self.root):
            self.assertFalse(self.prepare()["changed"])
        self.assertEqual(module_path.read_bytes(), original)

    def test_partial_new_project_write_can_be_retried(self) -> None:
        from odoo_devkit.atomic_files import atomic_write_bytes

        def fail_modules(*, path: Path, content: bytes) -> None:
            if path.name == "modules.xml":
                raise PermissionError("injected modules.xml write failure")
            atomic_write_bytes(path=path, content=content)

        with mock.patch("odoo_devkit.pycharm_sources.atomic_write_bytes", side_effect=fail_modules):
            with self.assertRaisesRegex(PermissionError, "injected"):
                self.prepare()
        self.assertEqual(list((self.project / ".idea").iterdir()), [])
        self.assertTrue(self.prepare()["changed"])

    def test_tool_only_pyproject_uses_directory_module_without_external_ownership(self) -> None:
        (self.project / "pyproject.toml").write_text("[tool.ruff]\nline-length = 100\n")
        summary = self.prepare()
        module_path = summary["module_path"]
        assert isinstance(module_path, str)
        module = ElementTree.parse(module_path)
        self.assertNotIn("external.system.id", module.getroot().attrib)
        self.assertEqual(Path(module_path).name, "tenant.iml")

    def test_failed_temp_write_leaves_no_orphan_and_preserves_existing_file(self) -> None:
        from odoo_devkit import atomic_files

        target = self.root / "owner.iml"
        target.write_bytes(b"original settings")
        with mock.patch.object(atomic_files.os, "fsync", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                atomic_files.atomic_write_bytes(path=target, content=b"replacement")
        self.assertEqual(target.read_bytes(), b"original settings")
        self.assertEqual([path.name for path in self.root.iterdir() if path.name.startswith(".owner.iml.")], [])

    def test_unresolved_custom_macro_fails_before_any_write(self) -> None:
        self.prepare()
        module_path = self.project / ".idea" / "tenant-dependencies.iml"
        module = ElementTree.parse(module_path)
        module.findall("./component/content")[1].set("url", "file://$ODOO_SRC$")
        module.write(module_path)
        original = module_path.read_bytes()
        with self.assertRaisesRegex(ValueError, "Cannot resolve an existing IDE path"):
            self.prepare()
        self.assertEqual(module_path.read_bytes(), original)

    def custom_macro_project(self) -> Path:
        prepare_odoo_sources(
            manifest=load_workspace_manifest(self.manifest_path),
            source_path=self.source,
            expected_commit=self.commit,
            expected_series="19.0",
            shared_profile=SHARED_PROFILE,
        )
        module_path = self.project / ".idea" / "tenant-dependencies.iml"
        module = ElementTree.parse(module_path)
        module.findall("./component/content")[1].set("url", "file://$ODOO_SRC$")
        module.write(module_path)
        other_module = self.project / ".idea" / "other.iml"
        other_module.write_text(
            '<module type="PYTHON_MODULE"><component name="NewModuleRootManager">'
            '<content url="file://$OTHER_SRC$" /></component></module>'
        )
        modules_path = self.project / ".idea" / "modules.xml"
        modules = ElementTree.parse(modules_path)
        registered_modules = required_element(modules, "./component/modules")
        required_element(registered_modules, "module").set("filepath", "$PROJECT_IDE$/tenant-dependencies.iml")
        ElementTree.SubElement(registered_modules, "module", {"filepath": "$PROJECT_IDE$/other.iml"})
        modules.write(modules_path)
        variables_path = self.root / "selected-ide" / "options" / "path.macros.xml"
        variables_path.parent.mkdir(parents=True)
        root = ElementTree.Element("application")
        component = ElementTree.SubElement(root, "component", {"name": "PathMacrosImpl"})
        for name, value in (
            ("ODOO_SRC", self.source),
            ("OTHER_SRC", self.root / "other-source"),
            ("PROJECT_IDE", self.project / ".idea"),
        ):
            ElementTree.SubElement(component, "macro", {"name": name, "value": str(value)})
        ElementTree.ElementTree(root).write(variables_path)
        return variables_path

    def test_cli_resolves_saved_custom_roots_and_preserves_all_project_and_ide_bytes(self) -> None:
        variables_path = self.custom_macro_project()
        before = idea_files(self.project)
        before[variables_path] = (variables_path.read_bytes(), variables_path.stat().st_mtime_ns)
        arguments = build_parser().parse_args(
            [
                "workspace",
                "prepare-ide",
                "--manifest",
                str(self.manifest_path),
                "--odoo-source",
                str(self.source),
                "--odoo-commit",
                self.commit,
                "--odoo-series",
                "19.0",
                "--ide-path-variables",
                str(variables_path),
            ]
        )
        for _ in range(2):
            with contextlib.redirect_stdout(io.StringIO()) as output:
                arguments.handler(arguments)
            self.assertFalse(json.loads(output.getvalue())["changed"])
        self.assertEqual(before, {path: (path.read_bytes(), path.stat().st_mtime_ns) for path in before})

    def test_custom_macro_conflicting_source_fails_without_writes(self) -> None:
        variables_path = self.custom_macro_project()
        other_source = self.root / "other-odoo"
        (other_source / "odoo").mkdir(parents=True)
        (other_source / "odoo" / "release.py").write_text("version_info = (18, 0)\n")
        variables = ElementTree.parse(variables_path)
        required_element(variables, "./component/macro[@name='ODOO_SRC']").set("value", str(other_source))
        variables.write(variables_path)
        before = {path: path.read_bytes() for path in (self.project / ".idea").rglob("*") if path.is_file()}
        with self.assertRaisesRegex(ValueError, "different Odoo source"):
            self.prepare(path_variables_file=variables_path)
        self.assertEqual(before, {path: path.read_bytes() for path in before})

    def test_missing_or_ambiguous_custom_mappings_fail_without_writes(self) -> None:
        variables_path = self.custom_macro_project()
        original = variables_path.read_bytes()
        before = {path: path.read_bytes() for path in (self.project / ".idea").rglob("*") if path.is_file()}
        for name, value, message in (
            ("ODOO_SRC", "relative/path", "absolute path"),
            ("ODOO_SRC", str(self.root / "$USER_HOME$" / "odoo"), "nested macros"),
            ("ODOO_SRC", "", "absolute path"),
            ("PROJECT_DIR", str(self.project), "reserved"),
            ("ODOO_SRC", str(self.source), "duplicate"),
            ("", str(self.source), "invalid"),
        ):
            with self.subTest(name=name, value=value):
                variables_path.write_bytes(original)
                variables = ElementTree.parse(variables_path)
                component = required_element(variables, "./component")
                if message in {"absolute path", "nested macros"}:
                    required_element(component, "macro").set("value", value)
                else:
                    ElementTree.SubElement(component, "macro", {"name": name, "value": value})
                variables.write(variables_path)
                with self.assertRaisesRegex(ValueError, message):
                    self.prepare(path_variables_file=variables_path)
                self.assertEqual(before, {path: path.read_bytes() for path in before})
        variables_path.write_bytes(original)
        variables = ElementTree.parse(variables_path)
        component = required_element(variables, "./component")
        component.remove(required_element(component, "macro[@name='OTHER_SRC']"))
        variables.write(variables_path)
        with self.assertRaisesRegex(ValueError, "Cannot resolve an existing IDE path"):
            self.prepare(path_variables_file=variables_path)
        self.assertEqual(before, {path: path.read_bytes() for path in before})

    def test_invalid_path_variable_file_fails_before_creating_project(self) -> None:
        variables_path = self.root / "path.macros.xml"
        for content, message in (
            ("<application>", "Invalid IDE XML"),
            ('<project><component name="PathMacrosImpl" /></project>', "Expected one"),
            ('<application><component name="PathMacrosImpl" /><component name="PathMacrosImpl" /></application>', "Expected one"),
        ):
            with self.subTest(content=content):
                variables_path.write_text(content)
                with self.assertRaisesRegex(ValueError, message):
                    self.prepare(path_variables_file=variables_path)
                self.assertFalse((self.project / ".idea").exists())
        with self.assertRaises(FileNotFoundError):
            self.prepare(path_variables_file=self.root / "missing.xml")
        self.assertFalse((self.project / ".idea").exists())

    def test_invalid_project_table_fails_without_writing_metadata(self) -> None:
        (self.project / "pyproject.toml").write_text('project = "invalid"\n')
        with self.assertRaisesRegex(ValueError, r"Expected \[project\]"):
            self.prepare()
        self.assertFalse((self.project / ".idea").exists())


if __name__ == "__main__":
    unittest.main()


class ImagePackageTestCase(unittest.TestCase):
    def setUp(self) -> None:
        temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.root = Path(temporary_directory.name).resolve()
        self.project = self.root / "project"
        self.wheels = self.root / "wheels"
        self.metadata = self.root / "image-python"
        for path in (self.project, self.wheels, self.metadata):
            path.mkdir()
        (self.metadata / "pyvenv.cfg").write_text(f"version_info = {platform.python_version()}\n")
        environment = mock.patch.dict(
            os.environ,
            {"UV_CACHE_DIR": str(self.root / "uv-cache"), "UV_FIND_LINKS": str(self.wheels), "UV_NO_INDEX": "1"},
        )
        environment.start()
        self.addCleanup(environment.stop)

    def make_wheel(self, name: str, version: str) -> None:
        module = name.replace("-", "_")
        metadata = f"{module}-{version}.dist-info"
        with zipfile.ZipFile(self.wheels / f"{module}-{version}-py3-none-any.whl", "w") as wheel:
            wheel.writestr(f"{module}.py", "")
            wheel.writestr(f"{metadata}/METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n")
            wheel.writestr(f"{metadata}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
            wheel.writestr(f"{metadata}/RECORD", "")

    def make_source_distribution(self, name: str, version: str) -> None:
        with tarfile.open(self.wheels / f"{name}-{version}.tar.gz", "w:gz"):
            pass

    def prepare(self, *pins: str, tenant_project: bool = False) -> str:
        (self.metadata / "constraints.txt").write_text("".join(f"{pin}\n" for pin in pins))
        image = f"ghcr.io/example/runtime@sha256:{'a' * 64}"
        with (
            mock.patch.object(build_ide, "export_ide_sources", return_value=self.metadata),
            contextlib.redirect_stderr(io.StringIO()) as diagnostics,
        ):
            build_ide._prepare_image_environment(
                self.project, self.root / "cache", image, "linux/amd64", tenant_project=tenant_project
            )
        return diagnostics.getvalue()

    def installed(self) -> dict[str, str]:
        interpreter = str(self.project / ".venv/bin/python")
        listing = subprocess.run(
            ["uv", "pip", "list", "--python", interpreter, "--format", "json"], check=True, capture_output=True, text=True
        )
        return {package["name"]: package["version"] for package in json.loads(listing.stdout)}

    def test_image_packages_are_installed_from_wheels_and_the_rest_are_named(self) -> None:
        for name, version in (("plain", "1.0"), ("older", "2.0"), ("psycopg2-binary", "1.0")):
            self.make_wheel(name, version)
        for name in ("older", "source-only", "psycopg2"):
            self.make_source_distribution(name, "1.0")
        pins = ("older==1.0", "plain==1.0", "psycopg2==1.0", "source-only==1.0")
        for _ in range(2):
            diagnostics = self.prepare(*pins)
            self.assertEqual(self.installed(), {"older": "2.0", "plain": "1.0", "psycopg2-binary": "1.0"})
            self.assertEqual(len(diagnostics.splitlines()), 1)
            self.assertIn("source-only", diagnostics)
            self.assertNotIn("plain", diagnostics)

    def test_tenant_environment_keeps_its_versions_and_gains_the_missing_packages(self) -> None:
        for name, version in (("locked", "1.0"), ("locked", "2.0"), ("missing", "1.0"), ("psycopg2", "2.0")):
            self.make_wheel(name, version)
        self.make_wheel("psycopg2-binary", "1.0")
        environment = self.project / ".venv"
        subprocess.run(["uv", "venv", "--python", sys.executable, str(environment)], check=True, capture_output=True)
        subprocess.run(
            ["uv", "pip", "install", "--python", str(environment / "bin/python"), "locked==2.0", "psycopg2==2.0"],
            check=True,
            capture_output=True,
        )
        diagnostics = self.prepare("locked==1.0", "missing==1.0", "psycopg2==1.0", tenant_project=True)
        self.assertEqual(self.installed(), {"locked": "2.0", "missing": "1.0", "psycopg2": "2.0"})
        self.assertIn("locked==2.0", diagnostics)

    def test_unreachable_package_index_stops_preparation_instead_of_skipping_everything(self) -> None:
        # noinspection PyTypeChecker
        server = http.server.HTTPServer(("127.0.0.1", 0), ForbiddenIndex)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        forbidden = {"UV_NO_INDEX": "0", "UV_INDEX_URL": f"http://127.0.0.1:{server.server_port}/simple"}
        unreachable = {"UV_NO_INDEX": "0", "UV_INDEX_URL": "http://127.0.0.1:9/simple", "UV_HTTP_RETRIES": "0"}
        for away in (unreachable, forbidden, {"UV_NO_INDEX": "0", "UV_OFFLINE": "1"}):
            with self.subTest(away=away), mock.patch.dict(os.environ, away):
                with self.assertRaisesRegex(ValueError, "Cannot prepare Python environment"):
                    self.prepare("plain==1.0")
