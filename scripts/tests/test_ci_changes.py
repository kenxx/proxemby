import importlib.util
import json
from pathlib import Path
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location("ci_changes", Path(__file__).resolve().parents[1] / "ci-changes.py")
ci = importlib.util.module_from_spec(spec)
spec.loader.exec_module(ci)


def files(version):
    pkg = {"name": "proxemby", "private": True, "version": version, "devDependencies": {"@changesets/cli": "3.0.3"}}
    npm = {"name": "proxemby", "version": version, "lockfileVersion": 3,
           "packages": {"": pkg.copy(), "node_modules/@changesets/cli": {"version": "3.0.3"}}}
    return {
        "package.json": json.dumps(pkg),
        "package-lock.json": json.dumps(npm),
        "Cargo.toml": f'[package]\nname = "proxemby"\nversion = "{version}"\n[dependencies]\nbytes = "1"\n',
        "Cargo.lock": f'[[package]]\nname = "proxemby"\nversion = "{version}"\ndependencies = ["bytes"]\n[[package]]\nname = "bytes"\nversion = "1.1.0"\nsource = "registry"\n',
        "CHANGELOG.md": "# proxemby\n\n## 0.6.0\n\n- Previous release\n",
    }


class VersionOnlyTests(unittest.TestCase):
    def setUp(self):
        self.old = files("0.6.0")
        self.new = files("0.6.1")
        self.new["CHANGELOG.md"] = "# proxemby\n\n## 0.6.1\n\n- New release\n\n## 0.6.0\n\n- Previous release\n"
        self.changes = [("100644", "100644", "M", path) for path in self.old]
        self.old[".changeset/quiet-ports.md"] = '---\n"proxemby": patch\n---\n\nRelease notes\n'
        self.changes.append(("100644", "000000", "D", ".changeset/quiet-ports.md"))

    def check(self):
        ci.version_only(self.changes, self.old.__getitem__, self.new.__getitem__)

    def test_pure_bump(self):
        self.check()

    def test_unexpected_paths_or_modes_require_full_ci(self):
        for path in ("src/main.rs", ".github/workflows/ci.yml", ".changeset/README.md", "scripts/sync-version.mjs"):
            with self.subTest(path=path):
                self.changes.append(("100644", "000000", "D", path))
                with self.assertRaises(ValueError):
                    self.check()
                self.changes.pop()
        self.changes[0] = ("100644", "120000", "T", self.changes[0][3])
        with self.assertRaises(ValueError):
            self.check()

    def test_dependencies_are_not_version_metadata(self):
        for file, previous, current in (
            ("Cargo.toml", 'bytes = "1"', 'bytes = "2"'),
            ("Cargo.lock", "1.1.0", "1.2.0"),
            ("package.json", "3.0.3", "3.0.4"),
            ("package-lock.json", "3.0.3", "3.0.4"),
        ):
            with self.subTest(file=file):
                content = self.new[file]
                self.new[file] = content.replace(previous, current)
                with self.assertRaises(ValueError):
                    self.check()
                self.new[file] = content

    def test_metadata_out_of_sync_or_history_changed(self):
        for file in ("Cargo.toml", "Cargo.lock", "package-lock.json"):
            with self.subTest(file=file):
                content = self.new[file]
                self.new[file] = self.old[file]
                with self.assertRaises(ValueError):
                    self.check()
                self.new[file] = content
        self.new["CHANGELOG.md"] += "unexpected old history edit"
        with self.assertRaises(ValueError):
            self.check()

    def test_requires_consumed_changeset_and_complete_version_fields(self):
        self.changes.pop()
        with self.assertRaises(ValueError):
            self.check()
        self.changes.append(("100644", "000000", "D", ".changeset/quiet-ports.md"))
        self.changes = [change for change in self.changes if change[3] != "Cargo.lock"]
        with self.assertRaises(ValueError):
            self.check()

    def test_invalid_consumed_changeset_requires_full_ci(self):
        self.old[".changeset/quiet-ports.md"] = "not a Changesets file"
        with self.assertRaises(ValueError):
            self.check()

    def test_parse_nul_delimited_git_diff(self):
        entry = b":100644 100644 abc def M\0Cargo.toml\0:100644 000000 def 000 D\0.changeset/a.md\0"
        self.assertEqual(ci.parse_diff(entry), [
            ("100644", "100644", "M", "Cargo.toml"),
            ("100644", "000000", "D", ".changeset/a.md"),
        ])


class MainValidationTests(unittest.TestCase):
    def setUp(self):
        self.sha = "a" * 40
        self.run = {"head_sha": self.sha, "head_branch": "main", "event": "push",
                    "path": ".github/workflows/ci.yml", "status": "completed",
                    "conclusion": "success", "id": 123, "run_attempt": 2}
        self.jobs = [{"name": "Lint", "conclusion": "success", "steps": [
                       {"name": "Format", "conclusion": "success"}, {"name": "Clippy", "conclusion": "success"}]},
                     {"name": "Test", "conclusion": "success", "steps": [{"name": "Test", "conclusion": "success"}]}]

    def query(self, path):
        if "workflows/ci.yml/runs" in path:
            self.assertIn(self.sha, path)
            return {"workflow_runs": [self.run]}
        self.assertIn("/runs/123/attempts/2/jobs", path)
        return {"jobs": self.jobs}

    def check(self):
        return ci.full_main_validation("kenxx/proxemby", self.sha, self.query)

    def test_requires_actual_full_run(self):
        self.assertTrue(self.check())
        self.jobs[1]["steps"][0]["conclusion"] = "skipped"
        self.assertFalse(self.check())
        self.jobs[1]["steps"][0]["conclusion"] = "success"
        self.jobs[1]["conclusion"] = "skipped"
        self.assertFalse(self.check())

    def test_newer_non_green_run_invalidates_old_main_success(self):
        self.run["created_at"] = "2027-01-01T08:00:00Z"
        for status, conclusion in (("completed", "failure"), ("in_progress", None)):
            with self.subTest(status=status):
                newer = dict(self.run, id=124, created_at="2027-01-02T08:00:00Z",
                             status=status, conclusion=conclusion)
                def query(path):
                    self.assertIn("workflows/ci.yml/runs", path)
                    return {"workflow_runs": [self.run, newer]}
                self.assertFalse(ci.full_main_validation("kenxx/proxemby", self.sha, query))

    def test_wrong_parent_branch_event_or_workflow_does_not_count(self):
        for key, value in (("head_sha", "b" * 40), ("head_branch", "other"), ("event", "pull_request"),
                           ("path", ".github/workflows/other.yml"), ("status", "in_progress"),
                           ("conclusion", "failure")):
            with self.subTest(key=key):
                previous = self.run[key]
                self.run[key] = value
                self.assertFalse(self.check())
                self.run[key] = previous


class ClassificationBaseTests(unittest.TestCase):
    def test_non_parent_base_is_rejected(self):
        base, head, actual = "a" * 40, "b" * 40, "c" * 40
        with mock.patch.dict(ci.os.environ, {"BASE_SHA": base, "EVENT": "push"}), \
             mock.patch.object(ci, "git", side_effect=[head.encode(), actual.encode()]):
            with self.assertRaises(ValueError):
                ci.classify()

    def test_main_requires_verified_parent_even_after_version_classification(self):
        base, head = "a" * 40, "b" * 40
        env = {"BASE_SHA": base, "EVENT": "push", "GITHUB_REPOSITORY": "kenxx/proxemby"}
        with mock.patch.dict(ci.os.environ, env), \
             mock.patch.object(ci, "git", side_effect=[head.encode(), base.encode(), b""]), \
             mock.patch.object(ci, "version_only"), \
             mock.patch.object(ci, "full_main_validation", return_value=False) as proof:
            with self.assertRaises(ValueError):
                ci.classify()
            proof.assert_called_once_with("kenxx/proxemby", base)


class TestedTreeProofTests(unittest.TestCase):
    def setUp(self):
        self.repo = "kenxx/proxemby"
        self.base, self.head, self.commit, self.synthetic, self.tree = [char * 40 for char in "abcde"]
        repository = {"id": 1, "full_name": self.repo}
        self.pr = {"number": 7, "merge_commit_sha": self.commit, "merged_at": "2027-01-02T08:00:00Z", "draft": False,
                   "base": {"ref": "main", "sha": self.base, "repo": repository.copy()},
                   "head": {"sha": self.head, "repo": repository.copy()}}
        self.run = {"head_sha": self.head, "event": "pull_request", "path": ".github/workflows/ci.yml",
                    "status": "completed", "conclusion": "success", "id": 123, "run_attempt": 2,
                    "repository": repository, "head_repository": repository.copy(), "pull_requests": []}
        self.jobs = [
            {"id": 10, "name": "Lint", "conclusion": "success", "steps": [
                {"name": "Format", "conclusion": "success"}, {"name": "Clippy", "conclusion": "success"}]},
            {"id": 11, "name": "Test", "conclusion": "success", "steps": [{"name": "Test", "conclusion": "success"}]},
            {"id": 12, "name": "CI Gate", "conclusion": "success", "steps": [
                {"name": name, "conclusion": "success"} for name in ("Require successful validation",
                    "Checkout tested PR merge commit", "Record tested PR tree")]},
        ]
        self.proof = {"repo": self.repo, "run": 123, "attempt": 2, "pr": 7, "base": self.base,
                      "head": self.head, "merge": self.synthetic, "tree": self.tree}
        self.diff = b":100644 100644 abc def M\0src/main.rs\0"
        self.parents = f"{self.commit} {self.base} {self.head}".encode()
        self.tested = {"sha": self.synthetic, "tree": {"sha": self.tree},
                       "parents": [{"sha": self.base}, {"sha": self.head}]}

    def log(self):
        return "2027-01-02T08:00:00.123Z PROXEMBY_CI_TREE_V1 " + json.dumps(self.proof) + "\n"

    def query(self, path):
        if "/git/commits/" in path:
            self.assertIn(f"/git/commits/{self.synthetic}", path)
            return self.tested
        if "/commits/" in path:
            self.assertIn(f"/commits/{self.commit}/pulls", path)
            return [self.pr]
        if "workflows/ci.yml/runs" in path:
            self.assertIn(self.head, path)
            return {"workflow_runs": [self.run]}
        self.assertIn("/runs/123/attempts/2/jobs", path)
        return {"jobs": self.jobs}

    def check(self):
        with mock.patch.object(ci, "git", side_effect=[self.parents, self.diff, self.tree.encode()]):
            return ci.verified_pr_merge(self.repo, self.commit, self.query,
                                        lambda repo, job: self.log() if job == 12 and repo == self.repo else "")

    def test_exact_synthetic_tree_reused(self):
        self.assertTrue(self.check())
        self.parents = f"{self.commit} {self.base}".encode()
        self.assertTrue(self.check())  # squash merge, identical verified tree

    def test_newer_non_green_run_invalidates_old_pr_success(self):
        self.run["created_at"] = "2027-01-01T08:00:00Z"
        for status, conclusion in (("completed", "failure"), ("in_progress", None)):
            with self.subTest(status=status):
                newer = dict(self.run, id=124, created_at="2027-01-02T08:00:00Z",
                             status=status, conclusion=conclusion)
                def query(path):
                    if "workflows/ci.yml/runs" in path:
                        return {"workflow_runs": [self.run, newer]}
                    self.assertIn("/pulls?", path)
                    return self.query(path)
                with mock.patch.object(ci, "git", side_effect=[self.parents, self.diff, self.tree.encode()]):
                    self.assertFalse(ci.verified_pr_merge(self.repo, self.commit, query,
                                                          lambda repo, job: self.fail("Unexpected log read")))

    def test_mismatched_tree_parent_attempt_or_repo_rejected(self):
        for key, wrong in (("tree", "f" * 40), ("base", "f" * 40), ("head", "f" * 40),
                           ("attempt", 1), ("repo", "other/repo"), ("pr", 9), ("run", 999)):
            with self.subTest(key=key):
                old = self.proof[key]
                self.proof[key] = wrong
                self.assertFalse(self.check())
                self.proof[key] = old

    def test_fork_and_missing_proof_or_real_checks_rejected(self):
        self.pr["draft"] = True
        self.assertFalse(self.check())
        self.pr["draft"] = False
        self.pr["head"]["repo"]["full_name"] = "fork/proxemby"
        self.assertFalse(self.check())
        self.pr["head"]["repo"]["full_name"] = self.repo
        self.run["head_repository"]["full_name"] = "fork/proxemby"
        self.assertFalse(self.check())
        self.run["head_repository"]["full_name"] = self.repo
        self.jobs[1]["steps"][0]["conclusion"] = "skipped"
        self.assertFalse(self.check())
        self.jobs[1]["steps"][0]["conclusion"] = "success"
        self.jobs[2]["steps"][-1]["conclusion"] = "skipped"
        self.assertFalse(self.check())

    def test_synthetic_commit_api_must_confirm_parents_and_tree(self):
        self.tested["tree"]["sha"] = "f" * 40
        self.assertFalse(self.check())
        self.tested["tree"]["sha"] = self.tree
        self.tested["parents"].reverse()
        self.assertFalse(self.check())

    def test_non_unique_or_echoed_log_marker_rejected(self):
        log = self.log()
        self.assertFalse(ci.proof_matches(log * 2, self.repo, self.run, self.pr, self.base, self.head, self.tree))
        self.assertFalse(ci.proof_matches("echo '" + log, self.repo, self.run, self.pr, self.base, self.head, self.tree))

    def test_sensitive_changes_or_non_merge_commit_do_not_query(self):
        for path in (".github/workflows/ci.yml", "scripts/ci-changes.py", "Cargo.lock", ".cargo/config.toml",
                     "packaging/Dockerfile.release", "tests/runner.sh"):
            with self.subTest(path=path):
                with mock.patch.object(ci, "git", side_effect=[self.parents, f":100644 100644 abc def M\0{path}\0".encode()]):
                    self.assertFalse(ci.verified_pr_merge(self.repo, self.commit, lambda _: self.fail("unexpected API call")))
        with mock.patch.object(ci, "git", side_effect=[f"{self.commit} {self.base}".encode(), self.diff, self.tree.encode()]):
            self.assertFalse(ci.verified_pr_merge(self.repo, self.commit, lambda _: []))

    def test_parent_main_can_inherit_validated_pr_tree(self):
        run = {"head_sha": self.commit, "head_branch": "main", "event": "push", "path": ".github/workflows/ci.yml",
               "status": "completed", "conclusion": "success", "run_attempt": 1, "id": 88}
        jobs = [{"name": name, "conclusion": "skipped"} for name in ("Lint", "Test")]
        jobs += [{"name": "CI Gate", "conclusion": "success",
                  "steps": [{"name": "Require successful validation", "conclusion": "success"}]}]
        def query(path):
            return {"workflow_runs": [run]} if "workflows/ci.yml/runs" in path else {"jobs": jobs}
        with mock.patch.object(ci, "verified_pr_merge", return_value=True) as proof:
            self.assertTrue(ci.full_main_validation(self.repo, self.commit, query))
            proof.assert_called_once_with(self.repo, self.commit, query)
        with mock.patch.object(ci, "verified_pr_merge", return_value=False):
            self.assertFalse(ci.full_main_validation(self.repo, self.commit, query))
