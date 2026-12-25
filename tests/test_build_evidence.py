import json
import tempfile
import unittest
from pathlib import Path

from odoo_devkit.build_evidence import prepare_plan, report_manifest


class BuildEvidenceTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "artifact-manifest.json"
        self.manifest = {
            "artifact_id": "artifact-fixture",
            "source_commit": "fixture-source",
            "image": {"repository": "example/tenant", "digest": "sha256:" + "0" * 64},
            "odoo_install_modules": ["base"],
            "release_compatibility": {"modules": [{"name": "base"}, {"name": "extra"}]},
        }
        self.path.write_text(json.dumps(self.manifest), encoding="utf-8")

    def test_extra_install_root_must_be_examined_and_is_listed_once(self) -> None:
        result = report_manifest(self.path, source="fixture-source", install_roots=["base", "extra", "extra"])
        updated = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(updated, self.manifest | {"odoo_install_modules": ["base", "extra"]})
        self.assertEqual(result["image"], f"{self.manifest['image']['repository']}@{self.manifest['image']['digest']}")

    def test_refuses_unexamined_install_root(self) -> None:
        with self.assertRaisesRegex(ValueError, "missing"):
            report_manifest(self.path, source="fixture-source", install_roots=["missing"])
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), self.manifest)

    def test_refuses_manifest_from_another_commit(self) -> None:
        with self.assertRaisesRegex(ValueError, "source commit"):
            report_manifest(self.path, source="old-source", install_roots=[])

    def test_plan_requires_manual_dispatch_of_the_exact_default_commit(self) -> None:
        valid = {
            "event": "workflow_dispatch",
            "ref": "refs/heads/main",
            "default_branch": "main",
            "source": "fixture-source",
            "expected": "fixture-source",
            "plan_json": "{}",
        }
        for wrong in ({"event": "push"}, {"ref": "refs/heads/task"}, {"expected": "old-source"}):
            with self.subTest(wrong=wrong), self.assertRaisesRegex(ValueError, "exact current default-branch"):
                prepare_plan(self.path, **(valid | wrong))
        self.assertEqual(json.loads(self.path.read_text(encoding="utf-8")), self.manifest)
