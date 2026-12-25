import http.client
import unittest
from unittest import mock

from odoo_devkit.known_validation import FULL_VALIDATION_STEP, Decision, UnsureLookupError, decide, github_transport

REPOSITORY = "owner/tenant"
JOB_NAME = "tenant-addon-check"


class FakeGitHub:
    def __init__(self) -> None:
        self.commits: dict[str, tuple[str, list[str]]] = {}
        self.jobs_by_commit: dict[str, list[tuple[int, str | None]]] = {}
        self.compare: dict[str, object] = {}
        self.broken: set[str] = set()
        self.head_repo: object = {"full_name": REPOSITORY}
        self.event = "pull_request"
        self.step_conclusion = "success"

    def commit(self, sha: str, tree: str, *parents: str) -> None:
        self.commits[sha] = (tree, list(parents))

    def validation(self, sha: str, conclusion: str | None, run_id: int = 1) -> None:
        self.jobs_by_commit.setdefault(sha, []).append((run_id, conclusion))

    def changed(self, *paths: str, renamed_from: str | None = None) -> None:
        files: list[dict[str, str]] = [{"filename": path} for path in paths]
        if renamed_from:
            files[0]["previous_filename"] = renamed_from
        self.compare = {"status": "ahead", "files": files}

    def __call__(self, path: str) -> object:
        if any(fragment in path for fragment in self.broken):
            raise UnsureLookupError(path)
        if "/git/commits/" in path:
            sha = path.rsplit("/", 1)[1]
            tree, parents = self.commits[sha]
            return {"tree": {"sha": tree}, "parents": [{"sha": parent} for parent in parents]}
        if "/runs?head_sha=" in path:
            sha = path.partition("head_sha=")[2].partition("&")[0]
            runs = {run_id for run_id, _ in self.jobs_by_commit.get(sha, [])}
            return {
                "workflow_runs": [
                    {"id": run_id, "head_sha": sha, "head_repository": self.head_repo, "event": self.event}
                    for run_id in sorted(runs)
                ]
            }
        if "/jobs?" in path:
            run_id = int(path.partition("/runs/")[2].partition("/")[0])
            return {
                "jobs": [
                    {
                        "name": JOB_NAME,
                        "conclusion": conclusion,
                        "steps": [{"name": FULL_VALIDATION_STEP, "conclusion": self.step_conclusion}],
                    }
                    for jobs in self.jobs_by_commit.values()
                    for job_run, conclusion in jobs
                    if job_run == run_id
                ]
            }
        if "/compare/" in path:
            return self.compare
        message = f"unexpected read {path}"
        raise AssertionError(message)


def run_decision(
    github: FakeGitHub, head: str, base: str = "base", current_run: str = "999", *, pull_request: bool = True
) -> Decision:
    return decide(
        github,
        repository=REPOSITORY,
        job_name=JOB_NAME,
        head=head,
        base=base,
        current_run=current_run,
        base_may_diverge=pull_request,
    )


class KnownValidationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.github = FakeGitHub()
        self.github.commit("old-main", "tree-old")
        self.github.commit("pr-head", "tree-new", "old-main")
        self.github.commit("main-merge", "tree-new", "old-main", "pr-head")
        self.github.changed("addons/opw_custom/models/product.py")

    def test_main_merge_skips_when_its_same_tree_parent_passed(self) -> None:
        self.github.validation("pr-head", "success")
        decision = run_decision(self.github, "main-merge")
        self.assertTrue(decision.known)
        self.assertIn("pr-head", decision.reason)

    def test_runs_when_same_tree_parent_did_not_pass(self) -> None:
        for conclusion in ("failure", "skipped", "cancelled", None):
            with self.subTest(conclusion=conclusion):
                github = FakeGitHub()
                github.commits = dict(self.github.commits)
                github.compare = self.github.compare
                github.validation("pr-head", conclusion)
                self.assertFalse(run_decision(github, "main-merge").known)

    def test_runs_when_only_a_different_tree_passed(self) -> None:
        self.github.validation("old-main", "success")
        self.assertFalse(run_decision(self.github, "main-merge").known)

    def test_follows_a_same_tree_chain_through_a_skipped_batch(self) -> None:
        self.github.commit("batch-head", "tree-new", "old-main", "pr-head")
        self.github.commit("train-merge", "tree-new", "old-main", "batch-head")
        self.github.validation("batch-head", "skipped", run_id=2)
        self.github.validation("pr-head", "success", run_id=3)
        decision = run_decision(self.github, "train-merge")
        self.assertTrue(decision.known)
        self.assertIn("pr-head", decision.reason)

    def test_public_screening_never_counts_as_full_validation(self) -> None:
        self.github.validation("pr-head", "success")
        self.github.step_conclusion = "skipped"
        self.assertFalse(run_decision(self.github, "main-merge").known)

    def test_fork_runs_never_count_as_proof(self) -> None:
        self.github.validation("pr-head", "success")
        for head_repo in ({"full_name": "contributor/tenant"}, "invalid", None):
            with self.subTest(head_repo=head_repo):
                self.github.head_repo = head_repo
                self.assertFalse(run_decision(self.github, "main-merge").known)

    def test_dispatch_never_counts_as_proof(self) -> None:
        self.github.validation("pr-head", "success")
        self.github.event = "workflow_dispatch"
        self.assertFalse(run_decision(self.github, "main-merge").known)

    def test_this_run_never_counts_as_proof(self) -> None:
        self.github.validation("main-merge", "success", run_id=999)
        self.assertFalse(run_decision(self.github, "main-merge", current_run="999").known)

    def test_any_unsure_lookup_runs_validation(self) -> None:
        self.github.validation("pr-head", "success")
        for fragment in ("/git/commits/pr-head", "head_sha=pr-head", "/jobs?"):
            with self.subTest(broken=fragment):
                self.github.broken = {fragment}
                self.assertFalse(run_decision(self.github, "main-merge").known)

    def test_broken_github_responses_run_validation(self) -> None:
        for failure in (http.client.IncompleteRead(b""), ConnectionResetError(), TimeoutError(), ValueError()):
            with self.subTest(failure=type(failure).__name__), mock.patch("urllib.request.urlopen", side_effect=failure):
                decision = decide(
                    github_transport("https://api.invalid", "fixture-token"),
                    repository=REPOSITORY,
                    job_name=JOB_NAME,
                    head="main-merge",
                    base="old-main",
                    current_run="999",
                    base_may_diverge=False,
                )
                self.assertFalse(decision.known)

    def test_documentation_only_change_skips(self) -> None:
        self.github.changed("docs/test-outcomes.md", "README.md", ".github/ISSUE_TEMPLATE/bug.yml")
        decision = run_decision(self.github, "pr-head")
        self.assertTrue(decision.known)

    def test_standalone_ci_test_skips_addon_validation(self) -> None:
        self.github.changed("scripts/ci/test_qualify_sql_copy.py")
        for pull_request in (True, False):
            with self.subTest(pull_request=pull_request):
                self.assertTrue(run_decision(self.github, "pr-head", pull_request=pull_request).known)

    def test_build_or_addon_inputs_run_validation(self) -> None:
        for path in (
            "addons/opw_custom/README.md",
            "workspace.toml",
            "artifact-inputs.toml",
            "pyproject.toml",
            "uv.lock",
            "tenant-requirements.txt",
            "scripts/ci/runner/Dockerfile",
            "scripts/ci/known_validation.py",
            "scripts/ci/require_build_inputs.py",
            "scripts/regenerate-shopify-orders.py",
            "website-bootstrap.toml",
            "new-runtime-input.yaml",
            ".github/workflows/build.yml",
        ):
            with self.subTest(path=path):
                self.github.changed("docs/README.md", path)
                self.assertFalse(run_decision(self.github, "pr-head").known)

    def test_documentation_only_push_must_extend_the_previous_tip(self) -> None:
        self.github.changed("docs/README.md")
        self.github.compare["status"] = "diverged"
        self.assertTrue(run_decision(self.github, "pr-head", pull_request=True).known)
        self.assertFalse(run_decision(self.github, "pr-head", pull_request=False).known)

    def test_moving_a_file_out_of_addons_runs_validation(self) -> None:
        self.github.changed("docs/old-addon-notes.md", renamed_from="addons/opw_custom/data/notes.md")
        self.assertFalse(run_decision(self.github, "pr-head").known)

    def test_unknown_change_set_runs_validation(self) -> None:
        cases: dict[str, tuple[str, dict[str, object]]] = {
            "new branch": ("0" * 40, {"status": "ahead", "files": [{"filename": "docs/a.md"}]}),
            "truncated": ("base", {"status": "ahead", "files": [{"filename": f"docs/{n}.md"} for n in range(300)]}),
            "unrelated": ("base", {"status": "behind", "files": [{"filename": "docs/a.md"}]}),
        }
        for name, (base, payload) in cases.items():
            with self.subTest(case=name):
                self.github.compare = payload
                self.assertFalse(run_decision(self.github, "pr-head", base=base).known)


if __name__ == "__main__":
    unittest.main()
