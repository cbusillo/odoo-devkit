from __future__ import annotations

import ast
import os
import re
import subprocess
import tomllib
from pathlib import Path
from typing import NamedTuple
from xml.etree import ElementTree

from .atomic_files import atomic_write_bytes
from .image_addons import IMAGE_ADDONS_DIRECTORY
from .manifest import RepoDefinition, WorkspaceManifest
from .runtime_environment import sanitized_subprocess_environment
from .workspace import materialize_ide_addons, resolve_workspace_path

RUNTIME_SCRIPTS = Path("docker") / "scripts"
INSPECTION_PROFILE = Path(".idea") / "inspectionProfiles" / "Project_Default.xml"


class PinnedCheckout(NamedTuple):
    label: str
    checkout: Path | None
    repository: RepoDefinition | None
    attached_directory: Path


class PinnedRoot(NamedTuple):
    label: str
    path: Path
    checkout: Path
    history: frozenset[str]


def prepare_odoo_sources(
    *,
    manifest: WorkspaceManifest,
    source_path: Path,
    expected_commit: str,
    expected_series: str,
    path_variables_file: Path | None = None,
    shared_addons_source: Path | None = None,
    runtime_source: Path | None = None,
    shared_profile: Path | None = None,
) -> dict[str, object]:
    """Prepare local project content roots before opening the exact tenant worktree."""
    project_path = tenant_ide_project(manifest)
    if Path(_git(project_path, "rev-parse", "--show-toplevel")).resolve() != project_path:
        raise ValueError("The tenant project must be a Git worktree root")
    source_path = _outside_project(source_path, project_path, "Odoo dependency")
    source_commit, source_series = _verify_source(source_path, expected_commit, expected_series)
    pinned_roots = _pinned_roots(
        project_path,
        (
            PinnedCheckout("shared addons", shared_addons_source, manifest.shared_addons_repo, Path()),
            PinnedCheckout("runtime", runtime_source, manifest.runtime_repo, RUNTIME_SCRIPTS),
        ),
    )
    if shared_addons_source is not None and manifest.shared_addons_repo and manifest.shared_addons_repo.build_context:
        raise ValueError("Omit --shared-addons-source when the workspace selects its shared Compose build context")
    workspace_path = resolve_workspace_path(manifest)
    addon_roots = materialize_ide_addons(manifest, workspace_path)
    pinned_roots.extend(
        PinnedRoot(root.name, root, root, _repository_history(root))
        for root in addon_roots
        if root.parent != workspace_path / IMAGE_ADDONS_DIRECTORY
    )
    replaced_shared_root = (
        workspace_path / "sources/shared-addons"
        if shared_addons_source is not None and shared_addons_source.resolve() != workspace_path / "sources/shared-addons"
        else None
    )
    return _attach_sources(
        project_path,
        source_path,
        source_commit,
        source_series,
        pinned_roots=pinned_roots,
        addon_roots=addon_roots,
        workspace_path=workspace_path,
        replaced_shared_root=replaced_shared_root,
        path_variables_file=path_variables_file,
        shared_profile=shared_profile,
    )


def tenant_ide_project(manifest: WorkspaceManifest) -> Path:
    project_path = manifest.tenant_repo.resolve_path(manifest_directory=manifest.manifest_directory)
    if project_path is None:
        raise ValueError("IDE preparation requires a local tenant checkout")
    if manifest.ide.mode != "tenant_repo" or project_path != manifest.manifest_directory:
        raise ValueError("IDE preparation requires tenant_repo mode and a manifest in the exact tenant checkout")
    return manifest.manifest_directory


def attach_build_sources(
    project_path: Path,
    source_path: Path,
    source_commit: str,
    source_series: str,
    addon_roots: tuple[Path, ...],
    cache_path: Path,
    *,
    runtime_scripts: Path | None = None,
    path_variables_file: Path | None = None,
    checkout_local_metadata: bool = False,
) -> dict[str, object]:
    source_path = _outside_project(source_path, project_path, "Odoo dependency")
    _verify_source_layout(source_path, source_series)
    scripts = runtime_scripts or project_path / RUNTIME_SCRIPTS
    if runtime_scripts is not None:
        addon_roots = (*addon_roots, runtime_scripts)
    return _attach_sources(
        project_path,
        source_path,
        source_commit,
        source_series,
        addon_roots=addon_roots,
        managed_build_cache=cache_path,
        path_variables_file=path_variables_file,
        checkout_local_metadata=checkout_local_metadata,
        python_source_roots=(source_path, scripts) if scripts.is_dir() else (source_path,),
    )


def _attach_sources(
    project_path: Path,
    source_path: Path,
    source_commit: str,
    source_series: str,
    *,
    pinned_roots: list[PinnedRoot] | None = None,
    addon_roots: tuple[Path, ...] = (),
    workspace_path: Path | None = None,
    replaced_shared_root: Path | None = None,
    path_variables_file: Path | None = None,
    shared_profile: Path | None = None,
    managed_build_cache: Path | None = None,
    python_source_roots: tuple[Path, ...] = (),
    checkout_local_metadata: bool = False,
) -> dict[str, object]:
    path_variables = _read_path_variables(path_variables_file)
    pinned_roots = pinned_roots or []
    idea_path = project_path / ".idea"
    if idea_path.is_symlink():
        raise ValueError("IDE preparation cannot follow a symlinked .idea directory")
    modules_path = idea_path / "modules.xml"
    module_path, module_root, modules_root = _project_module(
        project_path, modules_path, path_variables, allow_settings_stubs=checkout_local_metadata
    )
    manager = module_root.find("./component[@name='NewModuleRootManager']")
    if manager is None:
        raise ValueError(f"Missing NewModuleRootManager in {module_path.name}")
    attached_paths: dict[Path, ElementTree.Element] = {}
    original_contents = tuple(manager.findall("content"))
    for content in original_contents:
        content_path = _idea_path(content.get("url", ""), project_path, _module_directory(module_path), path_variables).resolve()
        if (
            content_path == replaced_shared_root
            or (workspace_path is not None and _obsolete_managed_addon_root(content_path, workspace_path, addon_roots))
            or (
                managed_build_cache is not None
                and content_path.is_relative_to(managed_build_cache)
                and content_path not in (source_path, *addon_roots)
            )
        ):
            manager.remove(content)
            continue
        attached_paths[content_path] = content
        if content_path != source_path and (content_path / "odoo" / "release.py").is_file():
            raise ValueError("A different Odoo source root is already attached; reconcile it in Project Structure first")
    _reject_other_pinned_checkouts(attached_paths.keys() - {project_path, source_path}, pinned_roots)

    writes: dict[Path, bytes] = {}
    dependency_roots = tuple(dict.fromkeys((*(pinned.path for pinned in pinned_roots), *addon_roots)))
    for root in (source_path, *dependency_roots):
        if root not in attached_paths:
            attached_paths[root] = ElementTree.SubElement(manager, "content", {"url": _idea_url(root)})
    source_folders_added = False
    for root in python_source_roots:
        content = attached_paths[project_path if root.is_relative_to(project_path) else root]
        existing = {
            _idea_path(folder.get("url", ""), project_path, _module_directory(module_path), path_variables).resolve()
            for folder in content.findall("sourceFolder")
        }
        if root not in existing:
            ElementTree.SubElement(content, "sourceFolder", {"url": _idea_url(root), "isTestSource": "false"})
            source_folders_added = True
    if source_folders_added or tuple(manager.findall("content")) != original_contents:
        writes[module_path] = _xml_bytes(module_root)
    if modules_root is not None:
        writes[modules_path] = _xml_bytes(modules_root)
    profile_path = project_path / INSPECTION_PROFILE
    if shared_profile is not None:
        profile_bytes = shared_profile.read_bytes()
        if not profile_path.is_file() or profile_path.read_bytes() != profile_bytes:
            writes[profile_path] = profile_bytes
    # Preflight every destination before writing any project metadata. Tracked
    # configuration is policy, not a place to persist a machine-local source path.
    for path in writes:
        _require_local_file(project_path, path, require_ignored=not checkout_local_metadata)
    previous_bytes = {path: path.read_bytes() if path.is_file() else None for path in writes}
    written_paths = []
    try:
        for path, content_bytes in writes.items():
            path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(path=path, content=content_bytes)
            written_paths.append(path)
    except OSError:
        _restore_previous_bytes(written_paths, previous_bytes)
        raise
    return {
        "project_path": str(project_path),
        "module_path": str(module_path),
        "odoo_source_path": str(source_path),
        "odoo_commit": source_commit,
        "odoo_series": source_series,
        "pinned_roots": [str(root) for root in dependency_roots],
        "changed": bool(writes),
        "written_paths": [str(path) for path in writes],
    }


def _obsolete_managed_addon_root(path: Path, workspace_path: Path, addon_roots: tuple[Path, ...]) -> bool:
    if path in addon_roots:
        return False
    return path.parent == workspace_path / IMAGE_ADDONS_DIRECTORY or (
        path.parent == workspace_path / "sources" and path.name.startswith("addons-")
    )


def _outside_project(path: Path, project_path: Path, label: str) -> Path:
    path = path.expanduser().resolve()
    if path.is_relative_to(project_path) or project_path.is_relative_to(path):
        raise ValueError(f"Keep the {label} checkout outside the tenant worktree")
    return path


def _restore_previous_bytes(written_paths: list[Path], previous_bytes: dict[Path, bytes | None]) -> None:
    for path in written_paths:
        original = previous_bytes[path]
        if original is None:
            path.unlink()
        else:
            atomic_write_bytes(path=path, content=original)


def _reject_other_pinned_checkouts(attached_paths: set[Path], pinned_roots: list[PinnedRoot]) -> None:
    for attached_path in attached_paths:
        if not attached_path.is_dir() or any(attached_path == pinned.path for pinned in pinned_roots):
            continue
        attached_history = _repository_history(attached_path)
        attached_checkout = _checkout_root(attached_path)
        for pinned in pinned_roots:
            if attached_checkout != pinned.checkout and _same_dependency_checkout(attached_checkout, attached_history, pinned):
                raise ValueError(f"A different {pinned.label} checkout is already attached; reconcile it in Project Structure first")


def _same_dependency_checkout(attached_checkout: Path | None, history: frozenset[str], pinned: PinnedRoot) -> bool:
    if history and history == pinned.history:
        return True
    if attached_checkout is None:
        return False
    origin = _checkout_origin(attached_checkout)
    return bool(origin) and origin == _checkout_origin(pinned.checkout)


def _checkout_origin(path: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(path), "remote", "get-url", "origin"],
        capture_output=True,
        text=True,
        env=sanitized_subprocess_environment(),
    )
    return result.stdout.strip()


def _repository_history(path: Path) -> frozenset[str]:
    result = subprocess.run(
        ["git", "-C", str(path), "rev-list", "--max-parents=0", "HEAD"],
        capture_output=True,
        text=True,
        env=sanitized_subprocess_environment(),
    )
    return frozenset(result.stdout.split()) if result.returncode == 0 else frozenset()


def _checkout_root(path: Path) -> Path | None:
    result = subprocess.run(
        ["git", "-C", str(path), "rev-parse", "--show-toplevel"],
        capture_output=True,
        text=True,
        env=sanitized_subprocess_environment(),
    )
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else None


def _pinned_roots(project_path: Path, pinned_checkouts: tuple[PinnedCheckout, ...]) -> list[PinnedRoot]:
    roots = []
    for pinned in pinned_checkouts:
        supplied_checkout, repository = pinned.checkout, pinned.repository
        pinned_ref = repository.ref if repository else None
        if supplied_checkout is None:
            continue
        if not pinned_ref:
            raise ValueError(f"The manifest pins no {pinned.label} ref to verify the supplied checkout against")
        checkout = _outside_project(supplied_checkout, project_path, f"{pinned.label} dependency")
        _verify_clean_checkout(checkout, pinned_ref, pinned.label)
        root = (checkout / pinned.attached_directory).resolve()
        if not root.is_relative_to(checkout) or not root.is_dir():
            raise ValueError(f"The {pinned.label} checkout has no {pinned.attached_directory} directory inside it to attach")
        roots.append(PinnedRoot(pinned.label, root, checkout, _repository_history(checkout)))
    return roots


def _verify_clean_checkout(checkout: Path, expected_commit: str, label: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{40}", expected_commit):
        raise ValueError(f"The {label} commit must be a full 40-character Git commit SHA")
    if Path(_git(checkout, "rev-parse", "--show-toplevel")).resolve() != checkout:
        raise ValueError(f"The {label} source must name its Git checkout root")
    commit = _git(checkout, "rev-parse", "HEAD")
    if commit != expected_commit.lower():
        raise ValueError(f"The {label} source commit mismatch: expected {expected_commit}, found {commit}")
    if _git(checkout, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError(f"The {label} source checkout has local changes; use a clean pinned dependency checkout")
    return commit


def _verify_source(source_path: Path, expected_commit: str, expected_series: str) -> tuple[str, str]:
    commit = _verify_clean_checkout(source_path, expected_commit, "Odoo")
    _verify_source_layout(source_path, expected_series)
    return commit, expected_series


def _verify_source_layout(source_path: Path, expected_series: str) -> None:
    if (
        not (source_path / "odoo" / "addons" / "base" / "__manifest__.py").is_file()
        or not (source_path / "addons" / "web" / "__manifest__.py").is_file()
    ):
        raise ValueError("Odoo source checkout must contain the core package and community addons")
    # Read release metadata without importing or executing dependency code.
    release_tree = ast.parse((source_path / "odoo" / "release.py").read_text(encoding="utf-8"))
    series = None
    for statement in release_tree.body:
        if isinstance(statement, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "version_info" for target in statement.targets
        ):
            if isinstance(statement.value, ast.Tuple) and len(statement.value.elts) >= 2:
                series = ".".join(str(ast.literal_eval(part)) for part in statement.value.elts[:2])
    if series is None:
        raise ValueError("Cannot determine the Odoo source series from release metadata")
    if series != expected_series:
        raise ValueError(f"Odoo source series mismatch: expected {expected_series}, found {series}")


def _project_module(
    project_path: Path, modules_path: Path, path_variables: dict[str, str], *, allow_settings_stubs: bool
) -> tuple[Path, ElementTree.Element, ElementTree.Element | None]:
    if modules_path.is_symlink():
        raise ValueError("IDE preparation cannot follow a symlinked modules.xml")
    if not modules_path.exists():
        if any(
            not allow_settings_stubs
            or path.is_symlink()
            or _read_xml(path).find("./component[@name='NewModuleRootManager']") is not None
            for path in modules_path.parent.glob("*.iml")
        ):
            raise ValueError("Existing module files have no modules.xml; reconcile the project in PyCharm first")
        module_name = project_path.name
        attributes = {"type": "PYTHON_MODULE", "version": "4"}
        pyproject_path = project_path / "pyproject.toml"
        if pyproject_path.is_file():
            pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
            project_table = pyproject.get("project", {})
            if not isinstance(project_table, dict):
                raise ValueError("Expected [project] to be a table in pyproject.toml")
            if "name" in project_table:
                module_name = project_table["name"]
                attributes["external.system.id"] = "pyproject.toml"
        if not isinstance(module_name, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", module_name):
            raise ValueError("Cannot derive a safe PyCharm module name from the tenant project")
        module_path = modules_path.parent / f"{module_name}.iml"
        if module_path.exists():
            module_path = module_path.with_name(f"{module_name}-odoo-sources.iml")
            if module_path.exists():
                raise ValueError("Existing IDE files reserve the generated module name; reconcile Project Structure first")
        module_root = ElementTree.Element("module", attributes)
        manager = ElementTree.SubElement(module_root, "component", {"name": "NewModuleRootManager"})
        content = ElementTree.SubElement(manager, "content", {"url": _idea_url(project_path)})
        ElementTree.SubElement(content, "excludeFolder", {"url": _idea_url(project_path / ".venv")})
        ElementTree.SubElement(manager, "orderEntry", {"type": "inheritedJdk"})
        ElementTree.SubElement(manager, "orderEntry", {"type": "sourceFolder", "forTests": "false"})
        modules_root = ElementTree.Element("project", {"version": "4"})
        component = ElementTree.SubElement(modules_root, "component", {"name": "ProjectModuleManager"})
        modules = ElementTree.SubElement(component, "modules")
        relative_path = f"$PROJECT_DIR$/.idea/{module_path.name}"
        ElementTree.SubElement(modules, "module", {"fileurl": f"file://{relative_path}", "filepath": relative_path})
        return module_path, module_root, modules_root
    modules_root = _read_xml(modules_path)
    candidates: list[tuple[Path, ElementTree.Element]] = []
    for module in modules_root.findall("./component[@name='ProjectModuleManager']/modules/module"):
        module_path = _idea_path(
            module.get("filepath") or module.get("fileurl", ""), project_path, modules_path.parent, path_variables
        )
        # Foreign projects in a multi-project window remain entirely untouched.
        if not module_path.is_relative_to(project_path) or module_path.suffix != ".iml":
            continue
        if module_path.is_symlink():
            raise ValueError("IDE preparation cannot follow a symlinked module")
        module_root = _read_xml(module_path)
        content_paths = [
            _idea_path(content.get("url", ""), project_path, _module_directory(module_path), path_variables).resolve()
            for content in module_root.findall("./component[@name='NewModuleRootManager']/content")
        ]
        if module_root.get("type") == "PYTHON_MODULE" and project_path in content_paths:
            candidates.append((module_path, module_root))
    if len(candidates) != 1:
        raise ValueError(
            "IDE preparation requires exactly one Python module rooted at the tenant; reconcile Project Structure first"
        )
    module_path, module_root = candidates[0]
    return module_path, module_root, None


def _idea_url(path: Path) -> str:
    # IntelliJ VFS URLs contain a raw path, not a percent-encoded URI.
    return "file://" + path.as_posix()


def _read_path_variables(path: Path | None) -> dict[str, str]:
    if path is None:
        return {}
    root = _read_xml(path.expanduser())
    components = root.findall("./component[@name='PathMacrosImpl']")
    if root.tag != "application" or len(components) != 1:
        raise ValueError("Expected one PathMacrosImpl component in the selected IDE's path.macros.xml")
    variables: dict[str, str] = {}
    for macro in components[0].findall("macro"):
        name, value = macro.get("name", ""), macro.get("value", "")
        if not name or "$" in name or name in {"PROJECT_DIR", "MODULE_DIR", "USER_HOME"} or name in variables:
            raise ValueError("IDE path variables contain an invalid, reserved, or duplicate name")
        if not value or "$" in value or not Path(value).is_absolute():
            raise ValueError(f"IDE path variable {name} must contain an absolute path without nested macros")
        variables[name] = value
    return variables


def _idea_path(value: str, project_path: Path, module_directory: Path, path_variables: dict[str, str]) -> Path:
    value = value.removeprefix("file://")
    variables: dict[str, str] = {
        **path_variables,
        "PROJECT_DIR": str(project_path),
        "MODULE_DIR": str(module_directory),
        "USER_HOME": str(Path.home()),
    }

    # Replace once: supplied values cannot introduce another macro or alter
    # the meaning of the IDE's built-in project/module variables.
    def expand_macro(match: re.Match[str]) -> str:
        name = match.group(1)
        if name in variables:
            return variables[name]
        return match.group(0)

    value = re.sub(r"\$([^$]+)\$", expand_macro, value)
    if not value or "$" in value or not Path(value).is_absolute():
        raise ValueError("Cannot resolve an existing IDE path; reconcile Project Structure first")
    return Path(os.path.abspath(value))


def _module_directory(module_path: Path) -> Path:
    # PyCharm's directory-based project store expands MODULE_DIR relative to
    # the project, even though its module file lives directly under .idea.
    return module_path.parent.parent if module_path.parent.name == ".idea" else module_path.parent


def _read_xml(path: Path) -> ElementTree.Element:
    parser = ElementTree.XMLParser(target=ElementTree.TreeBuilder(insert_comments=True))
    try:
        return ElementTree.parse(path, parser=parser).getroot()
    except ElementTree.ParseError as error:
        raise ValueError(f"Invalid IDE XML in {path.name}: {error}") from error


def _xml_bytes(root: ElementTree.Element) -> bytes:
    ElementTree.indent(root)
    return ElementTree.tostring(root, encoding="utf-8", xml_declaration=True) + b"\n"


def _require_local_file(project_path: Path, path: Path, *, require_ignored: bool) -> None:
    if path.is_symlink() or not path.resolve().is_relative_to(project_path):
        raise ValueError("IDE preparation cannot write through a symlink outside the project")
    relative_path = path.relative_to(project_path).as_posix()
    if _git(project_path, "ls-files", "--", relative_path):
        raise ValueError(f"Refusing to write machine-local Odoo source paths into tracked {relative_path}")
    if not require_ignored:
        return
    ignored = subprocess.run(
        ["git", "-C", str(project_path), "check-ignore", "-q", "--", relative_path],
        env=sanitized_subprocess_environment(),
    )
    if ignored.returncode != 0:
        raise ValueError(f"{relative_path} must already be Git-ignored before IDE preparation")


def _git(directory: Path, *arguments: str) -> str:
    result = subprocess.run(
        ["git", "-C", str(directory), *arguments],
        capture_output=True,
        text=True,
        env=sanitized_subprocess_environment(),
    )
    if result.returncode != 0:
        raise ValueError(f"Cannot read Git state in {directory}: {result.stderr.strip()}")
    return result.stdout.strip()
