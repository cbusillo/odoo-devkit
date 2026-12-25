from __future__ import annotations

import os
from pathlib import Path

MAX_WORKERS = 4
BYTES_PER_WORKER = 3 * 1024**3


def read_fields(path: Path) -> list[str]:
    try:
        return path.read_text().split()
    except OSError:
        return []


def cgroup_paths(controller: str, groups: dict[str, str], mount: Path) -> list[Path]:
    if controller in groups:
        root, relative = mount / controller, groups[controller]
    else:
        root, relative = mount, groups.get("", "/")
    group = root / relative.removeprefix("/")
    return [group, *(parent for parent in group.parents if parent.is_relative_to(root))]


def cpu_limit(group: Path) -> int | None:
    fields = read_fields(group / "cpu.max")
    if not fields:
        fields = read_fields(group / "cpu.cfs_quota_us") + read_fields(group / "cpu.cfs_period_us")
    match fields:
        case [quota, period] if quota not in {"max", "-1"}:
            return int(quota) // int(period)
        case _:
            return None


def memory_headroom(group: Path) -> int | None:
    limit = read_fields(group / "memory.max") or read_fields(group / "memory.limit_in_bytes")
    used = read_fields(group / "memory.current") or read_fields(group / "memory.usage_in_bytes")
    if not limit or not used or limit[0] == "max":
        return None
    stat = iter(read_fields(group / "memory.stat"))
    reclaimable = dict(zip(stat, stat, strict=True))
    inactive = reclaimable.get("total_inactive_file", reclaimable.get("inactive_file", "0"))
    return max(0, int(limit[0]) - int(used[0]) + int(inactive))


def worker_capacity(proc: Path = Path("/proc"), cgroups: Path = Path("/sys/fs/cgroup")) -> int:
    groups = {
        controller: path
        for entry in read_fields(proc / "self/cgroup")
        for _, controllers, path in [entry.split(":", 2)]
        for controller in controllers.split(",")
    }
    cores = len(os.sched_getaffinity(0))
    for group in cgroup_paths("cpu", groups, cgroups):
        if (limit := cpu_limit(group)) is not None:
            cores = min(cores, limit)
    memory = 0
    meminfo = read_fields(proc / "meminfo")
    if "MemAvailable:" in meminfo:
        memory = int(meminfo[meminfo.index("MemAvailable:") + 1]) * 1024
    for group in cgroup_paths("memory", groups, cgroups):
        if (headroom := memory_headroom(group)) is not None:
            memory = min(memory, headroom)
    return max(1, min(MAX_WORKERS, cores // 2, memory // BYTES_PER_WORKER))
