import importlib.util
from pathlib import Path
import unittest
from unittest import mock

spec = importlib.util.spec_from_file_location("release_state", Path(__file__).resolve().parents[1] / "release-state.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)


def entry(tag, draft=False, prerelease=False):
    return {"tag_name": tag, "draft": draft, "prerelease": prerelease}


class ReleaseStateTests(unittest.TestCase):
    def test_existing_draft_is_not_public(self):
        self.assertEqual(release.state([], "v1.2.3"), "absent")
        self.assertEqual(release.state([entry("v1.2.3", draft=True)], "v1.2.3"), "draft")
        self.assertEqual(release.state([entry("v1.2.3")], "v1.2.3"), "published")
        with self.assertRaises(ValueError):
            release.state([entry("v1.2.3"), entry("v1.2.3", draft=True)], "v1.2.3")

    def test_old_release_cannot_replace_latest(self):
        public = [entry("v1.9.0"), entry("v1.10.0")]
        self.assertFalse(release.newest_stable(public, "v1.9.1"))
        self.assertTrue(release.newest_stable(public, "v1.10.0"))
        self.assertTrue(release.newest_stable(public + [entry("v2.0.0", draft=True),
                                                       entry("v2.1.0-rc1", prerelease=True)], "v1.10.0"))
        with self.assertRaises(ValueError):
            release.newest_stable(public, "v1.01.0")

    def test_tag_pinning_supports_lightweight_and_annotated_tags(self):
        tag = "v1.2.3"
        a, b = "a" * 40, "b" * 40
        ref = f"refs/tags/{tag}"
        self.assertEqual(release.tag_commit("", tag), "")
        self.assertEqual(release.tag_commit(f"{a}\t{ref}\n", tag), a)
        self.assertEqual(release.tag_commit(f"{a}\t{ref}\n{b}\t{ref}^{{}}\n", tag), b)
        with self.assertRaises(ValueError):
            release.tag_commit(f"{a}\trefs/tags/v1.2.4\n", tag)
        with self.assertRaises(ValueError):
            release.tag_commit(f"{b}\t{ref}^{{}}\n", tag)

    def test_requires_all_expected_assets_with_validated_digest(self):
        expected = {"test.deb": (4, "sha256:a"), "test.apk": (5, "sha256:b")}
        assets = [{"name": name, "size": size, "digest": digest, "state": "uploaded"}
                  for name, (size, digest) in expected.items()]
        release.verify_asset_metadata({"assets": assets}, expected)
        with self.assertRaises(ValueError):
            release.verify_asset_metadata({"assets": assets[:1]}, expected)
        for key, invalid in (("size", 0), ("digest", "sha256:bad"), ("state", "new")):
            with self.subTest(key=key):
                old = assets[0][key]
                assets[0][key] = invalid
                with self.assertRaises(ValueError):
                    release.verify_asset_metadata({"assets": assets}, expected)
                assets[0][key] = old


class PublishGuardTests(unittest.TestCase):
    def test_published_assets_cannot_be_staged(self):
        with mock.patch.dict(release.os.environ, {"GITHUB_REPOSITORY": "kenxx/proxemby"}), \
             mock.patch.object(release.sys, "argv", ["release-state.py", "verify-draft-and-select-latest", "v1.2.3"]), \
             mock.patch.object(release, "releases", return_value=[entry("v1.2.3")]):
            with self.assertRaises(ValueError):
                release.main()

    def test_draft_cannot_be_promoted_to_latest(self):
        with mock.patch.dict(release.os.environ, {"GITHUB_REPOSITORY": "kenxx/proxemby"}), \
             mock.patch.object(release.sys, "argv", ["release-state.py", "can-promote", "v1.2.3"]), \
             mock.patch.object(release, "releases", return_value=[entry("v1.2.3", draft=True)]):
            with self.assertRaises(ValueError):
                release.main()
