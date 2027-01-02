#!/usr/bin/env python3
"""Release planning/verification helpers. No mutation of GitHub is done here."""
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys

STABLE_TAG = re.compile(r"v(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)")
SHA = re.compile(r"[0-9a-f]{40}")


def semver(tag):
    match = STABLE_TAG.fullmatch(tag)
    if not match:
        raise ValueError(f"Invalid stable release tag: {tag}")
    return tuple(map(int, match.groups()))


def releases(repo):
    data = subprocess.check_output(["gh", "api", "--paginate", "--slurp",
                                    f"repos/{repo}/releases?per_page=100"], timeout=45)
    return [release for page in json.loads(data) for release in page]


def release_for_tag(items, tag):
    matches = [item for item in items if item["tag_name"] == tag]
    if len(matches) > 1:
        raise ValueError(f"Multiple releases for {tag}")
    return matches[0] if matches else None


def state(items, tag):
    release = release_for_tag(items, tag)
    return "absent" if release is None else ("draft" if release["draft"] else "published")


def newest_stable(items, tag):
    version = semver(tag)
    return not any(semver(item["tag_name"]) > version for item in items
                   if not item["draft"] and not item["prerelease"]
                   and STABLE_TAG.fullmatch(item["tag_name"]))


def file_digest(path):
    with path.open("rb") as stream:
        return "sha256:" + hashlib.file_digest(stream, "sha256").hexdigest()


def verify_assets(release, files):
    expected = {path.name: (path.stat().st_size, file_digest(path)) for path in files}
    verify_asset_metadata(release, expected)


def verify_asset_metadata(release, expected):
    assets = release["assets"]
    if len(assets) != len(expected) or set(expected) != {asset["name"] for asset in assets}:
        raise ValueError("Release asset names do not match the expected set")
    for asset in assets:
        if asset["state"] != "uploaded" or (asset["size"], asset["digest"]) != expected[asset["name"]]:
            raise ValueError(f"Release asset digest/size mismatch: {asset['name']}")


def tag_commit(raw, tag):
    ref = f"refs/tags/{tag}"
    values = {}
    for row in raw.splitlines():
        sha, name = row.split("\t")
        if name not in {ref, ref + "^{}"} or not SHA.fullmatch(sha) or name in values:
            raise ValueError("Unexpected tag ref")
        values[name] = sha
    if not values:
        return ""
    if ref not in values:
        raise ValueError("Peeled tag without a tag ref")
    return values.get(ref + "^{}", values[ref])


def remote_tag_commit(repo, tag):
    ref = f"refs/tags/{tag}"
    data = subprocess.check_output(["git", "ls-remote", f"https://github.com/{repo}.git", ref, ref + "^{}"],
                                   text=True, timeout=30)
    return tag_commit(data, tag)


def main():
    command, tag, *args = sys.argv[1:]
    semver(tag)
    repo = os.environ["GITHUB_REPOSITORY"]
    if command == "tag-commit":
        print(remote_tag_commit(repo, tag))
        return
    items = releases(repo)
    if command == "state":
        print(state(items, tag))
    elif command == "newest":
        print("true" if newest_stable(items, tag) else "false")
    elif command in {"verify-assets", "verify-draft-and-select-latest"}:
        release = release_for_tag(items, tag)
        if release is None or not release["draft"]:
            raise ValueError(f"{tag} is not a draft release")
        verify_assets(release, [Path(arg) for arg in args])
        if command == "verify-draft-and-select-latest":
            print("true" if newest_stable(items, tag) else "false")
    elif command == "can-promote":
        if state(items, tag) != "published":
            raise ValueError(f"{tag} has not been published")
        print("true" if newest_stable(items, tag) else "false")
    else:
        raise ValueError(f"Unknown command: {command}")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, KeyError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(str(exc))
