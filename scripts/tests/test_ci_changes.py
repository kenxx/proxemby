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
