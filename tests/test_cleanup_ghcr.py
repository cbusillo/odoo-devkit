import os
import sys
import unittest
from io import StringIO
from pathlib import Path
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
    @staticmethod
    def test_all_tags_must_be_exact_closed_pull_request_build_tags() -> None:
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
        assert cleanup_ghcr.candidates(versions, {7, 9}, "example") == versions[:2]

    def test_protection_includes_digest_and_preview_reference(self) -> None:
        versions = [cleanup_ghcr.Version(1, DIGEST, (tag(7),))]
        inventory = {
            "schema_version": 1,
            "product": "example",
            "context": "",
            "warnings": [],
            "artifact_ids": [f"{IMAGE}@{DIGEST}"],
            "image_references": [f"{IMAGE}:{tag(7)}"],
            "image_digests": [],
        }
        payload = {"status": "ok", "protected_artifacts": inventory}
        references = cleanup_ghcr.protected_versions(payload, IMAGE, "example", versions)
        assert references & cleanup_ghcr.image_references(IMAGE, versions[0]) == {
            f"{IMAGE}@{DIGEST}",
            f"{IMAGE}:{tag(7)}",
        }
        with self.assertRaisesRegex(ValueError, "no references"):  # noqa: PT027
            cleanup_ghcr.protected_versions(payload, "ghcr.io/example/other", "example", versions)
        inventory["warnings"] = ["A preview could not be read"]
        with self.assertRaisesRegex(ValueError, "warning-free"):  # noqa: PT027
            cleanup_ghcr.protected_versions(payload, IMAGE, "example", versions)

    def test_reads_later_pages_and_rejects_repeated_or_invalid_rows(self) -> None:
        first = [{"id": number} for number in range(cleanup_ghcr.PAGE_SIZE)]
        last = {"id": cleanup_ghcr.PAGE_SIZE + 1}
        for ending in ([last], [first[0]], {"message": "error"}):
            with (
                self.subTest(ending=ending),
                patch.object(cleanup_ghcr, "github_request", side_effect=[(first, ""), (ending, "")]) as request,
            ):
                if ending == [last]:
                    assert list(cleanup_ghcr.pages("/inventory", "read-token")) == [*first, last]
                    assert "page=2" in request.call_args.args[0]
                else:
                    with self.assertRaises(ValueError):  # noqa: PT027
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
                    sys,
                    "argv",
                    ["cleanup_ghcr", "--delete", "--product", "example", "--launchplane-url", "https://launchplane.example"],
                ),
                patch.object(Path, "read_text", return_value='[runtime]\ncontext = "example"'),
                patch.object(cleanup_ghcr, "github_request", side_effect=responses) as request,
            ):
                with self.assertRaises((RuntimeError, ValueError, KeyError)):  # noqa: PT027
                    cleanup_ghcr.main()
                assert request.call_count == len(responses)
                assert all(call.kwargs.get("method", "GET") == "GET" for call in request.call_args_list)

    @staticmethod
    def test_report_never_deletes_and_uses_manifest_prefix_and_repository_package() -> None:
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
            patch.object(sys, "stdout", new_callable=StringIO) as report,
        ):
            cleanup_ghcr.main()
        assert request.call_count == len(responses)
        assert "/orgs/example/packages/container/product/versions?" in request.call_args.args[0]
        assert all(call.kwargs.get("method", "GET") == "GET" for call in request.call_args_list)
        assert "Deleted versions: 0" in report.getvalue()
        assert f"700 {DIGEST} ({tag(7)})" in report.getvalue()

    def test_delete_skips_protected_versions_and_reports_success_before_a_refusal(self) -> None:
        responses = [
            ({"owner": {"type": "User"}}, ""),
            ({"version_count": 3}, ""),
            ([{"id": 70, "number": 7, "state": "closed"}], ""),
            ([version_row(701, [f"example-main-{COMMIT}"]), version_row(702, [tag(7)]), version_row(703, [tag(7)])], ""),
            (None, ""),
            RuntimeError("delete refused"),
        ]
        protected = {
            "status": "ok",
            "protected_artifacts": {
                "schema_version": 1,
                "product": "example",
                "context": "",
                "warnings": [],
                "artifact_ids": [],
                "image_references": [f"{IMAGE}:example-main-{COMMIT}"],
                "image_digests": [],
            },
        }
        with (
            patch.dict(
                os.environ,
                {
                    "GITHUB_REPOSITORY": "example/product",
                    "GITHUB_TOKEN": "read-token",
                    "GITHUB_DELETE_TOKEN": "delete-token",
                    "LAUNCHPLANE_READ_TOKEN": "protection-token",
                },
                clear=True,
            ),
            patch.object(
                sys, "argv", ["cleanup_ghcr", "--delete", "--product", "example", "--launchplane-url", "https://launchplane.example"]
            ),
            patch.object(Path, "read_text", return_value='[runtime]\ncontext = "example"'),
            patch.object(cleanup_ghcr, "launchplane_protection", return_value=protected),
            patch.object(cleanup_ghcr, "github_request", side_effect=responses) as request,
            patch.object(sys, "stdout", new_callable=StringIO) as report,
            self.assertRaisesRegex(RuntimeError, "delete refused"),  # noqa: PT027
        ):
            cleanup_ghcr.main()
        writes = [call for call in request.call_args_list if call.kwargs.get("method") == "DELETE"]
        assert [call.args[0].rsplit("/", 1)[-1] for call in writes] == ["702", "703"]
        assert all(call.args[1] == "delete-token" for call in writes)
        assert "Deleted 702" in report.getvalue()
        assert "Deleted 703" not in report.getvalue()
