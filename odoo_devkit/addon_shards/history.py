from __future__ import annotations

import io
import json
import os
import re
import zlib
from zipfile import BadZipFile, ZipFile

import requests

from .inventory import class_method_seconds

_ARTIFACT_NAME = re.compile(r"(?:[\w.-]+-)?addon-test(?:-evidence|s)(?:-\d+)?")
_WORKER_LOG = re.compile(r"shards/\d+\.log$")
_MAX_ARCHIVE_BYTES = 8 * 1024 * 1024
_MAX_EVIDENCE_BYTES = 64 * 1024 * 1024
_MAX_CANDIDATES = 4
_REQUEST_TIMEOUT = 5


class UnusableTimingEvidence(ValueError):
    pass


def _failure_reason(error: Exception) -> str:
    if isinstance(error, requests.HTTPError) and error.response is not None:
        return f"HTTP {error.response.status_code}"
    if isinstance(error, UnusableTimingEvidence):
        return str(error)
    return type(error).__name__


def timings_from_archive(archive: ZipFile, addons: list[str], version: str) -> dict[str, float]:
    if sum(member.file_size for member in archive.infolist()) > _MAX_EVIDENCE_BYTES:
        raise UnusableTimingEvidence("evidence is too large")
    result = json.loads(archive.read("result.json"))
    if result["state"] != "passed":
        raise UnusableTimingEvidence("validation did not pass")
    if result["addons"] != addons or result["odoo_version"] != version:
        raise UnusableTimingEvidence("addon selection or Odoo series changed")
    worker_logs = sorted(name for name in archive.namelist() if _WORKER_LOG.fullmatch(name))
    if worker_logs:
        exits = json.loads(archive.read("shards/0-exits.json"))
        if not isinstance(exits, dict) or any(exits.values()) or worker_logs != [f"shards/{worker}.log" for worker in sorted(exits)]:
            raise UnusableTimingEvidence("worker logs or exits are incomplete")
    timings: dict[str, float] = {}
    for name in worker_logs or ["odoo.log"]:
        observed = class_method_seconds(archive.read(name).decode())
        if timings.keys() & observed.keys():
            raise UnusableTimingEvidence("a class appeared in multiple workers")
        timings.update(observed)
    return timings


def read_timing_history(addons: list[str], version: str) -> dict[str, float]:
    token = os.environ.get("ADDON_CI_HISTORY_TOKEN")
    if not token:
        return {}
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    try:
        endpoint = f"{os.environ['GITHUB_API_URL']}/repos/{os.environ['GITHUB_REPOSITORY']}/actions/artifacts"
        current_run = int(os.environ["GITHUB_RUN_ID"])
        response = requests.get(endpoint, params={"per_page": 100}, headers=headers, timeout=_REQUEST_TIMEOUT)
        response.raise_for_status()
        candidates = [
            artifact
            for artifact in response.json()["artifacts"]
            if type(artifact["id"]) is int
            and _ARTIFACT_NAME.fullmatch(artifact["name"])
            and not artifact["expired"]
            and 0 < artifact["size_in_bytes"] <= _MAX_ARCHIVE_BYTES
            and (run := artifact.get("workflow_run"))
            and run["id"] != current_run
            and run["head_repository_id"] == run["repository_id"]
        ]
    except (requests.RequestException, KeyError, TypeError, ValueError) as error:
        print(f"Addon timing history unavailable ({_failure_reason(error)}). Using method counts.")
        return {}
    for artifact in sorted(candidates, key=lambda item: item["id"], reverse=True)[:_MAX_CANDIDATES]:
        try:
            with requests.get(
                f"{endpoint}/{artifact['id']}/zip", headers=headers, timeout=_REQUEST_TIMEOUT, stream=True
            ) as response:
                response.raise_for_status()
                data = io.BytesIO()
                for chunk in response.iter_content(chunk_size=65536):
                    data.write(chunk)
                    if data.tell() > _MAX_ARCHIVE_BYTES:
                        raise UnusableTimingEvidence("download is too large")
            with ZipFile(data) as archive:
                timings = timings_from_archive(archive, addons, version)
        except (requests.RequestException, OSError, BadZipFile, KeyError, TypeError, ValueError, RuntimeError, zlib.error) as error:
            print(f"Skipped addon timing artifact {artifact['id']} ({_failure_reason(error)}).")
            continue
        if timings:
            print(f"Loaded addon timings for {len(timings)} classes from artifact {artifact['id']}")
            return timings
    print("No usable addon timing history. Using method counts.")
    return {}
