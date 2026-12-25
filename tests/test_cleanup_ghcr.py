import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from odoo_devkit import cleanup_ghcr

DIGEST = "sha256:" + "a" * 64
COMMIT = "b" * 40
IMAGE = "ghcr.io/example/product"


def tag(number: int) -> str:
    return f"example-pr-{number}-{COMMIT}"


def version_row(version_id: int, tags: list[str]) -> dict[str, object]:
    return {"id": version_id, "name": DIGEST, "metadata": {"container": {"tags": tags}}}


class CleanupTests(unittest.TestCase):
    def test_all_tags_must_be_exact_closed_pull_request_build_tags(self) -> None:
        mixed_tags = [
            [tag(7), tag(8)],
            [tag(8), tag(7)],
            [tag(7), f"example-main-{COMMIT}"],
            [f"example-preview-7-{COMMIT}"],
            [f"{tag(7)}-amd64"],
            [tag(7).replace("example", "other")],
            [tag(7)[:-1]],
            [],
        ]
        selected_tags = [[tag(7)], [tag(7), tag(9)]]
        versions = [cleanup_ghcr.Version(index, DIGEST, tuple(tags)) for index, tags in enumerate(selected_tags + mixed_tags)]
        self.assertEqual(cleanup_ghcr.candidates(versions, {7, 9}, "example"), versions[:2])

    def test_protection_includes_digest_and_preview_reference(self) -> None:
        versions = [cleanup_ghcr.Version(1, DIGEST, (tag(7),))]
        payload = {
            "status": "ok",
            "protected_artifacts": {
                "schema_version": 1,
                "product": "example",
                "context": "",
                "warnings": [],
                "artifact_ids": [f"{IMAGE}@{DIGEST}"],
                "image_references": [f"{IMAGE}:{tag(7)}"],
                "image_digests": [],
            },
        }
        with TemporaryDirectory() as directory:
            path = Path(directory) / "protected.json"
            path.write_text(json.dumps(payload))
            references = cleanup_ghcr.protected_versions(path, IMAGE, "example", versions)
            self.assertEqual(
                references & cleanup_ghcr.image_references(IMAGE, versions[0]),
                {
                    f"{IMAGE}@{DIGEST}",
                    f"{IMAGE}:{tag(7)}",
                },
            )
            payload["protected_artifacts"]["warnings"] = ["A preview could not be read"]
            path.write_text(json.dumps(payload))
            with self.assertRaisesRegex(ValueError, "warning-free"):
                cleanup_ghcr.protected_versions(path, IMAGE, "example", versions)

    def test_reads_later_pages_and_rejects_repeated_or_invalid_rows(self) -> None:
        first = [{"id": number} for number in range(cleanup_ghcr.PAGE_SIZE)]
        last = {"id": cleanup_ghcr.PAGE_SIZE + 1}
        for ending in ([last], [first[0]], {"message": "error"}):
            with (
                self.subTest(ending=ending),
                patch.object(cleanup_ghcr, "github_request", side_effect=[(first, ""), (ending, "")]) as request,
            ):
                if ending == [last]:
                    self.assertEqual(list(cleanup_ghcr.pages("/inventory", "read-token")), [*first, last])
                    self.assertIn("page=2", request.call_args.args[0])
                else:
                    with self.assertRaises(ValueError):
                        list(cleanup_ghcr.pages("/inventory", "read-token"))

    def test_a_failed_or_incomplete_read_sends_no_delete(self) -> None:
        for final_read in (RuntimeError("API read failed"), ([], ""), ([{"id": 7, "name": DIGEST}], "")):
            responses = [
                ({"owner": {"type": "User"}}, ""),
                ({"version_count": 1}, ""),
                ([{"id": 70, "number": 7, "state": "closed"}], ""),
                final_read,
            ]
            with (
                self.subTest(final_read=final_read),
                patch.dict(
                    os.environ,
                    {
                        "GITHUB_REPOSITORY": "example/product",
                        "GITHUB_TOKEN": "read-token",
                        "GITHUB_DELETE_TOKEN": "delete-token",
                    },
                ),
                patch.object(
                    sys, "argv", ["cleanup_ghcr", "--delete", "--product", "example", "--protected-artifacts", "protected.json"]
                ),
                patch.object(Path, "read_text", return_value='[runtime]\ncontext = "example"'),
                patch.object(cleanup_ghcr, "github_request", side_effect=responses) as request,
            ):
                with self.assertRaises((RuntimeError, ValueError, KeyError)):
                    cleanup_ghcr.main()
                self.assertEqual(request.call_count, 4)
                self.assertTrue(all(call.kwargs.get("method", "GET") == "GET" for call in request.call_args_list))

    def test_report_never_deletes_and_uses_manifest_prefix_and_repository_package(self) -> None:
        responses = [
            ({"owner": {"type": "Organization"}}, ""),
            ({"version_count": 1}, ""),
            ([{"id": 70, "number": 7, "state": "closed"}], ""),
            ([version_row(700, [tag(7)])], ""),
        ]
        with (
            patch.dict(os.environ, {"GITHUB_REPOSITORY": "example/product", "GITHUB_TOKEN": "read-token"}, clear=True),
            patch.object(sys, "argv", ["cleanup_ghcr"]),
            patch.object(Path, "read_text", return_value='[runtime]\ncontext = "example"'),
            patch.object(cleanup_ghcr, "github_request", side_effect=responses) as request,
            patch("builtins.print") as report,
        ):
            cleanup_ghcr.main()
        self.assertEqual(request.call_count, 4)
        self.assertIn("/orgs/example/packages/container/product/versions?", request.call_args.args[0])
        self.assertTrue(all(call.kwargs.get("method", "GET") == "GET" for call in request.call_args_list))
        self.assertIn("Deleted versions: 0", report.call_args.args[0])
        self.assertIn(f"700 {DIGEST} ({tag(7)})", report.call_args.args[0])
