from __future__ import annotations

import argparse
import fcntl
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tarfile
import tempfile
from collections.abc import Iterator
from contextlib import ExitStack, contextmanager, suppress
from pathlib import Path
from threading import Event, Thread
from typing import BinaryIO, NamedTuple

CONFIG_ENV = "ODOO_ADDON_CI_RUNNER"
CANCELED = 128 + signal.SIGINT


def runner_config() -> tuple[list[str], Path, str]:
    config_path = os.environ.get(CONFIG_ENV)
    if not config_path:
        msg = f"Set {CONFIG_ENV} to the private runner configuration file"
        raise ValueError(msg)
    config = json.loads(Path(config_path).read_text())
    if not isinstance(config, dict):
        msg = "Runner configuration must be a JSON object"
        raise ValueError(msg)
    command = config.get("command")
    lock_path = config.get("lock_dir")
    database_image = config.get("database_image")
    if not isinstance(command, list) or not command or not all(isinstance(word, str) and word for word in command):
        msg = "Runner command must be a nonempty argv array"
        raise ValueError(msg)
    if not isinstance(lock_path, str) or not Path(lock_path).is_absolute():
        msg = "Runner lock directory must be absolute"
        raise ValueError(msg)
    if not isinstance(database_image, str):
        msg = "Runner configuration requires a database_image"
        raise ValueError(msg)
    return command, Path(lock_path), database_image


def add_tracked_tree(bundle: tarfile.TarFile, source: Path, destination: str) -> None:
    files = subprocess.check_output(  # noqa: S603
        ["git", "-C", str(source), "ls-files", "-t", "--cached", "--others", "--exclude-standard", "-z"],  # noqa: S607
    )
    for entry in sorted(set(files.split(b"\0")) - {b""}):
        relative = Path(os.fsdecode(entry[2:]))
        if entry.startswith(b"? "):
            message = f"Stage or ignore the untracked runner input: {source / relative}"
            raise ValueError(message)
        path = source / relative
        if not path.exists() and not path.is_symlink():
            continue
        if path.resolve() != path or not path.is_file():
            msg = f"Runner inputs must be regular tracked files: {path}"
            raise ValueError(msg)
        if any(part == ".env" or part.startswith(".env.") for part in relative.parts):
            continue
        bundle.add(path, arcname=f"{destination}/{relative.as_posix()}", recursive=False)


def run_on_runner(arguments: argparse.Namespace, root: Path) -> int:
    command, lock_dir, database_image = runner_config()
    if arguments.tenant or arguments.parallel_workers or not arguments.image:
        msg = "Runner mode requires --image and supports serial addon suites without --tenant"
        raise ValueError(msg)

    output = arguments.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    if any(output.iterdir()):
        msg = "Use an empty output directory for runner evidence"
        raise ValueError(msg)
    args = ["--image", arguments.image, "--addons-root", "addons", "--output", "output", "--timeout", str(arguments.timeout)]
    if arguments.odoo_version:
        args.extend(["--odoo-version", arguments.odoo_version])
    with (
        tempfile.TemporaryFile(dir=output) as payload,
        tempfile.TemporaryFile(dir=output) as evidence,
        tarfile.open(fileobj=payload, mode="w") as bundle,
    ):
        add_tracked_tree(bundle, root / "odoo_devkit", "odoo_devkit")
        add_tracked_tree(bundle, arguments.addons_root.resolve(), "addons")
        if arguments.support_root:
            add_tracked_tree(bundle, arguments.support_root.resolve(), "support")
            args.extend(["--support-root", "support"])
        if arguments.devkit_checks:
            add_tracked_tree(bundle, root / "docker/scripts", "docker/scripts")
            add_tracked_tree(bundle, root / "tests/live_odoo/extra_addons", "tests/live_odoo/extra_addons")
            args.append("--devkit-checks")
        if arguments.log_ignore:
            bundle.add(arguments.log_ignore, arcname="log-ignore", recursive=False)
            args.extend(["--log-ignore", "log-ignore"])
        bundle.close()
        size = payload.tell()
        payload.seek(0)
        guest = shlex.join(["python3", "-IB", "-c", Path(__file__).read_text(), str(lock_dir), str(size), database_image, *args])
        status = exchange([*command, guest], payload, evidence)
        if status == 0 and not evidence.tell():
            msg = "Runner exited without suite evidence"
            raise ValueError(msg)
        if evidence.tell():
            evidence.seek(0)
            try:
                with tempfile.TemporaryDirectory(dir=output) as temporary:
                    staged = Path(temporary)
                    with tarfile.open(fileobj=evidence, mode="r") as results:
                        results.extractall(staged, filter="data")
                    for artifact in staged.iterdir():
                        artifact.rename(output / artifact.name)
            except (OSError, tarfile.TarError) as error:
                sys.stderr.write(f"Runner evidence is incomplete (transport exit {status}): {error}\n")
                return status or 1
        return status


def exchange(command: list[str], payload: BinaryIO, evidence: BinaryIO) -> int:
    def interrupt(_signum: int, _frame: object) -> None:
        raise KeyboardInterrupt

    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=evidence, start_new_session=True) as transport:  # noqa: S603
        if transport.stdin is None:
            message = "Runner transport did not open standard input"
            raise RuntimeError(message)
        previous = signal.signal(signal.SIGTERM, interrupt)
        try:
            shutil.copyfileobj(payload, transport.stdin)
            transport.stdin.flush()
            return transport.wait()
        except BrokenPipeError:
            with suppress(BrokenPipeError):
                transport.stdin.close()
            return transport.wait()
        except KeyboardInterrupt:
            with suppress(BrokenPipeError):
                transport.stdin.close()
            status = transport.wait()
            if status != CANCELED:
                sys.stderr.write("Runner exited without confirming cancellation and cleanup\n")
            return status or CANCELED
        finally:
            signal.signal(signal.SIGTERM, previous)


class RunnerSlot(NamedTuple):
    index: int
    count: int
    lock_fd: int


def try_lock(handle: BinaryIO) -> bool:
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def try_runner_slot(lock_dir: Path, held: ExitStack) -> RunnerSlot | None:
    with (lock_dir / "queue.lock").open("rb") as queue:
        if not try_lock(queue):
            return None
        count = int((lock_dir / "slots").read_text())
        if count < 1:
            msg = "Runner must have at least one existing slot"
            raise ValueError(msg)
        for index in range(count):
            descriptor = os.open(lock_dir / f"slot-{index}.lock", os.O_RDWR | os.O_CREAT, 0o600)
            handle = held.enter_context(os.fdopen(descriptor, "rb"))
            if try_lock(handle):
                return RunnerSlot(index, count, handle.fileno())
            handle.close()
    return None


@contextmanager
def lock_runner(lock_dir: Path, canceled: Event) -> Iterator[RunnerSlot]:
    while not canceled.is_set():
        with ExitStack() as held:
            slot = try_runner_slot(lock_dir, held)
            if slot is not None:
                if canceled.is_set():
                    break
                if (lock_dir / f"custody-{slot.index}").exists():
                    msg = f"Existing runner custody for slot {slot.index} must be resolved by its owner"
                    raise RuntimeError(msg)
                yield slot
                return
        canceled.wait(0.05)
    msg = "Runner submission canceled"
    raise InterruptedError(msg)


def receive_inputs(source: BinaryIO, root: Path, size: int) -> None:
    with tempfile.TemporaryFile(dir=root) as payload:
        while size:
            block = source.read(min(size, 1024 * 1024))
            if not block:
                msg = "Runner input stream ended early"
                raise InterruptedError(msg)
            payload.write(block)
            size -= len(block)
        payload.seek(0)
        with tarfile.open(fileobj=payload, mode="r") as bundle:
            bundle.extractall(root, filter="data")


def run_guest(lock_dir: Path, size: int, database_image: str, argv: list[str]) -> int:
    canceled = Event()

    def cancel(_signum: int, _frame: object) -> None:
        canceled.set()

    def cancel_on_disconnect() -> None:
        os.read(sys.stdin.fileno(), 1)
        canceled.set()

    for signum in (signal.SIGHUP, signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, cancel)
    with tempfile.TemporaryDirectory(prefix="odoo-addon-ci-") as temporary:
        root = Path(temporary)
        receive_inputs(sys.stdin.buffer, root, size)
        Thread(target=cancel_on_disconnect, daemon=True).start()
        sys.stderr.write("Waiting for a heavy-run slot\n")
        sys.stderr.flush()
        with lock_runner(lock_dir, canceled) as slot:
            sys.stderr.write(f"Running on heavy-run slot {slot.index}\n")
            os.chdir(root)
            sys.path.insert(0, str(root))
            for key in tuple(os.environ):
                if key.startswith(("DOCKER_", "ADDON_CI_")) or key == "GITHUB_STEP_SUMMARY":
                    del os.environ[key]
            os.environ.update(DOCKER_HOST="unix:///var/run/docker.sock", DOCKER_CONFIG=str(root / "docker-config"))
            from odoo_devkit.addon_ci import main  # noqa: PLC0415

            with os.fdopen(os.dup(sys.stdout.fileno()), "wb") as evidence:
                os.dup2(sys.stderr.fileno(), sys.stdout.fileno())
                status = 0
                try:
                    main(argv, cached_database=database_image, canceled=canceled, runner_slot=slot)
                except InterruptedError:
                    status = CANCELED
                except subprocess.CalledProcessError as error:
                    sys.stderr.write(f"Runner suite failed: {error}\n")
                    if error.stderr:
                        sys.stderr.write(error.stderr)
                    status = 1
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
                    sys.stderr.write(f"Runner suite failed: {error}\n")
                    status = 1
                if (root / "output").is_dir():
                    with tarfile.open(fileobj=evidence, mode="w|") as results:
                        results.add("output", arcname=".")
                return CANCELED if canceled.is_set() and status == 0 else status


if __name__ == "__main__":
    try:
        raise SystemExit(run_guest(Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3], sys.argv[4:]))
    except InterruptedError:
        raise SystemExit(CANCELED) from None
