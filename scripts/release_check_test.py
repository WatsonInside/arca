#!/usr/bin/env python3
"""发布预检（T09）回归：资产/摘要/tar 安全/provenance/import 副作用/文案。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import pathlib
import plistlib
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
from subprocess import CompletedProcess, TimeoutExpired

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from arca import util  # noqa: E402
import release_check as rc  # noqa: E402
from _paths import build_dir


def _tmp_root() -> pathlib.Path:
    return pathlib.Path(tempfile.mkdtemp(prefix="release-check-", dir=build_dir()))


def make_app(root: pathlib.Path, version: str | None = None) -> pathlib.Path:
    app = root / "release" / "Arca.app"
    (app / "Contents" / "MacOS").mkdir(parents=True)
    plist = {"CFBundleShortVersionString": version or util.APP_VERSION}
    (app / "Contents" / "Info.plist").write_bytes(plistlib.dumps(plist))
    exe = app / "Contents" / "MacOS" / "Arca"
    exe.write_bytes(b"#!/bin/sh\n")
    exe.chmod(0o755)
    return app


def make_tar(dest: pathlib.Path) -> pathlib.Path:
    payload = dest.parent / "payload" / "Arca.app"
    (payload / "Contents").mkdir(parents=True)
    (payload / "Contents" / "Info.plist").write_bytes(b"x")
    with tarfile.open(dest, "w:xz") as tf:
        tf.add(payload, arcname="Arca.app")
    return dest


def make_dist(root: pathlib.Path, version: str) -> pathlib.Path:
    dist = root / "dist"
    dist.mkdir(parents=True)
    (dist / f"Arca-{version}.dmg").write_bytes(b"dmg")
    (dist / f"Arca-{version}.pkg").write_bytes(b"pkg")
    archive = make_tar(dist / f"Arca-{version}-mac.tar.xz")
    (dist / f"Arca-{version}-release-notes.txt").write_text("notes\n", encoding="utf-8")
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    (dist / f"Arca-{version}-mac.tar.xz.sha256").write_text(
        f"{digest}  {archive.name}\n", encoding="utf-8")
    return dist


def make_summary(root: pathlib.Path, head: str, *, clean=True, result="PASS",
                 head_value=None) -> pathlib.Path:
    log = root / "suite.log"
    log.write_text("ok\n", encoding="utf-8")
    data = {
        "head": head_value or head,
        "worktree_clean": clean,
        "suites": [{"name": "node", "result": result,
                    "log": str(log)}],
        "logs": [str(log)],
    }
    path = root / "all-test-summary-test.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


class ReleaseCheckTests(unittest.TestCase):
    signature = (b"Identifier=com.arca.archive\nAuthority=Developer ID Application: Test (TESTTEAM01)\n"
                 b"TeamIdentifier=TESTTEAM01\nCodeDirectory v=20500 size=700 flags=0x10000(runtime)\n")

    def setUp(self):
        self.root = _tmp_root()
        self.addCleanup(lambda: __import__("shutil").rmtree(self.root, ignore_errors=True))
        self.head = "a" * 40

    def test_app_version_pass_and_mismatch(self):
        app = make_app(self.root)
        self.assertEqual(rc.check_app_version(app, util.APP_VERSION)["status"], "PASS")
        self.assertEqual(rc.check_app_version(app, "9.9.9")["status"], "FAIL")

    def test_assets_and_digest(self):
        dist = make_dist(self.root, "1.1.0")
        results = {r["name"]: r for r in rc.check_assets(dist, "1.1.0")}
        self.assertEqual(results["assets"]["status"], "PASS")
        self.assertEqual(results["digest"]["status"], "PASS")

    def test_missing_asset_fails(self):
        dist = make_dist(self.root, "1.1.0")
        (dist / "Arca-1.1.0.pkg").unlink()
        results = rc.check_assets(dist, "1.1.0")
        self.assertTrue(any(r["name"] == "assets" and r["status"] == "FAIL" for r in results))

    def test_digest_mismatch_fails(self):
        dist = make_dist(self.root, "1.1.0")
        sidecar = dist / "Arca-1.1.0-mac.tar.xz.sha256"
        sidecar.write_text("0" * 64 + "  Arca-1.1.0-mac.tar.xz\n", encoding="utf-8")
        results = {r["name"]: r for r in rc.check_assets(dist, "1.1.0")}
        self.assertEqual(results["digest"]["status"], "FAIL")

    def test_tar_safety_pass(self):
        archive = make_tar(self.root / "ok.tar.xz")
        self.assertEqual(rc.check_tar_safety(archive)["status"], "PASS")

    def test_tar_safety_rejects_traversal_and_escape(self):
        archive = self.root / "bad.tar.xz"
        with tarfile.open(archive, "w:xz") as tf:
            info = tarfile.TarInfo("Arca.app/../../evil.txt")
            data = b"evil"
            info.size = len(data)
            tf.addfile(info, io.BytesIO(data))
        self.assertEqual(rc.check_tar_safety(archive)["status"], "FAIL")

        archive2 = self.root / "bad-link.tar.xz"
        with tarfile.open(archive2, "w:xz") as tf:
            info = tarfile.TarInfo("Arca.app/link")
            info.type = tarfile.SYMTYPE
            info.linkname = "../../etc/passwd"
            tf.addfile(info)
        self.assertEqual(rc.check_tar_safety(archive2)["status"], "FAIL")

    def test_provenance(self):
        summary = make_summary(self.root, self.head)
        self.assertEqual(rc.check_provenance(summary, self.head)["status"], "PASS")
        self.assertEqual(rc.check_provenance(summary, "b" * 40)["status"], "FAIL")
        summary2 = make_summary(self.root, self.head, clean=False)
        self.assertEqual(rc.check_provenance(summary2, self.head)["status"], "FAIL")
        summary3 = make_summary(self.root, self.head, result="FAIL")
        self.assertEqual(rc.check_provenance(summary3, self.head)["status"], "FAIL")

    def test_import_side_effects(self):
        result = rc.check_import_side_effects()
        self.assertEqual(result["status"], "PASS", result["detail"])

    def test_network_wording(self):
        self.assertEqual(rc.check_network_wording(ROOT / "scripts" / "package.py")["status"],
                         "PASS")
        bad = self.root / "package.py"
        bad.write_text("x = '所有处理都在本机完成，不会联网'\n", encoding="utf-8")
        self.assertEqual(rc.check_network_wording(bad)["status"], "FAIL")

    def test_collect_ok(self):
        app = make_app(self.root)
        dist = make_dist(self.root, util.APP_VERSION)
        summary = make_summary(self.root, self.head)
        results = rc.collect(app, dist, summary, self.head)
        failing = [r for r in results if r["status"] == "FAIL"]
        self.assertEqual(failing, [], failing)
        self.assertNotIn("developer-id", [r["name"] for r in results])

    def test_distribution_rejects_adhoc_or_wrong_identity_before_trust_checks(self):
        for data in (b"Signature=adhoc\nTeamIdentifier=not set", self.signature.replace(b"runtime", b"none"),
                     self.signature.replace(b"TESTTEAM01", b"OTHERTM001"),
                     self.signature.replace(b"com.arca.archive", b"com.other.app")):
            with self.subTest(data=data), patch.object(rc, "_run", return_value=CompletedProcess([], 0, data)) as run:
                checks = rc.check_distribution(self.root, "TESTTEAM01")
                self.assertIn("FAIL", [c["status"] for c in checks])
                self.assertEqual(run.call_count, 1)

    def test_distribution_requires_both_ticket_and_notarized_assessment(self):
        info = CompletedProcess([], 0, self.signature)
        ok = CompletedProcess([], 0, b"source=Notarized Developer ID\n")
        for ticket, assessment, expected in (
                (ok, ok, ["PASS", "PASS"]),
                (CompletedProcess([], 1, b"no ticket"), ok, ["FAIL", "PASS"]),
                (ok, CompletedProcess([], 0, b"accepted"), ["PASS", "FAIL"]),
                (FileNotFoundError(), TimeoutExpired("spctl", 60), ["FAIL", "FAIL"])):
            with patch.object(rc, "_run", side_effect=[info, ticket, assessment]) as run:
                checks = rc.check_distribution(self.root, "TESTTEAM01")
                self.assertEqual([c["status"] for c in checks], ["PASS", "PASS", *expected])
                self.assertEqual([c.args[0][0] for c in run.call_args_list], ["codesign", "xcrun", "spctl"])

    def test_distribution_implies_integrity_even_if_tools_unavailable(self):
        with patch.object(rc, "_run", side_effect=FileNotFoundError()):
            self.assertEqual(rc.check_signature(self.root)[0]["status"], "WARN")
            checks = rc.collect(make_app(self.root), make_dist(self.root, util.APP_VERSION),
                                make_summary(self.root, self.head), self.head, distribution_team="TESTTEAM01")
        status = {c["name"]: c["status"] for c in checks}
        for key in ("developer-id", "app-resources", "codesign-verify"):
            self.assertEqual(status[key], "FAIL")

    def test_resource_mismatch_and_fingerprints(self):
        app = make_app(self.root)
        res = app / "Contents/Resources"
        for path in ("python/bin/python3.13", "python/lib/libpython3.13.dylib",
                     "app/vendor/7zz", "app/vendor/zstd", "app/vendor/par2"):
            (res / path).parent.mkdir(parents=True, exist_ok=True)
            (res / path).write_bytes(b"binary")
        for base in (self.root / "src", res / "app"):
            (base / "arca").mkdir(parents=True)
            (base / "main.py").write_bytes(b"main")
            (base / "arca/file.py").write_bytes(b"ok")
        result = rc.check_resources(app, self.root)
        self.assertEqual(result["status"], "PASS")
        self.assertEqual(result["sha256"]["app/vendor/7zz"], hashlib.sha256(b"binary").hexdigest())
        (res / "app/arca/file.py").write_bytes(b"old")
        self.assertEqual(rc.check_resources(app, self.root)["status"], "FAIL")

    def test_build_inputs_pinned(self):
        pins = dict(line.split("==") for line in (ROOT / "requirements-build.txt").read_text().splitlines()
                    if line and not line.startswith("#"))
        self.assertRegex((ROOT / ".python-version").read_text().strip(), r"^3\.13\.\d+$")
        self.assertRegex(pins["pyobjc-core"], r"^\d+\.\d+(?:\.\d+)?$")
        for framework in ("Cocoa", "WebKit", "Security", "LocalAuthentication", "UniformTypeIdentifiers"):
            self.assertEqual(pins["pyobjc-framework-" + framework], pins["pyobjc-core"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
