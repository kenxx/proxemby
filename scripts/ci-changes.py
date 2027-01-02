#!/usr/bin/env python3
"""Decide whether the checked-out tree differs from its parent only by a release bump.

A PR's synthetic merge commit is compared to its actual base. A main push may
reuse full validation only for its directly preceding, successfully tested
main commit. Unknown diffs and API failures always fall back to full CI.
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
    return json.loads(subprocess.check_output(["gh", "api", path], timeout=15))


def full_main_validation(repo, commit, query=gh):
    """A skipped job is not proof; require successful Lint and Test on this SHA."""
    runs = query(f"repos/{repo}/actions/workflows/ci.yml/runs?head_sha={commit}&event=push&branch=main&per_page=100")
    for run in runs["workflow_runs"]:
        if not (run["head_sha"] == commit and run["head_branch"] == "main"
                and run["event"] == "push" and run["path"] == ".github/workflows/ci.yml"
                and run["status"] == "completed" and run["conclusion"] == "success"):
            continue
        response = query(f"repos/{repo}/actions/runs/{run['id']}/attempts/{run['run_attempt']}/jobs?per_page=100")
        jobs = response["jobs"]
        required = {"Lint": {"Format", "Clippy"}, "Test": {"Test"}}
        if all(sum(job["name"] == name and job["conclusion"] == "success"
                   and names <= {step["name"] for step in job.get("steps", [])
                                 if step["conclusion"] == "success"}
                   for job in jobs) == 1 for name, names in required.items()):
            print(f"Reusing full main CI run {run['id']} on {commit}")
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
    version_only(changes,
                 lambda path: git("show", f"{base}:{path}").decode(),
                 lambda path: git("show", f"{head}:{path}").decode())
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
        print("Version-only change: run metadata validation")
        full = "false"
    with open(os.environ["GITHUB_OUTPUT"], "a") as output:
        output.write(f"full={full}\n")
