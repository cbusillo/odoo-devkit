# Tenant Consumer-Build Checks

## Workspace contract CI

The [Odoo workspace CI action](../../.github/actions/workspace-ci/action.yml)
runs the common workspace checks in a tenant's CI job. Pin the action to a
Devkit commit. Check out the tenant and install uv and the tenant's Python
version before calling it. Keep repository-specific tests in the caller.

Pass the top-level tenant checkout directory, Python version, and dependency
export destination. The tenant checkout is a sibling of `odoo-devkit` and
`odoo-shared-addons`.
For a tracked export, set `check-tracked-export` to `'true'` to compare the
offline export with the checked-in file. The action reads workspace repository
refs from the tenant manifest. The action pin selects the CI code, and the
manifest refs select the workspace checkouts. The devkit and runtime refs
must be the same full commit SHA.

## Source-only PR screening

After checking out the tenant, devkit and shared addons at the consumer's
declared revisions, a secretless PR can invoke:

```bash
uv --directory ../odoo-devkit run --locked platform workspace check-source \
  --manifest "$PWD/workspace.toml" --related-repo-root "$PWD"
```

`--related-repo-root` resolves relative devkit/runtime/shared paths from that
directory; omit it when the manifest's paths already match the checkouts.
The command never runs workspace sync. Missing required local checkouts fail.
Install the Python version declared by `[workspace].python` before screening.
Setup may download devkit's public Python dependencies; validation itself uses
only local Git metadata and offline uv lock checking and frozen export.
It requires the complete `[build]` declaration, validates every declared
artifact source (including context/instance overrides) without resolving it,
and checks the tenant/shared dependency workspace and tracked Python/XML
syntax with devkit's Python interpreter without importing code or writing bytecode.
It also checks the current tracked tenant tree for scripts under `migrations/`
and `upgrades/`, including addon groups. A script's version folder must be at or
below its addon's manifest version using Odoo's version rules. Odoo's `0.0.0`
folder is exempt. Source screening skips Odoo and addon suites, private ref
resolution, runtime environment payloads, registry login, and image inspection,
pulls, builds, and publication. Keep existing repository-specific Node, SCSS
and helper checks alongside it.

Success prints screening JSON with `validation = "source-only"` and
`full_build_required = true`. There is no artifact-manifest output option or
deployable image. Keep the production manifest complete, including private
inputs; this command defers their resolution rather than removing them.
`runtime publish` and `runtime check-artifact` still require every intended
input and fail on missing private sources, base images or build/test errors.
Artifact source authentication comes only from the source-token resolver; a registry
read or publish token is never substituted for it.

Before enabling consumer workflows, meet the
[rollout prerequisites](https://github.com/cbusillo/odoo-devkit/issues/286),
including deployed guard qualification and full validation of the trusted
candidate. Trusted runs must fail on missing inputs rather than select
screening automatically.

## Full production consumer build

A devkit PR is checked against tenant `main` before the preparing agent posts
`Ready for the merge train`. The tenant runs the check with its existing source
and base-image read access. The agent dispatches and watches through the
configured GitHub App; devkit CI needs no tenant token. The rollout scope and
dispatch decision are recorded on
[odoo-devkit#130](https://github.com/cbusillo/odoo-devkit/issues/130#issuecomment-6061496295).
Use the tenant repositories named by that work record and verify their current
manifests rather than keeping another site inventory here.

## Dispatch and evidence

1. Commit and push the devkit task branch through the bot helpers. Capture the
   PR's exact current head SHA from a branch in the declared devkit repository.
   For a fork contribution, first review and bring the change onto an authorized
   bot-pushed task branch in that repository. The tenant workflow verifies branch
   containment before executing candidate code with its existing secret bindings.
2. In each affected tenant repository, dispatch `build-tool-drift.yml` with
   `devkit_commit` set to that SHA to run its `consumer-build` job. Build-tool
   drift surfaces on the tenant's Renovate pin pull request instead
   ([build-tool upgrades](build-tool-upgrades.md#moving-the-pin)).

   ```bash
   uv run /path/to/codex-skills/skills/github/scripts/github_workflow_babysit.py dispatch \
     --repo <owner/tenant-repository> \
     --workflow build-tool-drift.yml --ref main \
     --field devkit_commit=<40-character-devkit-pr-head> \
     --timeout-seconds 2100
   ```

   For initial workflow validation, use the tenant PR's task branch as `--ref`.
   The job still checks out tenant `main`. Subsequent devkit PRs use the landed
   tenant workflow on `main`. No protected-environment approval is part of this
   build-only path.
3. Wait for each exact returned run ID. Read its `consumer-build` job result and
   retained `consumer-build-check-<attempt>` JSON. Verify `runtime_commit`
   matches the devkit PR head, `source_commit` identifies the tenant commit,
   and the platform matches the tenant's production build. Record tenant and
   devkit SHAs, run URLs/attempts, conclusions, and evidence on the devkit PR.
4. A failure, missing run/evidence, skipped consumer job, or changed devkit head
   prevents Ready. Resolve the failure and dispatch the current head again.
   Keep ordinary devkit CI and the applicable model review/inspection evidence
   alongside the consumer results. Then post `Ready for the merge train` and
   hand routing to the receiving session under the repository's landing rules.

This is an agent-run readiness gate, not a new GitHub required status check.
The supported path does not give the App Checks or Commit statuses write
access, put tenant credentials in devkit, or introduce a CI dispatcher.

## Build-only command

The tenant job checks out the requested devkit commit as both devkit and
runtime, without editing its tracked manifest. It invokes:

```bash
uv --directory ../odoo-devkit run platform runtime check-artifact \
  --manifest "$PWD/workspace.toml" --instance artifact \
  --devkit-commit <40-character-devkit-pr-head> --platform linux/amd64 \
  --output-file /path/outside/source/consumer-build-check.json
```

The existing GHCR publish binding is used only for base-image reads in this
check; it remains capable of writing packages. The workflow's branch-containment
check therefore runs before candidate code and credentials meet.

The command requires the executing devkit and runtime to be the same checkout
at the requested exact SHA. It overrides their manifest refs in memory and
uses the production artifact publisher's source verification, staging, lock
and build-tool checks, base-image provenance, dependency preflight, and
`docker/artifact.Dockerfile` production target. Artifact staging uses the manifest's workspace Python for
the offline tenant lock check and installs that interpreter with uv if the runner lacks it. Buildx Bake passes every requested
platform's production result directly to the shared
`docker/dependency-evidence.Dockerfile` through a
[named target context](https://docs.docker.com/build/bake/contexts/#using-a-target-as-a-build-context).
Only evidence is exported locally; the image stays in BuildKit's cache without
being pushed or loaded. The publisher's dependency aggregator validates the
evidence schema, platform coverage, and exact staged tenant/support lock hashes
before the check succeeds. Base-image authentication uses the existing read
path; image push authentication is omitted. Temporary evidence is removed when
the command exits.

Both production Dockerfiles build dependencies with the devtools toolchain,
starting from the serving image's Python interpreter, virtual environment, and
base constraints. The serving image receives the completed production virtual
environment and its dependency provenance. The local development target keeps
the devtools environment and installs development dependencies there.

The JSON records built source commits, platforms, resolved addon inputs and
base-image digests, staged lock hashes, and validated in-image
`dependency_provenance`. It is build-check evidence, not a
deployable artifact manifest. The workflow does not publish an image or ask
Launchplane to deploy, promote, or change data. Credentials remain in the
tenant's existing secret bindings. Local Compose `runtime build` continues to
serve local development; it does not validate the production artifact.

## Product Build

CM and OPW keep the `.github/workflows/build.yml` entry point, job names,
permissions, source-event selection and runner labels. Each job checks out the
same Devkit commit from `workspace.toml`. The runtime entry identifies that
same repository and commit. There is no separate action pin or Launchplane
workflow call.

| Mode | Runner and evidence |
| --- | --- |
| Public screen | GitHub-hosted, public source and style checks only. No runner recipe, private credentials, or image. |
| Trusted PR or default push | Hosted preparation, then one fresh runner per private job. The recipe is `addon-runner-recipe-<attempt>`. A successful publish uploads `artifact-manifest-<attempt>/artifact-manifest.json` after tenant checks. |
| Merge-train push | Exact-source runner recipe and read-only registry access. The build uploads `candidate-build-check-<attempt>` after checking the image locally. |
| Manual plan | GitHub-hosted, exact default-branch commit only. Uploads `examined-input-plan-<commit>`. A later retry of a default-branch push can use the plan. |

The preparation step can reuse a successful full addon validation for the same
tree in this repository, including a merge whose same-tree parent was tested.
A public screen, skipped full test step, or missing evidence cannot stand in
for that success. OPW also keeps its existing shortcut for classified
non-addon changes. CM requires addon validation from the current run attempt
or a reuse decision backed by the exact tree. When that attempt check fails,
use **Re-run all jobs**.

CM adds its tenant install roots after verifying that the examined image
contains them. OPW runs its immutable addon dependency and SQL checks before
reporting the artifact. The report step uploads the existing schema and
filename. Launchplane reads that artifact using the product's own run and
attempt.

The caller binds the private source token to the full addon suite, its input
check, and the trusted image build. Only publish mode receives the package
publisher token. Candidate builds get the workflow's package-read token.
Checkout, validation history, plan lookup and plan download use the workflow
token under their existing job permissions. Public screening and reporting
receive neither private token. Each trusted build uses a temporary Docker
client configuration that is removed on exit.

TK can reuse the runner recipe, manual plan and artifact reporting pieces.
Adopting the image build also requires carrying its runtime instance and token
policy. Keep TK's addon tests and workspace checks in its CI workflow and
preserve the check name attached to its merge-train build.

## Shared security jobs and registry cleanup

Pin the Devkit composite actions by full commit SHA. Keep event filters,
runners, job names, permissions and prerequisite jobs in the product. The
ShellCheck command comes from the product's `.qualityGate.security.shellLint`
in `.github/github.json`. Enable the Launchplane SHA check in
`security-workflow-lint` where the product uses Launchplane actions or workflows.

The `cleanup-ghcr` action uses the caller's GHCR package and the manifest's
`[runtime].context`. A version is eligible only if it carries at least one
tag, every tag exactly matches the product's full-SHA PR build format, and
every referenced PR is closed. Builds from main have a main tag, so they
stay even if the version also has a PR tag. An incomplete or failed read
stops cleanup before any deletion.

The action runs with the build runner's `python3` and reports by default.
A caller can set `delete: 'true'` and supply
its existing deletion credential as `delete-token`. Registry and PR reads
use the workflow token in both modes.

Cleanup waits between deletes and retries throttled requests with bounded
backoff. It honors GitHub's retry and primary reset times. Other API errors
stop the run, and each acknowledged deletion is logged as it happens.
