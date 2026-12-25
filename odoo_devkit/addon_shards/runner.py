from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from contextlib import ExitStack, suppress
from pathlib import Path

from .inventory import Inventory, read_inventory, same_inventory, split_classes
from .resources import worker_capacity

EVIDENCE = Path("/tmp/addon-results")


def shard_port(part: str) -> str:
    return str(8069 + int(part))


class ParallelRun:
    def __init__(self, arguments: list[str], workers: int, work: Path) -> None:
        self.arguments = arguments
        self.workers = workers
        self.installed: list[str] = []
        self.work = work
        self.seed = self.option("--database")
        self.seed_data = Path(self.option("--data-dir"))
        self.timeout = int(self.option("--limit-time-real"))
        self.deadline = time.monotonic() + self.timeout
        self.groups: list[list[str]] = []
        self.connection = ["-h", self.option("--db_host"), "-U", self.option("--db_user")]

    def option(self, name: str) -> str:
        return self.arguments[self.arguments.index(name) + 1]

    def database(self, part: str) -> str:
        return self.seed if part == "seed" else f"{self.seed}_{part}"

    def postgres(self, program: str, *args: str, sql_input: str | None = None) -> str:
        return subprocess.run(
            [program, *self.connection, *args], input=sql_input, check=True, capture_output=True, text=True, timeout=30
        ).stdout.strip()

    def query(self, database: str, sql: str) -> list[str]:
        return self.postgres("psql", "-XAt", "-v", "ON_ERROR_STOP=1", "-d", database, "-c", sql).splitlines()

    def drop_clone(self, db: str) -> None:
        self.postgres("dropdb", "--force", db)

    def start(self, part: str) -> subprocess.Popen:
        args = list(self.arguments)
        if part != "seed":
            db = self.database(part)
            init = args.index("--init")
            del args[init : init + 2]
            args[args.index("--database") + 1] = db
            args[args.index("--data-dir") + 1] = str(self.work / db)
            args.extend(["--http-port", shard_port(part)])
        temp = self.work / part
        temp.mkdir()
        environment = {
            **os.environ,
            "TMPDIR": str(temp),
            "ADDON_TEST_WORK": str(self.work),
            "ADDON_TEST_PART": part,
            "ODOO_SOURCE_BIN": str(Path(__file__).with_name("suite.py")),
        }
        with (EVIDENCE / f"{part}.log").open("x") as output:
            return subprocess.Popen(
                ["/odoo/odoo-bin", *args], stdout=output.fileno(), stderr=subprocess.STDOUT, env=environment, start_new_session=True
            )

    def validate(self, part: str) -> Inventory:
        observed = read_inventory((EVIDENCE / f"{part}.log").read_text())
        db = self.database(part)
        if observed.database != db:
            raise ValueError(f"Worker {part} reported database {observed.database}, expected {db}")
        installed = self.query(db, "SELECT name FROM ir_module_module WHERE state='installed' ORDER BY name")
        if part == "seed":
            same_inventory(observed.post_install, [], "seed post-install")
            self.installed = installed
        else:
            same_inventory(observed.at_install, [], "worker at-install")
            same_inventory(observed.post_install, self.groups[int(part)], "worker post-install")
            same_inventory(installed, self.installed, "installed modules")
        return observed

    def run_parts(self, parts: list[str]) -> dict[str, Inventory]:
        processes = {}
        results = {}
        try:
            for part in parts:
                processes[part] = self.start(part)
            pending = set(parts)
            while pending:
                if time.monotonic() >= self.deadline:
                    raise TimeoutError(f"Shared {self.timeout}s addon deadline expired with {sorted(pending)} running")
                for part in sorted(pending):
                    code = processes[part].poll()
                    if code is not None:
                        if code:
                            print((EVIDENCE / f"{part}.log").read_text(), flush=True)
                            raise ValueError(f"Addon worker {part} exited {code}")
                        results[part] = self.validate(part)
                        pending.remove(part)
                if pending:
                    time.sleep(0.05)
        finally:
            for process in processes.values():
                if process.poll() is None:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
            codes = {part: proc.wait(timeout=10) for part, proc in processes.items()}
            (EVIDENCE / f"{parts[0]}-exits.json").write_text(json.dumps(codes))
        return results

    def run(self, method_seconds: dict[str, float] | None = None) -> int:
        seed = self.run_parts(["seed"])["seed"]
        discovered = json.loads((self.work / "selection.json").read_text())["tests"]
        self.groups = split_classes(discovered, self.workers, method_seconds)
        print(f"Running {len(self.groups)} post-install workers", flush=True)
        (self.work / "groups.json").write_text(json.dumps(self.groups))
        with ExitStack() as cleanup:
            parts = [str(index) for index in range(len(self.groups))]
            for part in parts:
                db = self.database(part)
                self.postgres("createdb", "-T", self.seed, db)
                cleanup.callback(self.drop_clone, db)
                self.postgres(
                    "psql",
                    "-X",
                    "-v",
                    "ON_ERROR_STOP=1",
                    f"--set=shard_url=http://127.0.0.1:{shard_port(part)}",
                    "-d",
                    db,
                    sql_input="UPDATE ir_config_parameter SET value = :'shard_url' WHERE key IN ('report.url', 'web.base.url');",
                )
                dest = self.work / db
                shutil.copytree(self.seed_data, dest)
                filestore = dest / "filestore" / self.seed
                if filestore.exists():
                    filestore.rename(filestore.with_name(db))
            if parts:
                self.run_parts(parts)
        databases = self.query("postgres", "SELECT datname FROM pg_database WHERE datname NOT IN ('template0','template1')")
        same_inventory(databases, ["postgres", self.seed], "remaining databases")
        return len(seed.at_install) + len(discovered)


def main() -> None:
    EVIDENCE.mkdir()
    settings = json.loads((Path(__file__).resolve().parent.parent / "settings.json").read_text())
    with tempfile.TemporaryDirectory(dir="/tmp", prefix="s") as temporary:
        workers = min(settings["capacity"], worker_capacity())
        run = ParallelRun(sys.argv[1:], workers, Path(temporary))
        total = run.run(settings["method_seconds"])
    (EVIDENCE / "counts.json").write_text(json.dumps({"tests": total, "post_install_workers": len(run.groups)}))
    print(f"Completed post-install workers: {total} native tests across both phases")


if __name__ == "__main__":
    main()
