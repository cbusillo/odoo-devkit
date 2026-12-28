# Odoo addon CI

The `addon-tests` composite action in this repository runs the caller's addon
suites on a fresh database. Callers pin the action to an exact devkit commit.
A tenant's pin is its `workspace.toml` `[repos.devkit]` ref: the workflow
checks out that repository and ref, then runs the action by local path
(`uses: ./<devkit checkout>/.github/actions/addon-tests`), so CI and the
workspace use one devkit commit and there is no second ref to keep in sync.
Tenant callers provide their checkout and a shared-addons checkout; the runner
reads the tenant's devtools image and Odoo version from `workspace.toml` and
common and context-default external addon sources from `artifact-inputs.toml`
(local test selection; hosted instance overrides are excluded). Shared-addons callers
provide the community devtools image and derive the Odoo series from an addon
manifest.

Before the tests, the action runs the shared
[comment check](https://github.com/cbusillo/agent-catalog/blob/main/checks/new-comments.py)
on the complete change. The shared resolver uses the pull request's base SHA,
or the previous SHA for a push to the default branch. Other branches compare
with the default branch even after incremental candidate pushes. Events without
that metadata discover the remote's default branch; a scheduled or manual run
at that branch's tip has no new comments to check. Callers with a different
candidate construction can supply its exact `comparison-base` explicitly.
The action fetches missing history before finding the merge base and fails if
it cannot obtain the comparison. It never substitutes the last commit. This
leaves the checked-out source SHA unchanged for addon tests, including exact-head
source PRs and candidates containing multiple train entries.

It fails on new Python comments outside the allowed exceptions; whether a
docstring is rendered by a tool stays a review rule in
[Names Instead Of Comments](https://github.com/cbusillo/codex-skills/blob/main/skills/references/python-odoo-style.md#names-instead-of-comments).
From the catalog revision pinned by the action, run it locally with
`uv run --no-project --no-config --script <agent-catalog>/checks/new-comments.py --repo . --base "$(git merge-base origin/main HEAD)"`.

When `command-metadata` declares `qualityGate.lint.ruff`, the action runs that
command and `qualityGate.format.default` from the declaring repository root before Odoo.
These commands run on the runner host with the job's environment. Both run;
either failure or a tracked source edit fails the job. The action supplies its own checkout
as `ODOO_DEVKIT_REPO`, so the consumer's Ruff pointer, locked tool and addon
runner use one source pin. Repositories adopt these fields after clearing their
baseline; callers without the Ruff declaration keep their existing checks.

Secretless callers set `style-only: 'true'` to run these style checks while
skipping the Odoo runner. They also run
[source screening](consumer-build-checks.md#source-only-pr-screening).
The default remains full addon validation.

The runner installs all installable owned addons, including ones without tests,
and selects tests by the owned module names. Full tenant runs also install
the required platform addons and the product's artifact install list, including
modules the owned addons do not depend on directly. A focused tenant run with
a selected addon directory adds only the declared modules from its shared
support checkout. Odoo can resolve dependencies using the entire shared
checkout. Shared-addon CI installs and tests its own full addon set
independently. The addons path, passed on the command line and as
`ODOO_ADDONS_PATH`, names `/opt/extra_addons` and `/opt/enterprise` only when
the runner copies addons there or the image already holds addons there, so
Odoo does not warn about those roots being missing or empty. Browser suites use the image's Chromium plus the locked
CI-only `websocket-client` dependency catalog in `docker/addon-tests`.
Its Python range covers the 3.13 and 3.14 image families; the base image
supplies the interpreter that executes Odoo and its addon tests.
Tenant dependency preparation uses the workspace's declared Python version,
so widening the shared CI range preserves preparation for older tenants.

Runtime-support, CI-only and tenant metadata are staged from their source locks,
constrained by the exact published base's baked Python catalog, and relocked
without broad upgrades. Source files stay unchanged. The derived locks are
checked offline and exported with frozen semantics. The test image builds FROM
that same immutable digest and extends the
base Python environment additively, constraining every installed base package
to its existing version, and checks the final environment. A dependency conflict
fails the build instead of replacing a base-owned package. External source
selectors are resolved to commits, recorded in the result, and copied into the
throwaway test image. Branch, tag and exact source references are accepted;
private sources use the caller's existing source-read binding through the
`source-token` input and fail without one. Auth is ephemeral to the Git child;
it is never written into clone configuration, arguments, images or test containers.
No image is published. Browser preflight requires Odoo's core executable finder
to locate Chromium, launch its version check, and import `websocket`.

Each invocation creates uniquely named Docker resources: an internal network,
Postgres with temporary database storage, a test container and a test image.
The test container runs under Docker's init process, which reaps orphaned
browser descendants such as Chrome's crash handler, so Odoo's child-process
check never finds them as zombies.
Current addon inputs are copied into the test container with `docker cp`, so
Docker Desktop cannot retain host handles from source bind mounts. Git inputs
exclude ignored credentials, environments and repository metadata; already-staged
directories remain supported. The containers expose no host ports;
the test network has no external connectivity and receives no credentials.
The build context is a temporary sibling of the evidence directory, so a
cancelled job cannot upload private source as test evidence; Git history is
excluded from the build context. Docker's normal build cache may retain source
layers, under its existing host cache policy. The runner removes only its own named resources in `finally`. GitHub's fresh
hosted runner supplies an additional cleanup boundary for job cancellation.

`odoo.log` and `result.json` are written to the output directory. The result
records the test selection, requested and installed modules, external source
commits, requested image, the actual built test image's immutable ID, test count and elapsed
seconds; the elapsed time is also reported in the Actions job summary. A missing
summary, zero tests, reported failures/errors, nonzero Odoo exit, or any requested
module missing from the installed set fails the job. A native test skipped because Chromium
never exposed its DevTools port also fails the run, with the test name and Odoo's skip
reason. Chromium sometimes freezes while starting, so ordinary addon validation
starts it again, up to twice, with a clean profile before that. The log says
"Chrome did not start on try" when it happens. Ordinary addon validation also rejects other native skips. The serial
heavy-runner and Devkit live-check modes keep Odoo’s outcome for other conditional skips.
Callers upload evidence even when the run fails. Legacy callers may filter
addon and test-input changes. Callers adopting `qualityGate.test.local` and
`qualityGate.test.ci` run the complete suite for every source PR head and merge
candidate under their supported trigger policy and the [local/CI test contract](https://github.com/cbusillo/codex-skills/blob/HEAD/skills/github/references/config-schema.md#workflow-metadata).

Direct runner example, from an isolated devkit checkout (tenant declarations
use the cross-checkout form described below):

```bash
uv run python -m odoo_devkit.addon_ci \
  --tenant /path/to/tenant \
  --addons-root /path/to/tenant/addons \
  --support-root /path/to/shared-addons \
  --output /path/to/task-evidence/addon-tests
```

Docker and uv are required. Choose an output directory on Developer-Artifacts
on Chris-Studio; temporary build contexts stay beside that directory. The catalog's
Python requirement is installed before offline lock checks. This runner
uses only throwaway containers, never an installed runtime or Client data.

## Run a suite on the heavy runner

Use the same addon test command with `--runner` from a devkit checkout. This
mode runs a serial suite against a fresh PostgreSQL database on the isolated
runner. Supply an Odoo test image that already contains the suite's Python
dependencies. Both images must be present on the guest by their full Docker
image IDs. Use the platform-specific image configuration digest for each ID.

```bash
ODOO_ADDON_CI_RUNNER=/path/to/private/runner.json \
  uv run --locked python -m odoo_devkit.addon_ci --runner \
  --image sha256:<cached-odoo-image-id> --odoo-version 20.0 \
  --addons-root tests/live_odoo/addons --support-root /path/to/sparse-support \
  --devkit-checks --output /path/to/task-evidence/addon-tests
```

The private configuration contains a `command` argv array, an absolute guest
`lock_dir`, and the guest's `database_image` ID. The command accepts one
additional shell command argument and executes it on the verified guest.
It must provide a non-interactive, binary-safe stream on standard input and
output. A direct SSH route can use an argv array such as
`["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "runner-alias"]`.
Use a private wrapper when reaching the guest through a host operator route.
The guest needs Linux, Python 3.13 or newer, the local Docker socket and access
to the existing heavy-run queue directory. Point `lock_dir` at that directory
so both entrypoints share its slot locks during the transition.

Each suite takes one free slot and holds it through cleanup. If all slots are
busy, submissions wait without holding a slot. Unresolved custody or leftover
Devkit containers or networks in the selected slot require operator recovery.
Suites use private Docker networks and cached images. The existing 4 CPU and
8 GiB allocation is divided across configured slots, then split between Odoo
and PostgreSQL. Addon and support directories supply ordinary Git-tracked source files
from the working checkout. Stage new suite files or ignore local files before
submitting the run. Choose a fresh output directory for the Odoo log
and JSON result. Closing the client connection cancels the suite and leaves
the guest responsible for cleanup. A transport failure may prevent the client
from receiving evidence, so verify guest cleanup before retrying.

## Odoo log check

A caller opts in by passing `--log-ignore <file>`, or the action's `log-ignore`
input, naming a short ignore file in its own repository. After the tests pass,
the runner reads `odoo.log` and every shard log. A WARNING, ERROR or CRITICAL
record that no pattern matches fails the run. A record is its log line plus the
lines that follow it, such as a traceback or SQL error. The runner prints those
records and writes their count to `result.json` as `unexpected_log_records`.
The file holds one Python regular expression per line, searched in each record.
Blank lines and lines starting with `#` are skipped. Like OCA's
`checklog-odoo`, it is for lines the repository cannot fix itself. A test that
logs an error on purpose wraps that code in Odoo's `mute_logger`, and a warning
the repository's code causes is fixed. Callers without an ignore file run
without the check. The action input and the declared local command opt in
separately, so a caller names the same file in both. The declared command runs
from the devkit checkout, so it gives the file as an absolute path, for example
`--log-ignore "$PWD/.github/odoo-log-ignore.txt"`.

## Declared local command

Each caller retains its canonical runner invocation in `.github/github.json`
under `qualityGate.test.addonOdoo` for the pinned action's validation. Adopted
local/CI declarations can reference it. Use the caller's focused `test.local`
and complete `test.ci` commands with the exported variables and fresh selection
recipe in that caller's README. Legacy callers use `addonOdoo` with its declared
defaults.

Callers pass `command-metadata: source/.github/github.json` to the action and
include metadata changes in any legacy workflow path filters; adopted callers
leave the complete CI gate unfiltered. Before creating test resources, the
action runs `python -m odoo_devkit.addon_test_command` against
that declaration. This linter requires the `uv --directory <devkit> run
[--locked] python -m odoo_devkit.addon_ci` entrypoint and its required inputs,
as a restricted single-line command, and rejects runtime updates, help-only
invocations, shell operators, redirection and command substitution. Only the
shown uv prefix is supported; addon arguments use the runner's own parser.
The runner then requires a successful nonempty Odoo test summary. The linter
does not execute shell text or assert workflow wording. The separate Ruff step
executes its declared lint and format commands as described above.

## Devkit live checks

The `Devkit live Odoo checks` workflow runs the same runner with
`--devkit-checks` and the test addon in `tests/live_odoo/addons`. It copies
the checked-out devkit scripts and uses the real `launchplane_settings`
addon from the workflow's pinned shared-addons revision. The source commit is
included in the uploaded evidence. It runs when runtime scripts, test inputs,
the runner or its workflow change, including on merge-train branches.
Both Odoo 19 and 20 run the same safety fixtures, with each series' pinned
shared-addon source. Fixture versions are series-neutral; `--odoo-version`
selects and verifies the intended runtime before the tests run.

The suite creates an Odoo source database containing only synthetic records and
clones a fresh target for each check. It verifies public startup rejects an
active `admin`/`admin` before the server exec boundary, unchanged startup
passwords produce no second write, both startup and data-workflow settings
payloads apply through the installed addon, startup parses real environment
settings, bootstrap initializes and hardens
the administrator, and restores replace database and filestore contents, harden
the administrator on fresh databases, preserve every restored login through
startup and maintenance, and drop a failed partial restore. A synthetic `ir.attachment`
is created in the source and read back through Odoo after restore, proving that
the copied filestore is the one Odoo serves. The devkit-check mode records the
base image ID and repository digests and builds from that resolved digest when
available; a cached local-only image remains supported. Synthetic community and
Enterprise repository fixtures prove that AUTO updates reload the community
addon while leaving the Enterprise addon unchanged.

Each behavior check first passes normally, then runs with a deliberate fault
in the product path and must fail its specific assertion. Unexpected setup or Odoo
exceptions do not count as fault detection. `DEVKIT_FAULT_DETECTED` lines in
`odoo.log` identify the proofs. The runner's normal nonzero exit, failure and
nonempty-test-summary checks still decide the lane result.

Credential checks exercise real registry, install and XML update hooks with
inert production and lane sentinels. An independent connection records commit
and hook order without key values. Outbound sinks refuse before opening a
socket. A planted late boundary must reach those sinks and fail the behavior
check; failed and rolled-back commits must start no hook. The restore proof
keeps its audit outside the disposable target so rollback cannot erase the
unsafe-hook observation.

The restore test replaces SSH transport with execution inside the throwaway
container. The production capture, dump validation, rsync, database replacement,
preparation and rollback code executes with real Postgres and Odoo; this does
not test remote SSH authentication or connectivity. No SSH credentials or
real backups are used. Startup observes the final exec boundary instead of
starting a long-running web server.

Local command, with a shared-addons checkout containing `launchplane_settings`
and `test_support`:

```bash
uv run python -m odoo_devkit.addon_ci \
  --image <community-devtools-image> \
  --odoo-version <selected-odoo-series> \
  --addons-root tests/live_odoo/addons \
  --support-root /path/to/shared-addons \
  --devkit-checks \
  --output /path/to/task-evidence/devkit-live-checks
```

Use the workflow's image selection. A sparse support checkout keeps unrelated
addon dependencies out of this lane. The normal addon-CI path continues to run
without copying the devkit scripts or synthetic Enterprise fixtures.

## Parallel addon validation

The runner uses up to four workers, limited by the number of discovered
post-install classes, one worker per two usable CPUs and one per 3 GiB of
available memory, with a serial lane for a suite that has work and fits only one.

CPU affinity and cgroup quotas bound usable CPUs. Available memory also
respects cgroup headroom. The runner checks both the job and the Odoo container
where Linux limits are visible. The CPU and memory budgets include headroom
for PostgreSQL and Chromium. A shared runner can enforce its own job limits
to reserve capacity between jobs. A suite without post-install tests finishes
after the seed.

Installation and native at-install tests run once. Workers run whole
post-install classes on separate database and filestore clones, with separate
Odoo HTTP ports and browser profiles. Each clone's `web.base.url` and any
existing `report.url` point to that worker's HTTP port, so report assets load
from the worker rendering them. The seed records what Odoo's
native loader selects. Workers confirm that selection, split by whole class,
and use the original cross-module browser
filters. The runner checks each worker's native test identities, browser
summaries and installed modules. A missing or extra native test, native skip,
incomplete HOOT suite, failed worker, timeout or failed teardown fails the run.
The original timeout covers the seed and all workers together. The upload
includes per-worker logs and exits in `shards/`. Use an output directory without an existing `shards/` directory.

For timing-based assignment, the validation job gives its existing job token
`actions: read` and uploads the runner output as
`addon-test-evidence-${{ github.run_attempt }}` (existing addon-test artifact names
also work). The composite action looks
at recent evidence from earlier runs in the same repository and uses passing
logs for the same Odoo series and owned addon selection. It estimates the cost
of each class from the time between test starts, ending at the post-install
summary. This excludes startup before the first test and can attribute some
class setup time to the previous class. New classes use the average observed
method cost. With no usable
timings, including missing artifacts or permission, the runner balances by
method count. Each run still discovers and checks its full selection.

The devtools image's `odoo-bin` wrapper applies its normal defaults and invokes
the executable `ODOO_SOURCE_BIN` through the image's Python interpreter.
Only the seed accepts at-install tests. Opening an initialized worker database
can request an at-install suite again, so the worker returns an empty suite at
that phase.
