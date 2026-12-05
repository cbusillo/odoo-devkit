# Linked-worktree Python inspection

Run the command declared in `.github/github.json` under
`qualityGate.inspection.prepare` from the exact checkout before opening it
in PyCharm. It uses Python 3.13 and syncs the locked `inspection` dependency group.
It also prepares ignored `.idea/modules.xml` and `.idea/odoo-devkit.iml` with
the live-check image's Odoo sources, shared addons, and local runtime script
root. The inspector selects the interpreter and supplies its own profile.
The local packages give PyCharm the Python APIs used by the container scripts.
The image build still selects its own runtime dependencies.

The legacy native worker accepts the prepared interpreter with
`--backend native` and takes dependency roots from explicit framework-root
arguments. Use the roots reported by preparation when working with that
worker. The catalog inspector is responsible for retaining the prepared
project model in its private copy.
The generated module does not exclude `tmp/`; keep scratch Python files out of
whole-project evidence or select explicit files for a bounded assessment.

For a preparation/open-only check, use the skill's `open-worktree` command.
Preparation must leave tracked files and the Git index unchanged. Do not copy
IDE files from another checkout, commit generated interpreter bindings, or
repair the global SDK table by hand. Existing ignored IDE state is local;
preparation owns the generated module files named above.

A successful setup is not a clean inspection result. Require current GREEN or
RED evidence covering the requested files and verified helper-owned project
closure. Retrieve and triage every finding when RED; do not report UNKNOWN as
clean. If SDK preparation is unavailable in the installed plugin, retain the
helper's diagnostic and follow the skill's documented setup path rather than
repeating an unchanged failed assessment.

## Tenant and shared addon checkouts

Use the repository's declared `qualityGate.inspection.prepare` in a private
copy of the checkout. Tenant preparation uses its image and manifest pins.
Shared Addons uses the same digest as its addon tests. The catalog selects the
profile and keeps the prepared content roots. For a closed project with
existing dependency checkouts, see the
[local checkout overrides](workspace-cli.md#local-checkout-overrides).

## Container-only startup diagnostics

Keep inspections enabled for `docker/scripts/`; do not exclude the directory
or suppress its import and SQL inspections. For a bounded startup assessment,
select `odoo_devkit/manifest.py`, `docker/scripts/run_odoo_startup.py`, and
`tests/test_odoo_startup.py` explicitly, plus any other changed Python files.

`SqlResolveInspection` can report `ir_module_module` and its `name` and
`state` columns when the local IDE has no attached Odoo database schema.

Record these findings individually when they appear in a current inspection;
they may leave the raw verdict RED after actionable Python findings are fixed.
This triage does not prove a live container or database healthy. New import or
SQL findings still need investigation; this is not a baseline for all runtime
script diagnostics. An UNKNOWN run supplies no current finding evidence.

## Runtime and workflow findings

For runtime triage, select `odoo_devkit/local_runtime.py`,
`tests/test_runtime.py`, `docker/scripts/run_odoo_data_workflows.py`,
`tests/test_odoo_data_workflows.py`, `docker/scripts/run_odoo_startup.py`, and
`tests/test_odoo_startup.py`; include the README and workspace CLI guide when
triaging their prose. Compare with an unchanged checkout of the current default
branch, and retrieve the complete problem list. A compact assessment may omit
individual findings even when its count covers the complete native run.

Keep each retained diagnostic visible in the issue's inspection receipt and
record its location and reason. These cases are intentional:

- `_path_exists_safely` catches `OSError` and returns `False`. Its final return
  can be reported as unreachable by the IDE. With the repository's Python 3.13
  inspection interpreter, `Path.exists()` raises `OSError` for an overlong path
  component. Preserve that fallback.
- `_drop_database_after_failed_restore` deliberately catches `BaseException`
  from the cleanup attempt. It logs a failed drop while allowing the caller to
  propagate the original restore error, including an interruption. Narrowing
  that catch would replace the original error when cleanup is interrupted.
- Pydantic settings accept raw environment strings before validators turn them
  into ports, secrets, and paths. Constructor warnings expecting `int`,
  `SecretStr`, or `Path` for those test inputs do not mean validation failed;
  keep the raw inputs so the tests exercise conversion.
- A quoted method name passed to `patch.object` can remain unresolved in the IDE
  even when it exists on the loaded runtime class. Check the exact method and
  the test that patches it.
- `_normalize_path` accepts raw validator input and converts it to a string;
  `emit_key_value_payload` prints generic scalar values. Their object-to-string
  warnings describe deliberate conversion boundaries.
- Tests intentionally import private CLI handlers to exercise their behavior.
  A protected-member warning is not a reason to expose those handlers publicly.
- Spellchecking flags product names, executable/environment identifiers, Odoo
  schema names, synthetic test inputs, and source-reference tokens. Keep those
  exact values. Grammar findings inside identifiers, command examples, and
  deliberately malformed fixtures need the same location-specific review;
  ordinary prose errors should be corrected.

The workflow test loader still substitutes PostgreSQL imports before executing
container scripts. Its `TYPE_CHECKING` import makes the real module visible to
static analysis without loading a PostgreSQL driver during offline tests.
Mocks used by connection consumers return the same fake connection stored on
the runner, matching
`connect_to_db()`'s contract. The restore-order, web-stop/restart, and
credential-clearing callbacks bind their subtest values with `functools.partial`,
keeping those captures explicit without mutable default arguments.
These fixtures do not qualify a running Odoo or database.
