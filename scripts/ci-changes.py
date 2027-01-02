#!/usr/bin/env python3
"""Decide whether full CI is required or an exact prior validation can be reused.

A pure version bump needs metadata validation. For a main push, reuse is only
allowed with trusted full validation of its direct parent (version bump) or
an identical synthetic PR merge tree (ordinary source merge). Unknown diffs
and API failures always fall back to full CI.
"""
import json
import os
import re
import subprocess
import sys
import tomllib

SHA = re.compile(r"[0-9a-f]{40}")
VERSION = re.compile(r"(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")
CHANGES = re.compile(r"\.changeset/[A-Za-z0-9_-]+\.md")
METADATA = {"Cargo.toml", "Cargo.lock", "package.json", "package-lock.json", "CHANGELOG.md"}


def require(value, reason):
    if not value:
        raise ValueError(reason)


def git(*args):
    return subprocess.check_output(["git", *args], timeout=15)


def unique_json(data):
    def object_pairs(pairs):
        result = {}
        for key, value in pairs:
            require(key not in result, f"Duplicate JSON key: {key}")
            result[key] = value
        return result
    return json.loads(data, object_pairs_hook=object_pairs)


def read_metadata(read, version):
    """Remove exactly the own-package version fields; all other data must match."""
    pkg = unique_json(read("package.json"))
    require(pkg["name"] == "proxemby" and pkg["private"] is True, "Unexpected release package")
    require(pkg["version"] == version, "Unexpected package version")
    pkg["version"] = None

    npm_lock = unique_json(read("package-lock.json"))
    root = npm_lock["packages"][""]
    require(npm_lock["name"] == root["name"] == "proxemby", "Unexpected npm lock")
    require(npm_lock["version"] == root["version"] == version, "npm lock version mismatch")
    npm_lock["version"] = root["version"] = None

    cargo = tomllib.loads(read("Cargo.toml"))
    require(cargo["package"]["name"] == "proxemby" and cargo["package"]["version"] == version,
            "Cargo package version mismatch")
    cargo["package"]["version"] = None

    lock = tomllib.loads(read("Cargo.lock"))
    entries = [entry for entry in lock["package"] if entry["name"] == "proxemby" and "source" not in entry]
    require(len(entries) == 1 and entries[0]["version"] == version, "Cargo.lock version mismatch")
    entries[0]["version"] = None
    return json.dumps([pkg, npm_lock, cargo, lock], sort_keys=True, allow_nan=False)


def version_only(changes, old, new):
    """Strict whitelist; changes are (old_mode, new_mode, status, path)."""
    paths = set()
    consumed = 0
    for old_mode, new_mode, status, path in changes:
        require(path not in paths, "Duplicate diff path")
        paths.add(path)
        if path in METADATA:
            require((old_mode, new_mode, status) == ("100644", "100644", "M"),
                    f"Unexpected metadata file mode/status: {path}")
        else:
            require(CHANGES.fullmatch(path) and path != ".changeset/README.md"
                    and (old_mode, new_mode, status) == ("100644", "000000", "D"),
                    f"Not a release-only path: {path}")
            text = old(path)
            header = re.match(r'''\A---\r?\n(?:"proxemby"|'proxemby'|proxemby): (?:patch|minor|major)\r?\n---\r?\n''', text)
            require(header is not None and bool(text[header.end():].strip()), "Invalid consumed changeset")
            consumed += 1
    require(METADATA <= paths and consumed > 0, "Not a complete version bump")
    previous = unique_json(old("package.json"))["version"]
    current = unique_json(new("package.json"))["version"]
    require(VERSION.fullmatch(previous) and VERSION.fullmatch(current), "Unsupported release version")
    require(tuple(map(int, current.split("."))) > tuple(map(int, previous.split("."))),
            "Version must increase")
    require(read_metadata(old, previous) == read_metadata(new, current),
            "Dependency or manifest data changed")

    heading = "# proxemby\n\n"
    old_log, new_log = old("CHANGELOG.md"), new("CHANGELOG.md")
    require(old_log.startswith(heading) and new_log.startswith(heading + f"## {current}\n\n"),
            "Unexpected changelog structure")
    old_history = old_log[len(heading):]
    require(bool(old_history) and new_log.endswith(old_history), "Changelog history changed")
    section = new_log[len(heading):len(new_log) - len(old_history)]
    require(len(re.findall(r"^## ", section, flags=re.M)) == 1
            and bool(section[len(f"## {current}\n\n"):].strip()), "Missing or invalid release notes")


def parse_diff(raw):
    fields = raw.decode("utf-8").split("\0")
    require(fields[-1] == "" and len(fields) % 2 == 1, "Malformed Git diff")
    result = []
    for info, path in zip(fields[0:-1:2], fields[1:-1:2]):
        old_mode, new_mode, _, _, status = info.removeprefix(":").split()
        require(info.startswith(":"), "Malformed Git diff entry")
        result.append((old_mode, new_mode, status, path))
    return result


def gh(path):
    return json.loads(subprocess.check_output(["gh", "api", path], timeout=10))


def successful_job(jobs, name, steps):
    matches = [job for job in jobs if job["name"] == name]
    if len(matches) != 1:
        return None
    job = matches[0]
    if job["conclusion"] == "success" and steps <= {
        step["name"] for step in job.get("steps", []) if step["conclusion"] == "success"
    }:
        return job
    return None


def full_jobs_passed(jobs):
    return (successful_job(jobs, "Lint", {"Format", "Clippy"}) is not None
            and successful_job(jobs, "Test", {"Test"}) is not None)


def latest_matching_run(runs, matching):
    # A newer failed or pending run invalidates an older green result.
    return max((run for run in runs if matching(run)),
               key=lambda run: (run.get("created_at", ""), run["id"]), default=None)


def attempt_jobs(repo, run, query):
    return query(f"repos/{repo}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100")["jobs"]


def reusable_source_diff(changes):
    """Only ordinary Rust source/tests and known docs/changeset paths.

    Changes to workflow/helpers, build config, dependencies, executable modes,
    symlinks, packaging or any other unknown input force full main CI.
    """
    if not changes:
        return False
    for old_mode, new_mode, status, path in changes:
        if (old_mode, new_mode, status) not in {
            ("100644", "100644", "M"), ("000000", "100644", "A"),
            ("100644", "000000", "D"),
        }:
            return False
        if (path.startswith(("src/", "tests/")) and path.endswith(".rs")
                or path in {"README.md", "examples/proxemby.toml"}
                or CHANGES.fullmatch(path) and path != ".changeset/README.md"):
            continue
        return False
    return True


def read_proof_log(repo, job_id):
    return subprocess.check_output(
        ["gh", "api", f"repos/{repo}/actions/jobs/{job_id}/logs"], timeout=10
    ).decode("utf-8")


def proof_matches(log, repo, run, pr, base, head, tree):
    if len(log) > 2_000_000:
        return False
    # GitHub job logs prefix each output line with its UTC timestamp. The
    # unique anchored marker excludes the echoed workflow command itself.
    matches = re.findall(r"(?m)^(?:[0-9T:.\-]+Z )?PROXEMBY_CI_TREE_V1 (\{[^\r\n]+\})\r?$", log)
    if len(matches) != 1:
        return False
    proof = unique_json(matches[0])
    if not isinstance(proof, dict):
        return False
    merge = proof.get("merge", "")
    if (isinstance(merge, str) and SHA.fullmatch(merge) and merge not in {base, head}
            and proof == {"repo": repo, "run": run["id"], "attempt": run["run_attempt"],
                          "pr": pr["number"], "base": base, "head": head, "merge": merge,
                          "tree": tree}):
        return merge
    return False


def verified_pr_merge(repo, commit, query=gh, read_log=read_proof_log):
    """Reuse only a successful same-repo PR run on this exact merged tree."""
    parents = git("rev-list", "--parents", "-n1", commit).decode().split()
    if len(parents) not in {2, 3} or parents[0] != commit or not all(SHA.fullmatch(value) for value in parents):
        return False
    # A squash merge has just one parent. Resolve its PR head from the
    # actual completed PR record, never infer it from a commit message.
    base = parents[1]
    changes = parse_diff(git("diff", "--raw", "--no-abbrev", "--no-renames", "-z", base, commit))
    if not reusable_source_diff(changes):
        return False
    tree = git("rev-parse", f"{commit}^{{tree}}").decode().strip()
    if not SHA.fullmatch(tree):
        return False
    # Actions' pull_requests list can become empty after merge. Query the
    # PR associated with the actual merge commit instead, and require the
    # precise completed merge plus same-repository head/base.
    prs = query(f"repos/{repo}/commits/{commit}/pulls?per_page=100")
    matches = [pr for pr in prs if pr["merge_commit_sha"] == commit and pr["merged_at"]
               and not pr["draft"] and pr["base"]["ref"] == "main"
               and pr["base"]["sha"] == base and SHA.fullmatch(pr["head"]["sha"])
               and (len(parents) == 2 or pr["head"]["sha"] == parents[2])
               and pr["base"]["repo"]["full_name"] == repo and pr["head"]["repo"]["full_name"] == repo]
    if len(matches) != 1:
        return False
    pr = matches[0]
    head = pr["head"]["sha"]
    runs = query(f"repos/{repo}/actions/workflows/ci.yml/runs?head_sha={head}&event=pull_request&per_page=10")
    run = latest_matching_run(runs["workflow_runs"], lambda run:
        run["head_sha"] == head and run["event"] == "pull_request"
        and run["path"] == ".github/workflows/ci.yml"
        and run["repository"]["full_name"] == repo and run["head_repository"]["full_name"] == repo)
    if not run or run["status"] != "completed" or run["conclusion"] != "success":
        return False
    repo_id = run["repository"]["id"]
    if (pr["base"]["repo"]["id"] != repo_id or pr["head"]["repo"]["id"] != repo_id
            or run["head_repository"]["id"] != repo_id):
        return False
    jobs = attempt_jobs(repo, run, query)
    gate = successful_job(jobs, "CI Gate", {"Require successful validation",
                                           "Checkout tested PR merge commit", "Record tested PR tree"})
    if not full_jobs_passed(jobs) or gate is None:
        return False
    synthetic = proof_matches(read_log(repo, gate["id"]), repo, run, pr, base, head, tree)
    if synthetic:
        # Confirm the proven synthetic commit still exists with the stated
        # tree and exactly the same base/head parents. A squash merge can
        # have a different commit ID but the identical validated tree.
        tested = query(f"repos/{repo}/git/commits/{synthetic}")
        if (tested["sha"] == synthetic and tested["tree"]["sha"] == tree
                and [parent["sha"] for parent in tested["parents"]] == [base, head]):
            print(f"Reusing exact PR tree validation from run {run['id']} on {tree}")
            return True
    return False


def full_main_validation(repo, commit, query=gh):
    """Require a successful main run on this precise parent.

    Full Lint/Test is direct proof. If main reused the PR's full validation,
    revalidate the original PR proof rather than treating skipped jobs as tests.
    """
    runs = query(f"repos/{repo}/actions/workflows/ci.yml/runs?head_sha={commit}&event=push&branch=main&per_page=100")
    run = latest_matching_run(runs["workflow_runs"], lambda run:
        run["head_sha"] == commit and run["head_branch"] == "main"
        and run["event"] == "push" and run["path"] == ".github/workflows/ci.yml")
    if not run or run["status"] != "completed" or run["conclusion"] != "success":
        return False
    jobs = attempt_jobs(repo, run, query)
    if full_jobs_passed(jobs):
        print(f"Reusing full main CI run {run['id']} on {commit}")
        return True
    skipped = all(sum(job["name"] == name and job["conclusion"] == "skipped" for job in jobs) == 1
                  for name in ("Lint", "Test"))
    if (skipped and successful_job(jobs, "CI Gate", {"Require successful validation"}) is not None
            and verified_pr_merge(repo, commit, query)):
        print(f"Parent main run {run['id']} inherited exact PR tree validation")
        return True
    return False


def classify():
    base = os.environ["BASE_SHA"]
    event = os.environ["EVENT"]
    require(SHA.fullmatch(base), "Missing base SHA")
    head = git("rev-parse", "HEAD").decode().strip()
    require(SHA.fullmatch(head) and git("rev-parse", "HEAD^1").decode().strip() == base,
            "Base is not the first parent")
    changes = parse_diff(git("diff", "--raw", "--no-abbrev", "--no-renames", "-z", base, head))
    try:
        version_only(changes,
                     lambda path: git("show", f"{base}:{path}").decode(),
                     lambda path: git("show", f"{head}:{path}").decode())
    except ValueError:
        if event == "push" and reusable_source_diff(changes) and verified_pr_merge(os.environ["GITHUB_REPOSITORY"], head):
            return
        raise
    if event == "push":
        require(full_main_validation(os.environ["GITHUB_REPOSITORY"], base),
                "Parent has no completed full main validation")
    else:
        require(event == "pull_request", "Unexpected event")


if __name__ == "__main__":
    try:
        classify()
    except (ValueError, KeyError, TypeError, UnicodeError, OSError, subprocess.SubprocessError) as exc:
        print(f"Full CI required: {exc}", file=sys.stderr)
        full = "true"
    else:
        print("Reusing validation: run metadata checks without repeated Lint/Test")
        full = "false"
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.write(f"full={full}\n")
