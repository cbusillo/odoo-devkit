import os
import sys
import unittest
from io import StringIO
from pathlib import Path
from unittest.mock import patch

from odoo_devkit import cleanup_ghcr

DIGEST = "sha256:" + "a" * 64
COMMIT = "b" * 40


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

    def test_delete_sends_no_delete_after_failed_or_incomplete_inventory(self) -> None:
        eligible_version = version_row(700, [tag(7)])
        for final_reads in (
            [([eligible_version], 'rel="next"'), RuntimeError("API read failed")],
            [([eligible_version], 'rel="next"'), ([], "")],
            [([eligible_version], "")],
            [([eligible_version, {"id": 701, "name": DIGEST}], "")],
        ):
            responses = [
                ({"owner": {"type": "User"}}, ""),
                ({"version_count": 2}, ""),
                ([{"id": 70, "number": 7, "state": "closed"}], ""),
                *final_reads,
            ]
            with (
                self.subTest(final_reads=final_reads),
                patch.dict(
                    os.environ,
                    {
                        "GITHUB_REPOSITORY": "example/product",
                        "GITHUB_TOKEN": "read-token",
                        "GITHUB_DELETE_TOKEN": "delete-token",
                    },
                ),
                patch.object(sys, "argv", ["cleanup_ghcr", "--delete"]),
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

    def test_delete_pauses_and_stops_at_a_failed_delete(self) -> None:
        responses = [
            ({"owner": {"type": "User"}}, ""),
            ({"version_count": 4}, ""),
            ([{"id": 70, "number": 7, "state": "closed"}], ""),
            (
                [
                    version_row(701, [f"example-main-{COMMIT}", tag(7)]),
                    *(version_row(number, [tag(7)]) for number in (702, 703, 704)),
                ],
                "",
            ),
            (None, ""),
            RuntimeError("delete refused"),
        ]
        with (
            patch.dict(
                os.environ,
                {
                    "GITHUB_REPOSITORY": "example/product",
                    "GITHUB_TOKEN": "read-token",
                    "GITHUB_DELETE_TOKEN": "delete-token",
                },
                clear=True,
            ),
            patch.object(sys, "argv", ["cleanup_ghcr", "--delete"]),
            patch.object(Path, "read_text", return_value='[runtime]\ncontext = "example"'),
            patch.object(cleanup_ghcr, "github_request", side_effect=responses) as request,
            patch.object(sys, "stdout", new_callable=StringIO) as report,
            patch.object(cleanup_ghcr.time, "sleep") as sleep,
            self.assertRaisesRegex(RuntimeError, "delete refused"),  # noqa: PT027
        ):
            cleanup_ghcr.main()
        writes = [call for call in request.call_args_list if call.kwargs.get("method") == "DELETE"]
        assert [call.args[0].rsplit("/", 1)[-1] for call in writes] == ["702", "703"]
        assert all(call.args[1] == "delete-token" for call in writes)
        assert "Deleted 702" in report.getvalue()
        assert "Deleted 703" not in report.getvalue()
        sleep.assert_called_once_with(cleanup_ghcr.DELETE_INTERVAL)
