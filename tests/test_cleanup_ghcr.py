import os
import sys
import unittest
from http import HTTPStatus
from io import StringIO
from pathlib import Path
from unittest.mock import Mock, patch
from unittest.mock import call as mock_call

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

    def test_delete_keeps_versions_tagged_both_main_and_pr_and_logs_deletions(self) -> None:
        responses = [
            ({"owner": {"type": "User"}}, ""),
            ({"version_count": 3}, ""),
            ([{"id": 70, "number": 7, "state": "closed"}], ""),
            ([version_row(701, [f"example-main-{COMMIT}", tag(7)]), version_row(702, [tag(7)]), version_row(703, [tag(7)])], ""),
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

    @staticmethod
    def test_delete_retries_the_same_version_after_a_rate_limit() -> None:
        version_path = "/versions/7"
        minimum_wait = 120
        throttled = cleanup_ghcr.DeleteRateLimitError(version_path, HTTPStatus.TOO_MANY_REQUESTS, minimum_wait)
        with (
            patch.object(cleanup_ghcr, "github_request", side_effect=[throttled, (None, "")]) as request,
            patch.object(cleanup_ghcr.time, "sleep") as sleep,
            patch.object(sys, "stdout", new_callable=StringIO),
        ):
            cleanup_ghcr.delete_version(version_path, "delete-token")
        sleep.assert_called_once_with(minimum_wait)
        assert request.call_args_list == [mock_call(version_path, "delete-token", method="DELETE")] * 2

    def test_ordinary_forbidden_delete_is_not_retried(self) -> None:
        response = Mock(status=HTTPStatus.FORBIDDEN)
        response.getheader.side_effect = lambda _name, default=None: default
        response.read.return_value = b'{"message": "Resource not accessible by integration"}'
        with (
            patch.object(cleanup_ghcr.http.client, "HTTPSConnection") as connection,
            patch.object(cleanup_ghcr.time, "sleep") as sleep,
            self.assertRaisesRegex(RuntimeError, "403 for DELETE"),  # noqa: PT027
        ):
            connection.return_value.getresponse.return_value = response
            cleanup_ghcr.delete_version("/versions/7", "delete-token")
        sleep.assert_not_called()
        connection.return_value.request.assert_called_once()

    @staticmethod
    def test_primary_rate_limit_waits_until_reset() -> None:
        response = Mock(status=HTTPStatus.FORBIDDEN)
        now = 1000
        reset_at = 1075
        headers = {"Retry-After": "20", "X-RateLimit-Remaining": "0", "X-RateLimit-Reset": str(reset_at)}
        response.getheader.side_effect = headers.get
        with patch.object(cleanup_ghcr.time, "time", return_value=now):
            assert cleanup_ghcr.rate_limit_wait(response) == reset_at - now
