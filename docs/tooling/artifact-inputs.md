# Artifact Inputs

Purpose

- Define the repo-owned source-input contract for publish and runtime selection.

When

- When a repo needs publish-time source selection to live with the product repo
  instead of hiding in runtime config.

## Principle

- Keep source input intent versioned in the repo that owns the build.
- Keep `workspace.toml` focused on workspace assembly, runtime targeting, and
  the build inputs in its `[build]` table (see below).
- Keep runtime stack config focused on local runtime selection state.
- Keep hosted runtime values in Launchplane records. `artifact-inputs.toml`
  may override source repository selection, not hosted runtime authority.
- Keep artifact, release, and deploy truth pinned to resolved SHAs and image
  digests after publish.

## File posture

- The default file name is `artifact-inputs.toml` beside `workspace.toml`.
- `workspace.toml` can override the path with `[artifacts].inputs_file` when a
  repo needs a different layout.
- `platform runtime` reads this file for source repository selection used by
  local runtime and publish flows.
- Odoo 20 final source selection adds the selected runtime's official upgrade
  utility pin after tenant input selection. Exact restatements share that one
  checkout; conflicting environment or artifact declarations refuse before
  source resolution or build. Older runtimes without the source helper retain
  their existing selection.

## Build inputs in `workspace.toml`

The tenant's `workspace.toml` declares what its artifact is built from, so the
declaration changes with the code in an ordinary pull request:

```toml
[workspace]
python = "3.13"                     # PYTHON_VERSION

[build]
odoo_version = "19.0"               # ODOO_VERSION
base_runtime_image = "registry.invalid/private-enterprise-runtime:19.0-runtime"
base_devtools_image = "registry.invalid/private-enterprise-devtools:19.0-devtools"

[build.image_environment]
CONVERSION_ENABLED = "true"

[repos.devkit]
name = "odoo-devkit"
repository = "example-owner/odoo-devkit"   # what hosted publish checks out

[repos.shared_addons]
name = "odoo-shared-addons"
repository = "example-owner/odoo-shared-addons"
```

- Publishing requires the complete `[build]` table: `odoo_version`,
  `base_runtime_image` and `base_devtools_image`, plus `[workspace].python`.
  A missing input is refused before a build even if a runtime payload or stack
  supplies it. Local runtime commands retain their existing stack behavior;
  their payload retirement is tracked separately in odoo-devkit#132.
- Declare base images by tag. Publish resolves each tag to a digest and records
  it in the artifact manifest; the artifact, not the manifest, is the exact
  record of what was built.
- `repository` is an `owner/name` slug. It names the repository a hosted build
  checks out; `path` and `url` keep their workspace-sync meaning.
- Optional `[build.image_environment]` declares non-secret runtime defaults
  belonging to this version of the product. Names use letters, digits and
  underscores and cannot start with a digit. Values are literal single-line
  strings without NUL; empty strings, spaces, quotes, backslashes and dollar
  signs are preserved. Never declare credentials here: these values are public
  in the tracked manifest and image metadata.
- The normal production artifact build and build-only consumer check bake
  these defaults into the final image, after dependency installation. Hosted
  runtime environment values override them in the usual container way. They
  do not become build arguments or local Compose runtime settings. Omitting
  the table preserves existing image behavior. Version-specific conversion
  selectors can therefore travel with an Odoo 20 artifact without affecting
  a restore that still runs the Odoo 19 artifact.

The image-default tests build small scratch metadata images using Docker and
inspect their image/container configuration; they pull no base and start no
container. Run them with `uv run python -m unittest discover -s tests -p
test_image_environment.py`. The normal publisher test also builds its staged
fixture Dockerfile to verify that manifest defaults reach the image.

## Immutable publish handoff

Before `platform runtime publish`, run `platform dependencies check` and commit
the exact tenant, devkit, and shared-addon inputs. Publish fails closed for
dirty source repos, nonordinary index flags or Git replacement refs, untracked
or symlinked staged files, stale/missing tenant lock pairs, mutable VCS refs,
source-supplied `.odoo-python-source.json` markers, staged-byte changes, or an
addon build backend that is absent at the exact version from both the devkit
support lock and tenant lock catalog. When the manifest includes the devkit
repo, `platform dependencies check` reports that build-tool mismatch before the
publish workflow reaches Buildx.
Devkit alone writes those markers from the verified Git snapshots used for the
build. Each recorded source commit must also be published in its normalized
GitHub origin: either a ref points at it, or a branch or tag there contains it.
A pin keeps working after its branch moves on. Changing only `.git/config`
cannot reattribute a local commit to another repository, and a commit reachable
only through the fork network does not count, because the check never fetches
a commit by id.

The artifact build uses two explicit uv roots:

- `/opt/runtime` contains devkit's static support/runtime catalog and lock; its
  source locator remains `docker/runtime-python/uv.lock` in the devkit commit.
- `/opt/project` contains the tenant root workspace, tenant lock, and the exact
  tenant/shared-addon member metadata validated by the dependency checker.

Artifact publish uses `docker/artifact.Dockerfile`; the existing
`docker/Dockerfile` remains the local Compose build contract. Shared-addon
members receive a nested source marker so package inventory attributes their
installed distributions to the shared repository/commit while the tenant lock
remains tenant-owned. Payload-owned config, scripts, external addons, and prior
dependency evidence are cleared before the staged artifact inputs are copied,
so base-image residue cannot survive into the final image.

Both configured base images are resolved to registry digests before the build,
and their OCI source/revision annotations must agree between the index and
every requested platform manifest. A generic platform request can match a
manifest with the same OS and architecture and a reported variant. An explicit
variant request requires a matching variant. For unannotated legacy bases,
Devkit reads source and revision labels from the selected immutable image
manifest's config. Incomplete annotations never fall back to labels. After Buildx
pushes the artifact, devkit extracts dependency evidence
from the resulting immutable image digest—not from the mutable tag—and emits
Launchplane artifact-manifest schema v2.

The v2 handoff records both lock hashes and source commits, exact per-platform
Python package inventories, external compatibility descriptors, base-image
provenance, devkit build-tool provenance, and the final artifact digest. It
never persists secret values, authenticated URLs, local absolute paths, or
operator-local overrides. Dependencies may not be installed after evidence is
written; they must be represented by one of the two locks or exact external
compatibility evidence.

The current layout-2 producer marker contract uses GitHub-style
`owner/repository` identities. A non-GitHub tenant, devkit, or shared-addon
origin fails before build rather than passing a URL that the image producer
cannot consume.

## Current schema

```toml
schema_version = 1

sources = [
  { repository = "owner/repo", selector = "main" },
  {
    repository = "owner/another-repo",
    exact_ref = "411f6b8e85cac72dc7aa2e2dc5540001043c327d",
  },
]

[contexts.testing]
sources_add = [
  { repository = "owner/release-overrides", selector = "release-19" },
]

[contexts.testing.instances.prod]
sources_add = [
  {
    repository = "owner/hotfix",
    exact_ref = "89e649728027a8ab656b3aa4be18f4bd364db417",
  },
]
```

Rules:

- `schema_version` must be `1`.
- Each `sources` or `sources_add` entry must set exactly one of `selector` or
  `exact_ref`.
- Context and instance entries merge by the `repository` string after trimming
  surrounding whitespace (case-sensitive), so a later entry with the same
  spelling overrides an earlier one.

## Odoo example

Odoo 20 Community tenants get `disable_odoo_online` from shared addons; they
need no external source for it. With no other external inputs:

```toml
schema_version = 1
sources = []
```

Tenants still pinned to the separate source keep that declaration until their
shared-addons pin and module selection move together. Artifact inventory, startup and data workflows
reject multiple `disable_odoo_online` copies on the addons path and report their
locations. Remove the redundant source before adopting a shared-addons pin that
contains the module. This prevents addons-path order from choosing behavior.

The tenant-overlay template still targets 19.0. Keep its separate source until
converting the template's build declaration and shared-addon pin together; a
19.0 starter must use matching 19.0 source pins rather than shared-addons main.

An external source declaration, when needed, has this shape:

```toml
schema_version = 1

sources = [
  { repository = "example-owner/addon-collection", selector = "main" },
]
```

## Non-Odoo example

This example is intentionally product-neutral. It shows the same selector file
shape for an application repo that wants publish-time source intent tracked in
git even when the surrounding runtime workflow is not Odoo-shaped.

```toml
schema_version = 1

sources = [
  { repository = "every-inc/verireel-core", selector = "stable" },
  { repository = "every-inc/verireel-ui", selector = "release-2026-04" },
]

[contexts.preview]
sources_add = [
  { repository = "every-inc/verireel-ui", selector = "pr-preview" },
]

[contexts.preview.instances.demo]
sources_add = [
  {
    repository = "every-inc/verireel-branding",
    exact_ref = "7d33f3a0c6c1f8b675d619d8ad5ec4d9820f2c19",
  },
]
```

Today, `platform runtime publish` still wires these resolved entries into the
current Odoo runtime environment. The schema itself is repo-owned and neutral,
which is why this example belongs here even before a full non-Odoo runtime path
lands.

For v1, keep this file fully repo-local rather than introducing a shared
catalog. The neutral source-input surface is already the cross-product contract;
the current Odoo-facing runtime and artifact edge names can stay product-
specific until a second real driver/runtime path proves a rename is worth it.

## Working rule

- Secretless screening validates declarations with
  [`platform workspace check-source`](consumer-build-checks.md#source-only-pr-screening).
  Keep all sources declared; private ref resolution and image compatibility
  remain the trusted full build's job before landing.
- If a repo needs publish-time source selection, add or edit
  `artifact-inputs.toml` in that repo.
- Do not put source selector intent back into `stack.toml` as a convenience
  shortcut.
