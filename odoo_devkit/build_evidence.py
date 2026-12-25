import json
import os
import sys
from pathlib import Path

from odoo_devkit.artifact_provenance import load_examined_input_plan


def prepare_plan(path: Path, *, plan_json: str, event: str, ref: str, default_branch: str, source: str, expected: str) -> None:
    if event != "workflow_dispatch" or ref != f"refs/heads/{default_branch}" or source != expected:
        message = "Preparation requires a manual run at the exact current default-branch commit"
        raise ValueError(message)
    path.write_text(plan_json, encoding="utf-8")
    plan = load_examined_input_plan(path)
    path.write_text(json.dumps(plan, sort_keys=True) + "\n", encoding="utf-8")


def report_manifest(path: Path, *, source: str, install_roots: list[str]) -> dict[str, str]:
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest["source_commit"] != source:
        message = "Manifest source commit does not match the build"
        raise ValueError(message)
    if install_roots:
        examined = {item["name"] for item in manifest["release_compatibility"]["modules"]}
        missing = set(install_roots) - examined
        if missing:
            message = f"Install roots absent from the examined image: {', '.join(sorted(missing))}"
            raise ValueError(message)
        manifest["odoo_install_modules"] = list(dict.fromkeys([*manifest["odoo_install_modules"], *install_roots]))
        path.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    image = manifest["image"]
    return {
        "artifact_id": manifest["artifact_id"],
        "image": f"{image['repository']}@{image['digest']}",
        "image_digest": image["digest"],
        "source_commit": source,
    }


def main() -> None:
    env = os.environ
    match sys.argv[1:]:
        case ["prepare"]:
            prepare_plan(
                Path(env["RUNNER_TEMP"]) / "examined-input-plan.json",
                plan_json=env["EXAMINED_INPUT_PLAN"],
                event=env["GITHUB_EVENT_NAME"],
                ref=env["GITHUB_REF"],
                default_branch=env["DEFAULT_BRANCH"],
                source=env["SOURCE_COMMIT"],
                expected=env["EXPECTED_SOURCE_COMMIT"],
            )
        case ["report"]:
            outputs = report_manifest(
                Path(env["MANIFEST_FILE"]), source=env["SOURCE_COMMIT"], install_roots=env["INSTALL_ROOTS"].split()
            )
            with Path(env["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
                output.writelines(f"{key}={value}\n" for key, value in outputs.items())
            with Path(env["GITHUB_STEP_SUMMARY"]).open("a", encoding="utf-8") as summary:
                summary.write("| Field | Value |\n| --- | --- |\n")
                summary.writelines(f"| {key} | `{value}` |\n" for key, value in outputs.items())
        case _:
            message = "Expected prepare or report"
            raise SystemExit(message)


if __name__ == "__main__":
    main()
