from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from typing import Any

from .addon_shards.inventory import read_inventory
from .manifest import WorkspaceManifest


def sample_memory(stop: Event) -> int:
    units = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}
    peak = 0
    while not stop.is_set():
        result = subprocess.run(
            ["docker", "stats", "--no-stream", "--format", "{{.Name}} {{.MemUsage}}"],
            capture_output=True, text=True, timeout=15,
        )
        combined = 0
        for line in result.stdout.splitlines():
            if match := re.match(r"odoo-addon-ci-\S+\s+([\d.]+)([KMG]iB|B)\s", line):
                combined += int(float(match[1]) * units[match[2]])
        peak = max(peak, combined)
        stop.wait(1)
    return peak


def prove_addon_workers(manifest: WorkspaceManifest, output: Path) -> None:
    if (
        os.environ.get("GITHUB_WORKFLOW_REF") != "cbusillo/odoo-tenant-opw/.github/workflows/build-tool-drift.yml@refs/heads/main"
        or os.environ.get("GITHUB_EVENT_NAME") != "workflow_dispatch"
    ):
        return
    tenant = manifest.manifest_directory
    devkit = Path(__file__).resolve().parent.parent
    proof_arm = "before"
    token = json.loads(os.environ["ODOO_DEVKIT_RUNTIME_ENVIRONMENT_JSON"])["environment"]
    environment = {key: value for key, value in os.environ.items() if key != "ODOO_DEVKIT_RUNTIME_ENVIRONMENT_JSON"}
    with tempfile.TemporaryDirectory(dir=output.parent, prefix="addon-worker-proof-") as tmp:
        working = Path(tmp)
        results = working / "results"
        if proof_arm == "before":
            baseline = working / "baseline"
            subprocess.run(["git", "clone", "--quiet", "--no-hardlinks", str(devkit), str(baseline)], check=True, env=environment)
            subprocess.run(
                ["git", "-C", str(baseline), "checkout", "--quiet", "--detach", "7d0d884edb869d14dcd6142cee66691eb8171c0b"],
                check=True, env=environment,
            )
            devkit = baseline
        cmd = [
            "uv", "--directory", str(devkit), "run", "--locked", "python", "-m", "odoo_devkit.addon_ci",
            "--tenant", str(tenant), "--addons-root", str(tenant / "addons"),
            "--support-root", str(tenant.parent / "odoo-shared-addons"), "--output", str(results),
        ]
        if proof_arm == "before":
            cmd += ["--parallel-workers", "4"]
        subprocess.run(
            ["docker", "login", "ghcr.io", "--username", token["GHCR_USERNAME"], "--password-stdin"],
            input=token["GHCR_READ_TOKEN"], text=True, check=True, env=environment, capture_output=True,
        )
        stop = Event()
        with ThreadPoolExecutor(max_workers=1) as pool:
            memory = pool.submit(sample_memory, stop)
            try:
                subprocess.run(cmd, check=True, env=environment)
            finally:
                stop.set()
                subprocess.run(["docker", "logout", "ghcr.io"], check=True, env=environment, capture_output=True)
            peak = memory.result()
        inventories = [read_inventory(log.read_text()) for log in sorted(results.glob("shards/*.log"))]
        proof: dict[str, Any] = json.loads((results / "result.json").read_text())
        for kind in ("at_install", "post_install", "hoot", "tours"):
            proof[kind] = sorted(item for inventory in inventories for item in getattr(inventory, kind))
        proof.update(
            peak_working_set_bytes=peak,
            post_install_workers=sum(log.stem.isdecimal() for log in results.glob("shards/*.log")),
            baseline_diff=proof_arm,
            affinity_cpus=len(os.sched_getaffinity(0)),
            runner_cpu_max=Path("/sys/fs/cgroup/cpu.max").read_text().strip(),
            runner_memory_max=Path("/sys/fs/cgroup/memory.max").read_text().strip(),
        )
        receipt = json.loads(output.read_text())
        receipt["addon_worker_proof"] = proof
        output.write_text(json.dumps(receipt, indent=2))
        print("Addon worker proof:", {key: proof[key] for key in ("tests", "post_install_workers", "seconds", "peak_working_set_bytes")}, file=sys.stderr)
