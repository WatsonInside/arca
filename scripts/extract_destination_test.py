"""Phase 2.1 destination / conflict / recovery regression tests.

Real filesystem + bundled 7-Zip + local HTTP server, with an isolated HOME and
a password-save stub (nothing is ever written to the real Keychain).

Covers:
  A. destination root: missing / existing dir / existing regular file /
     auto-rename / normal merge / rejected invalid merge / enqueue-time race;
  B. file-on-dir and dir-on-file conflicts under rename/skip/overwrite,
     checking the actual output tree and pre-existing file bytes;
  C. structured Chinese feedback for no-space, permission, read-only, missing
     path, changed path, same-name file, generic engine failures, unknown task
     failures, and the layered main-message / technical-detail contract.
"""
from __future__ import annotations

import errno as errno_mod
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import types
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

_LOCAL_TMP = ROOT / ".tmp"
_LOCAL_TMP.mkdir(exist_ok=True)
os.environ["TMPDIR"] = str(_LOCAL_TMP)
tempfile.tempdir = str(_LOCAL_TMP)
_HOME_BASELINE = {p.name for p in _LOCAL_TMP.glob("arca-dest-home-*")}
_HOME_DIR = tempfile.mkdtemp(prefix="arca-dest-home-", dir=_LOCAL_TMP)
os.environ["HOME"] = _HOME_DIR
os.environ["ARCA_HOME"] = os.path.join(_HOME_DIR, 'arca')

from arca import engine as eng            # noqa: E402
from arca import jobs as jobs_mod         # noqa: E402
from arca import server as srv            # noqa: E402
from arca import util                     # noqa: E402
from arca.settings import Settings        # noqa: E402

ZZ = str(ROOT / "vendor" / "7zz")
TERMINAL = ("done", "error", "cancelled")


def run7(*args, cwd=None):
    result = subprocess.run([ZZ, *args], cwd=cwd, stdin=subprocess.DEVNULL,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if result.returncode not in (0, 1):
        raise RuntimeError(result.stdout.decode("utf-8", "replace"))


class PasswordStub:
    """Records remember() calls without keeping or saving the password."""

    def __init__(self):
        self.remembered = []
        self.cleared = 0

    def defer(self, path, password, settings):
        return lambda: self.remember(path, password, opt_in=True,
                                     auth=settings.get('passwordAuth', 'off'))

    def remember(self, path, password, *, opt_in=False, auth="off"):
        self.remembered.append({"path": path, "optIn": opt_in, "auth": auth,
                                "length": len(password or "")})
        return True

    def summary(self):
        return {"count": len(self.remembered), "enabled": False}

    def clear_all(self):
        self.cleared += 1
        return True


class Client:
    def __init__(self, port, token):
        self.base = f"http://127.0.0.1:{port}/api"
        self.token = token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def call(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.base + path, data=data,
            headers={"X-Arca-Token": self.token, "Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=240) as res:
                return res.status, json.loads(res.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def wait(self, job_id, timeout=120):
        end = time.time() + timeout
        while time.time() < end:
            _status, body = self.call("/jobs")
            for job in body.get("jobs", []):
                if job["id"] == job_id and job["status"] in TERMINAL:
                    return job
            time.sleep(0.05)
        raise TimeoutError(f"job {job_id} did not finish")


def build_fixtures(root: Path):
    src = root / "src"
    src.mkdir(parents=True)
    (src / "a.txt").write_bytes(b"alpha")
    (src / "sub").mkdir()
    (src / "sub" / "b.txt").write_bytes(b"beta")
    plain = root / "plain.7z"
    run7("a", "-t7z", str(plain), "a.txt", "sub", cwd=src)

    csrc = root / "csrc"
    (csrc / "itemdir").mkdir(parents=True)
    (csrc / "item.txt").write_bytes(b"newitem")
    (csrc / "itemdir" / "child.txt").write_bytes(b"child")
    (csrc / "good.txt").write_bytes(b"good")
    conflict = root / "conflict.7z"
    run7("a", "-t7z", str(conflict), "item.txt", "itemdir", "good.txt", cwd=csrc)

    enc = root / "enc.zip"
    run7("a", "-tzip", "-psecret", "-mem=AES256", str(enc), "a.txt", cwd=src)
    return {"plain": plain, "conflict": conflict, "enc": enc}


class DestSetup(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="arca-dest-", dir=_LOCAL_TMP))
        cls.fixtures = build_fixtures(cls.tmp)
        cls.engine = eng.Engine()
        settings = Settings()
        settings.patch({"suppressSound": True})
        cls.ctx = srv.AppContext(cls.engine, settings,
                                 str(ROOT / "src" / "arca" / "web"))
        cls.passwords = PasswordStub()
        cls.ctx.saved_passwords = cls.passwords
        cls._lookup = mock.patch.object(srv.keyring, "lookup", return_value=None)
        cls._lookup.start()
        cls.server = srv.Server(cls.ctx)
        cls.server.start()
        cls.client = Client(cls.server.port, cls.ctx.token)

    @classmethod
    def tearDownClass(cls):
        cls.server.stop()
        cls._lookup.stop()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="case-", dir=self.tmp))
        self.passwords.remembered.clear()

    def extract(self, fixture, dest, **extra):
        body = {"path": str(self.fixtures[fixture]), "destDir": str(dest),
                **extra}
        return self.client.call("/extract", body)

    def job_ids(self):
        _status, body = self.client.call("/jobs")
        return {job["id"] for job in body.get("jobs", [])}

    def listing(self, root: Path):
        """Relative {path: bytes} for files, plus {path: None} for dirs."""
        root = Path(root)
        out = {}
        for base, dirs, files in os.walk(root):
            for name in dirs:
                rel = os.path.relpath(os.path.join(base, name), root)
                out[rel.replace(os.sep, "/") + "/"] = None
            for name in files:
                rel = os.path.relpath(os.path.join(base, name), root)
                out[rel.replace(os.sep, "/")] = Path(base, name).read_bytes()
        return out


class DestinationRootTests(DestSetup):
    def test_missing_root_is_created(self):
        root = self.work / "fresh-root"
        self.assertFalse(root.exists())
        status, body = self.extract("plain", root, autoFolder=False)
        self.assertEqual(status, 200, body)
        self.assertTrue(body["ok"], body)
        job = self.client.wait(body["job"]["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual(self.listing(root).get("a.txt"), b"alpha")
        self.assertEqual(self.listing(root).get("sub/b.txt"), b"beta")

    def test_existing_root_auto_folder_merge_and_rename(self):
        root = self.work / "root"
        root.mkdir()
        # 1) missing auto-folder target -> created fresh
        status, body = self.extract("plain", root, autoFolder=True)
        self.assertEqual(status, 200, body)
        self.assertEqual(Path(body["dest"]), root / "plain")
        job = self.client.wait(body["job"]["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual(self.listing(root / "plain").get("a.txt"), b"alpha")

        # 2) existing folder, no choice -> legacy 409 code=exists proposal
        before = self.job_ids()
        status, body = self.extract("plain", root, autoFolder=True)
        self.assertEqual(status, 409, body)
        self.assertEqual(body.get("code"), "exists", body)
        self.assertEqual(body.get("error"), "已存在同名文件夹")
        self.assertEqual(Path(body["dest"]), root / "plain")
        self.assertEqual(Path(body["suggestion"]), root / "plain 2")
        self.assertEqual(self.job_ids(), before, "无效请求不得入队")

        # 3) auto-rename creates a new folder, original stays intact
        (root / "plain" / "a.txt").write_bytes(b"original-a")
        status, body = self.extract("plain", root, autoFolder=True,
                                    onExists="rename")
        self.assertEqual(status, 200, body)
        self.assertEqual(Path(body["dest"]), root / "plain 2")
        job = self.client.wait(body["job"]["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual((root / "plain" / "a.txt").read_bytes(), b"original-a")
        self.assertEqual(self.listing(root / "plain 2").get("a.txt"), b"alpha")

        # 4) merge writes into the existing folder, keeping unrelated files
        (root / "plain" / "keep.txt").write_bytes(b"keep")
        status, body = self.extract("plain", root, autoFolder=True,
                                    onExists="merge", overwrite="overwrite")
        self.assertEqual(status, 200, body)
        self.assertEqual(Path(body["dest"]), root / "plain")
        job = self.client.wait(body["job"]["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual((root / "plain" / "a.txt").read_bytes(), b"alpha")
        self.assertEqual((root / "plain" / "keep.txt").read_bytes(), b"keep")
        self.assertEqual(self.listing(root / "plain").get("sub/b.txt"), b"beta")

    def test_queued_merge_is_not_mistaken_for_a_new_folder(self):
        root = self.work / "queued-root"
        root.mkdir()
        gate = threading.Event()
        entered = threading.Event()
        blocker = jobs_mod.Job("extract", "blocker",
                               destPath=str(self.work / "blocker"))
        self.ctx.manager.submit(
            blocker, lambda _job: (entered.set(), gate.wait(10)))
        self.assertTrue(entered.wait(5), "blocker job did not start")
        try:
            status1, first = self.extract("plain", root, autoFolder=True,
                                          onExists="merge")
            self.assertEqual(status1, 200, first)
            status2, second = self.extract("plain", root, autoFolder=True,
                                           onExists="merge")
            self.assertEqual(status2, 200, second)
        finally:
            gate.set()
        one = self.client.wait(first["job"]["id"])
        two = self.client.wait(second["job"]["id"])
        self.assertEqual(one["status"], "done", one.get("error"))
        self.assertEqual(two["status"], "done", two.get("error"))
        self.assertEqual(one["mode"], "fresh")
        self.assertEqual(two["mode"], "merge")
        self.assertEqual(self.listing(root / "plain").get("a.txt"), b"alpha")
        self.assertEqual(self.listing(root / "plain").get("sub/b.txt"), b"beta")

    def test_root_file_rejected_before_enqueue_and_password_not_saved(self):
        root_file = self.work / "blocked-root"
        root_file.write_bytes(b"rootfile")
        before = self.job_ids()
        for auto in (True, False):
            for on_exists in ("merge", "skip", ""):
                with self.subTest(autoFolder=auto, onExists=on_exists):
                    status, body = self.extract(
                        "enc", root_file, autoFolder=auto, onExists=on_exists,
                        password="secret", remember=True)
                    self.assertEqual(status, 409, body)
                    self.assertFalse(body.get("ok"))
                    self.assertEqual(body.get("code"), "dest_type", body)
                    self.assertEqual(body.get("error"), util.DEST_TYPE_MESSAGE)
                    self.assertEqual(body.get("target"), str(root_file))
                    self.assertTrue(body.get("suggestion"), body)
                    self.assertNotEqual(body.get("suggestion"), str(root_file))
                    self.assertTrue(body.get("recovery"))
        self.assertEqual(root_file.read_bytes(), b"rootfile")
        self.assertEqual(self.job_ids(), before, "被拒绝的合并不得创建任务")
        self.assertEqual(self.passwords.remembered, [],
                         "无效合并不得触发密码保存")

    def test_root_file_rename_uses_suggested_new_folder(self):
        root_file = self.work / "rootfile"
        root_file.write_bytes(b"rootfile")
        # autoFolder off: the suggested sibling becomes the new destination root
        status, body = self.extract("plain", root_file, autoFolder=False,
                                    onExists="rename")
        self.assertEqual(status, 200, body)
        self.assertEqual(Path(body["dest"]), self.work / "rootfile 2")
        job = self.client.wait(body["job"]["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual((root_file).read_bytes(), b"rootfile")
        self.assertEqual(self.listing(self.work / "rootfile 2").get("a.txt"),
                         b"alpha")
        # autoFolder on: unchanged file, new root gets the auto folder
        root_file2 = self.work / "rootfile-on"
        root_file2.write_bytes(b"rootfile")
        status, body = self.extract("plain", root_file2, autoFolder=True,
                                    onExists="rename")
        self.assertEqual(status, 200, body)
        self.assertEqual(Path(body["dest"]), self.work / "rootfile-on 2" / "plain")
        job = self.client.wait(body["job"]["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual(root_file2.read_bytes(), b"rootfile")

    def test_target_file_merge_rejected_rename_succeeds(self):
        root = self.work / "root"
        root.mkdir()
        blocker = root / "enc"
        blocker.write_bytes(b"blocker")
        before = self.job_ids()
        status, body = self.extract("enc", root, autoFolder=True,
                                    onExists="merge", password="secret",
                                    remember=True)
        self.assertEqual(status, 409, body)
        self.assertEqual(body.get("code"), "dest_type", body)
        self.assertEqual(body.get("error"), util.DEST_TYPE_MESSAGE)
        self.assertEqual(body.get("target"), str(blocker))
        self.assertEqual(Path(body.get("suggestion")), root / "enc 2")
        self.assertTrue(body.get("recovery"))
        self.assertEqual(self.job_ids(), before)
        self.assertEqual(self.passwords.remembered, [])
        self.assertEqual(blocker.read_bytes(), b"blocker")

        status, body = self.extract("enc", root, autoFolder=True,
                                    onExists="rename", password="secret")
        self.assertEqual(status, 200, body)
        self.assertEqual(Path(body["dest"]), root / "enc 2")
        job = self.client.wait(body["job"]["id"])
        self.assertEqual(job["status"], "done", job.get("error"))
        self.assertEqual(blocker.read_bytes(), b"blocker")
        self.assertEqual(self.listing(root / "enc 2").get("a.txt"), b"alpha")

    def test_precheck_then_target_appears_over_http(self):
        root = self.work / "race"
        root.mkdir()
        gate = threading.Event()
        started = threading.Event()

        def blocker(job):
            started.set()
            gate.wait(10)

        blocker_job = jobs_mod.Job("extract", "blocker", bucket=str(root))
        self.ctx.manager.submit(blocker_job, blocker)
        self.assertTrue(started.wait(5))
        try:
            status, body = self.extract("plain", root, autoFolder=True)
            self.assertEqual(status, 200, body)
            self.assertEqual(Path(body["dest"]), root / "plain")
            job_id = body["job"]["id"]
            # Path changes after the enqueue precheck and before the worker runs.
            target = root / "plain"
            target.mkdir()
            (target / "user.txt").write_bytes(b"user-owned")
        finally:
            gate.set()
        job = self.client.wait(job_id)
        self.assertEqual(job["status"], "error", job)
        self.assertEqual(job.get("errorCode"), "dest_changed", job)
        self.assertIn("已发生变化", job.get("error", ""))
        self.assertTrue(job.get("errorRecovery"))
        self.assertEqual((target / "user.txt").read_bytes(), b"user-owned")
        self.assertFalse((target / "a.txt").exists())

    def test_precheck_then_target_disappears_over_http(self):
        root = self.work / "race2"
        root.mkdir()
        (root / "plain").mkdir()
        (root / "plain" / "user.txt").write_bytes(b"user-owned")
        gate = threading.Event()
        started = threading.Event()

        def blocker(job):
            started.set()
            gate.wait(10)

        blocker_job = jobs_mod.Job("extract", "blocker", bucket=str(root))
        self.ctx.manager.submit(blocker_job, blocker)
        self.assertTrue(started.wait(5))
        try:
            status, body = self.extract("plain", root, autoFolder=True,
                                        onExists="merge")
            self.assertEqual(status, 200, body)
            job_id = body["job"]["id"]
            shutil.rmtree(root / "plain")
        finally:
            gate.set()
        job = self.client.wait(job_id)
        self.assertEqual(job["status"], "error", job)
        self.assertEqual(job.get("errorCode"), "dest_changed", job)
        self.assertIn("已发生变化", job.get("error", ""))
        self.assertTrue(job.get("errorRecovery"))
        self.assertFalse((root / "plain").exists(),
                         "任务不得重新创建已被移除的目标目录")

    def test_queued_directory_replacement(self):
        for variant in ('root', 'merge', 'parent'):
            with self.subTest(variant=variant):
                root = self.work / ('replace-' + variant)
                root.mkdir()
                target = root / 'plain' if variant == 'merge' else root
                target.mkdir(exist_ok=True)
                gate, started = threading.Event(), threading.Event()

                def blocker(job):
                    started.set()
                    gate.wait(10)

                self.ctx.manager.submit(jobs_mod.Job('extract', 'blocker', bucket=str(root)), blocker)
                try:
                    self.assertTrue(started.wait(5))
                    status, body = self.extract('plain', root, autoFolder=variant != 'root',
                                                onExists='merge')
                    self.assertEqual(status, 200, body)
                    target.rename(target.with_name(target.name + '-original'))
                    target.mkdir()
                    (target / 'keep').write_bytes(b'old')
                finally:
                    gate.set()
                job = self.client.wait(body['job']['id'])
                self.assertEqual(list(target.iterdir()), [target / 'keep'])
                self.assertEqual((target / 'keep').read_bytes(), b'old')
                self.assertEqual(job.get('errorCode'), 'dest_changed')

    def _task_error(self, opts):
        task = jobs_mod.make_extract_task(self.ctx.manager, opts)
        job = jobs_mod.Job("extract", "direct", destPath=opts["dest"])
        with self.assertRaises(eng.EngineError) as caught:
            task(job)
        return caught.exception

    def test_job_time_checks_cover_other_path_changes(self):
        root = self.work / "direct"
        root.mkdir()
        base = {"archive": str(self.fixtures["plain"]), "password": "",
                "overwrite": "rename", "format": "7z", "totalBytes": 0,
                "_pwSaved": False}
        # planned fresh, target became a directory
        appeared = root / "appeared"
        appeared.mkdir()
        exc = self._task_error({**base, "dest": str(appeared),
                                "_role": "target", "_planned": "fresh",
                                "_destRoot": str(root)})
        self.assertEqual(exc.code, "dest_changed")
        self.assertIn("同名文件夹", str(exc))
        self.assertEqual(exc.target, str(appeared))
        # planned merge, target vanished
        exc = self._task_error({**base, "dest": str(root / "vanished"),
                                "_role": "target", "_planned": "merge",
                                "_destRoot": str(root)})
        self.assertEqual(exc.code, "dest_changed")
        self.assertIn("已不存在", str(exc))
        # root vanished
        exc = self._task_error({**base, "dest": str(root / "no-root"),
                                "_role": "root", "_planned": "root"})
        self.assertEqual(exc.code, "dest_changed")
        self.assertEqual(exc.target, str(root / "no-root"))
        # root became a regular file
        root_file = root / "root-became-file"
        root_file.write_bytes(b"rootfile")
        exc = self._task_error({**base, "dest": str(root_file),
                                "_role": "root", "_planned": "root"})
        self.assertEqual(exc.code, "dest_type")
        self.assertEqual(str(exc), util.DEST_TYPE_MESSAGE)
        # target became a regular file
        target_file = root / "target-file"
        target_file.write_bytes(b"targetfile")
        exc = self._task_error({**base, "dest": str(target_file),
                                "_role": "target", "_planned": "fresh",
                                "_destRoot": str(root)})
        self.assertEqual(exc.code, "dest_type")
        self.assertIn("同名文件", str(exc))
        self.assertEqual(root_file.read_bytes(), b"rootfile")
        self.assertEqual(target_file.read_bytes(), b"targetfile")


class ConflictMatrixTests(DestSetup):
    def _job(self, mode, setup, dest_name="conflict"):
        root = self.work / f"{dest_name}-{mode}"
        dest = root / dest_name
        dest.mkdir(parents=True)
        setup(dest)
        status, body = self.extract("conflict", dest, autoFolder=False,
                                    overwrite=mode)
        self.assertEqual(status, 200, body)
        job = self.client.wait(body["job"]["id"])
        return dest, job

    def test_file_on_dir_rename_and_skip_and_overwrite(self):
        def setup(dest):
            (dest / "item.txt").mkdir()
            (dest / "item.txt" / "keep.txt").write_bytes(b"keep")
            (dest / "unrelated.txt").write_bytes(b"unrelated")

        # rename: existing folder + keep.txt preserved, new file renamed
        dest, job = self._job("rename", setup)
        self.assertEqual(job["status"], "done", job.get("error"))
        tree = self.listing(dest)
        self.assertEqual(tree.get("item.txt/keep.txt"), b"keep")
        self.assertEqual(tree.get("item_1.txt"), b"newitem")
        self.assertEqual(tree.get("itemdir/child.txt"), b"child")
        self.assertEqual(tree.get("good.txt"), b"good")
        self.assertEqual(tree.get("unrelated.txt"), b"unrelated")

        # skip: existing folder kept, conflicting entry skipped
        dest, job = self._job("skip", setup)
        self.assertEqual(job["status"], "done", job.get("error"))
        tree = self.listing(dest)
        self.assertEqual(tree.get("item.txt/keep.txt"), b"keep")
        self.assertNotIn("item_1.txt", tree)
        self.assertEqual(tree.get("itemdir/child.txt"), b"child")
        self.assertEqual(tree.get("good.txt"), b"good")
        self.assertEqual(tree.get("unrelated.txt"), b"unrelated")

        # overwrite: engine cannot replace the folder; explained in Chinese,
        # existing content survives, and rollback removes only this job's files
        dest, job = self._job("overwrite", setup)
        self.assertEqual(job["status"], "error", job)
        self.assertEqual(job.get("errorCode"), "type_conflict", job)
        self.assertEqual(
            job.get("error"),
            "无法解压「item.txt」：目标位置已有同名文件夹，"
            "但归档需要在这里写入普通文件。")
        self.assertNotIn("ERROR:", job["error"])
        self.assertNotIn("errno=", job["error"])
        self.assertNotIn("File exists", job["error"])
        self.assertIn("errno=66", job.get("errorDetail", ""))
        self.assertTrue(job.get("errorRecovery"))
        self.assertTrue(job.get("errorTarget"))
        tree = self.listing(dest)
        self.assertEqual(tree.get("item.txt/keep.txt"), b"keep")
        self.assertEqual(tree.get("unrelated.txt"), b"unrelated")
        self.assertNotIn("item_1.txt", tree)
        self.assertNotIn("item.txt", tree)  # still a directory, not a file
        self.assertNotIn("good.txt", tree)
        self.assertNotIn("itemdir/", tree)

    def test_dir_on_file_all_modes_explained_and_original_preserved(self):
        def setup(dest):
            (dest / "itemdir").write_bytes(b"oldfile")
            (dest / "unrelated.txt").write_bytes(b"unrelated")

        for mode in ("rename", "skip", "overwrite"):
            with self.subTest(mode=mode):
                dest, job = self._job(mode, setup)
                self.assertEqual(job["status"], "error", job)
                self.assertEqual(job.get("errorCode"), "type_conflict", job)
                self.assertEqual(
                    job.get("error"),
                    "无法创建文件夹「itemdir」：目标位置已有同名文件，"
                    "解压需要在这里创建文件夹。")
                self.assertNotIn("ERROR:", job["error"])
                self.assertNotIn("errno=", job["error"])
                self.assertNotIn("Not a directory", job["error"])
                detail = job.get("errorDetail", "")
                self.assertTrue("errno=17" in detail or "errno=20" in detail,
                                detail)
                self.assertTrue(job.get("errorRecovery"))
                self.assertEqual((dest / "itemdir").read_bytes(), b"oldfile")
                self.assertEqual((dest / "unrelated.txt").read_bytes(),
                                 b"unrelated")
                tree = self.listing(dest)
                self.assertEqual(tree, {"itemdir": b"oldfile",
                                        "unrelated.txt": b"unrelated"})
                self.assertFalse((dest / "good.txt").exists())
                self.assertFalse((dest / "item_1").exists())

    def test_generic_engine_error_is_not_blamed_on_conflict(self):
        dest = self.work / "generic"
        dest.mkdir()
        log = "ERROR: Something exploded unexpectedly"
        with mock.patch.object(self.ctx.engine, "run", return_value=(2, log)):
            status, body = self.extract("plain", dest, autoFolder=False)
            self.assertEqual(status, 200, body)
            job = self.client.wait(body["job"]["id"])
        self.assertEqual(job["status"], "error", job)
        self.assertEqual(job.get("errorCode"), "engine_error", job)
        self.assertNotIn("同名", job.get("error", ""))
        self.assertEqual(job.get("error"), "解压失败：解压引擎报告了错误。")
        self.assertIn("Something exploded", job.get("errorDetail", ""))
        self.assertTrue(job.get("errorRecovery"))
        self.assertNotIn("ERROR:", job.get("error", ""))


class FeedbackTests(DestSetup):
    def test_no_space_preflight_is_structured(self):
        dest = self.work / "space"
        dest.mkdir()
        usage = types.SimpleNamespace(total=1000, used=900, free=100)
        before = self.job_ids()
        with mock.patch.object(srv.shutil, "disk_usage", return_value=usage):
            status, body = self.extract("plain", dest, autoFolder=False)
        self.assertEqual(status, 400, body)
        self.assertFalse(body.get("ok"))
        self.assertEqual(body.get("code"), "no_space", body)
        self.assertTrue(body["error"].startswith("磁盘剩余空间不足：还需要约 "))
        self.assertIn("可用", body["error"])
        self.assertIn("释放", body.get("recovery", ""))
        self.assertTrue(body.get("target"))
        self.assertEqual(self.job_ids(), before, "空间不足预检不得创建任务")

    def test_permission_preflight_real_readonly_parent(self):
        parent = self.work / "ro-parent"
        parent.mkdir()
        mode = stat.S_IMODE(parent.stat().st_mode)
        dest = parent / "new-root"
        before = self.job_ids()
        try:
            parent.chmod(0o555)
            status, body = self.extract("plain", dest, autoFolder=False)
        finally:
            parent.chmod(mode)
        self.assertEqual(status, 400, body)
        self.assertEqual(body.get("code"), "permission", body)
        self.assertIn("权限", body.get("error", ""))
        self.assertNotIn("PermissionError", body.get("error", ""))
        self.assertNotIn("Errno", body.get("error", ""))
        self.assertIn("权限", body.get("recovery", ""))
        self.assertEqual(body.get("target"), str(dest))
        self.assertEqual(self.job_ids(), before)

    def _fake_run_case(self, log, dest_name):
        dest = self.work / dest_name
        dest.mkdir()
        with mock.patch.object(self.ctx.engine, "run", return_value=(2, log)):
            status, body = self.extract("plain", dest, autoFolder=False)
            self.assertEqual(status, 200, body)
            job = self.client.wait(body["job"]["id"])
        self.assertEqual(job["status"], "error", job)
        return dest, job

    def test_readonly_target_real_engine(self):
        if os.geteuid() == 0:
            self.skipTest("root bypasses directory permissions")
        dest = self.work / "ro-target"
        dest.mkdir()
        mode = stat.S_IMODE(dest.stat().st_mode)
        try:
            dest.chmod(0o555)
            probe = dest / ".probe"
            try:
                probe.write_bytes(b"x")
            except OSError:
                pass
            else:
                probe.unlink()
                self.skipTest("filesystem does not enforce read-only directories")
            status, body = self.extract("plain", dest, autoFolder=False)
            if status != 200:
                # Some platforms refuse earlier; either layer must be clear.
                self.assertEqual(body.get("code"), "permission", body)
                self.assertIn("权限", body.get("error", ""))
                self.assertNotIn("Errno", body.get("error", ""))
                return
            job = self.client.wait(body["job"]["id"])
        finally:
            dest.chmod(mode)
        self.assertEqual(job["status"], "error", job)
        self.assertEqual(job.get("errorCode"), "permission", job)
        self.assertIn("权限", job.get("error", ""))
        for word in ("Permission denied", "errno=", "Errno"):
            self.assertNotIn(word, job.get("error", ""), job["error"])
        self.assertIn("errno=13", job.get("errorDetail", ""))
        self.assertTrue(job.get("errorRecovery"))
        self.assertEqual(list(dest.iterdir()), [])

    def test_engine_errno_failures_are_structured(self):
        raw_words = ("ERROR:", "errno=", "Permission denied", "No space left",
                     "Read-only file system", "No such file or directory")
        cases = [
            ("no_space", "No space left on device", 28, "no_space",
             "磁盘空间不足", "释放"),
            ("permission", "Permission denied", 13, "permission",
             "权限", "权限"),
            ("read_only", "Read-only file system", 30, "read_only",
             "只读", "可写"),
            ("path_missing", "No such file or directory", 2, "path_missing",
             "已不存在", "确认来源和目标位置"),
        ]
        for name, reason, eno, code, main, recovery in cases:
            with self.subTest(code=name):
                dest = self.work / f"errno-{name}"
                log = (f"ERROR: Cannot open output file : errno={eno} : {reason} : "
                       f"{dest / 'a.txt'}")
                dest.mkdir()
                with mock.patch.object(self.ctx.engine, "run", return_value=(2, log)):
                    status, body = self.extract("plain", dest, autoFolder=False)
                    self.assertEqual(status, 200, body)
                    job = self.client.wait(body["job"]["id"])
                self.assertEqual(job["status"], "error", job)
                self.assertEqual(job.get("errorCode"), code, job)
                self.assertIn(main, job.get("error", ""))
                self.assertTrue(job.get("errorRecovery"))
                self.assertIn(recovery, job.get("errorRecovery", ""))
                for word in raw_words:
                    self.assertNotIn(word, job.get("error", ""), job["error"])
                self.assertIn(f"errno={eno}", job.get("errorDetail", ""))
                self.assertTrue(job.get("errorTarget"), job)

    def test_cancelled_and_unknown_task_failures(self):
        gate = threading.Event()

        def wait_task(job):
            gate.wait(5)
            raise RuntimeError("内部错误")

        job = jobs_mod.Job("extract", "boom", bucket=str(self.work / "b"))
        self.ctx.manager.submit(job, wait_task)
        gate.set()
        failed = self.client.wait(job.id)
        self.assertEqual(failed["status"], "error", failed)
        self.assertEqual(failed.get("error"), "内部错误")
        self.assertEqual(failed.get("errorCode"), "task_failed")
        self.assertTrue(failed.get("errorRecovery"))

        def boom(job):
            raise RuntimeError("boom")

        job2 = jobs_mod.Job("extract", "boom2", bucket=str(self.work / "c"))
        self.ctx.manager.submit(job2, boom)
        failed2 = self.client.wait(job2.id)
        self.assertEqual(failed2["status"], "error", failed2)
        self.assertEqual(failed2.get("error"), "任务失败，未能确定具体原因。")
        self.assertEqual(failed2.get("errorCode"), "task_failed")
        self.assertEqual(failed2.get("errorDetail"), "RuntimeError: boom")
        self.assertTrue(failed2.get("errorRecovery"))

        # unknown engine exit code 2 with empty log
        dest = self.work / "unknown"
        dest.mkdir()
        with mock.patch.object(self.ctx.engine, "run", return_value=(2, "")):
            status, body = self.extract("plain", dest, autoFolder=False)
            self.assertEqual(status, 200, body)
            job3 = self.client.wait(body["job"]["id"])
        self.assertEqual(job3["status"], "error", job3)
        self.assertEqual(job3.get("error"), "任务失败，未能确定具体原因。")
        self.assertEqual(job3.get("errorCode"), "task_failed")
        self.assertTrue(job3.get("errorRecovery"))

    def test_cancelled_extract_job_reports_partial_write_fields(self):
        started = threading.Event()
        dest = self.work / "cancel-out"
        dest.mkdir()

        plain_path = str(self.fixtures["plain"])

        class SlowEngine:
            def resolve(self, path):
                return plain_path

            def precheck_extract(self, path, password="", saved=False):
                return None

            def build_extract_cmd(self, opts):
                return ["slow", opts["dest"]]

            def run(self, cmd, cwd=None, on_progress=None, cancel=None,
                    total_bytes=0):
                dest.mkdir(parents=True, exist_ok=True)
                (dest / "partial.txt").write_bytes(b"half")
                started.set()
                if cancel is not None:
                    cancel.wait(10)
                return 1, "cancelled"

        settings = Settings()
        settings.patch({"suppressSound": True})
        manager = jobs_mod.JobManager(SlowEngine(), settings)
        job = jobs_mod.Job("extract", "cancel", destPath=str(dest))
        manager.submit(job, jobs_mod.make_extract_task(manager, {
            "archive": str(self.fixtures["plain"]), "dest": str(dest),
            "format": "7z", "totalBytes": 1, "password": "",
            "_pwSaved": False, "overwrite": "rename"}))
        if not started.wait(5):
            self.fail("job did not start: %r" % (job.to_dict(),))
        manager.cancel(job.id)
        deadline = time.time() + 10
        while time.time() < deadline:
            if job.to_dict()["status"] in TERMINAL:
                break
            time.sleep(0.05)
        data = job.to_dict()
        self.assertEqual(data["status"], "cancelled", data)
        self.assertEqual(data.get("errorCode"), "cancelled")
        self.assertEqual(data.get("error"), "已取消")
        self.assertEqual(data.get("errorRecovery"), "")
        self.assertFalse((dest / "partial.txt").exists())

    def test_generic_server_exception_is_structured(self):
        with mock.patch.object(self.ctx.engine, "resolve",
                               side_effect=RuntimeError("boom")):
            status, body = self.extract("plain", self.work / "x")
        self.assertEqual(status, 500, body)
        self.assertFalse(body.get("ok"))
        self.assertEqual(body.get("code"), "task_failed", body)
        self.assertIn("操作失败", body.get("error", ""))
        self.assertNotIn("boom", body.get("error", ""))
        self.assertIn("RuntimeError: boom", body.get("detail", ""))
        self.assertTrue(body.get("recovery"))

    def test_util_error_mapping_units(self):
        self.assertIn("磁盘空间不足",
                      util.friendly_error(OSError(errno_mod.ENOSPC, "no space")))
        self.assertIn("只读",
                      util.friendly_error(OSError(errno_mod.EROFS, "ro")))
        self.assertIn("权限", util.friendly_error(PermissionError(13, "denied")))
        self.assertIn("找不到文件",
                      util.friendly_error(FileNotFoundError(2, "missing")))
        self.assertIn("同名文件",
                      util.friendly_error(FileExistsError(17, "exists")))
        self.assertEqual(util.error_code(OSError(errno_mod.EROFS, "ro")),
                         "read_only")
        self.assertEqual(util.error_code(OSError(errno_mod.ENOSPC, "full")),
                         "no_space")
        info = util.os_error_info(OSError(errno_mod.EROFS, "ro"),
                                  target="/tmp/x", creating=False)
        self.assertEqual(info["code"], "read_only")
        self.assertIn("只读", info["message"])
        self.assertIn("可写", info["recovery"])
        info = util.os_error_info(PermissionError(13, "denied"),
                                  target="/tmp/x", creating=True)
        self.assertEqual(info["code"], "permission")
        self.assertIn("创建解压目录", info["message"])
        self.assertEqual(util.path_kind(str(self.work)), "dir")
        f = self.work / "plain-file"
        f.write_bytes(b"x")
        self.assertEqual(util.path_kind(str(f)), "file")
        self.assertEqual(util.path_kind(str(self.work / "nope")), "missing")
        self.assertEqual(util.recovery_for("path_missing").count("确认来源和目标位置"), 1)


def tearDownModule():
    shutil.rmtree(_HOME_DIR, ignore_errors=True)
    leftover = {p.name for p in _LOCAL_TMP.glob("arca-dest-home-*")} - _HOME_BASELINE
    if leftover:
        raise AssertionError(f"temporary HOME leaked: {sorted(leftover)}")


if __name__ == "__main__":
    unittest.main(verbosity=2)
