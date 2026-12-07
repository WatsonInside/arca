import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "src"))

_TEST_HOME = tempfile.TemporaryDirectory(prefix="arca-resources-home-")
_ENV = patch.dict(os.environ, {"HOME": _TEST_HOME.name, "ARCA_HOME": _TEST_HOME.name})
_ENV.start()

from arca import engine, jobs, resources, server, zst
from arca.settings import Settings


def tearDownModule():
    _ENV.stop()
    _TEST_HOME.cleanup()


class ResolveThreadsTests(unittest.TestCase):
    def test_auto_ten_cores_reserves_two_and_caps_at_eight(self):
        self.assertEqual(resources.resolve_threads(0, lambda: 10), {
            "requestedThreads": 0, "resolvedThreads": 8, "threadPolicy": "auto-v1"})

    def test_auto_four_cores_reserves_one(self):
        self.assertEqual(resources.resolve_threads(0, lambda: 4)["resolvedThreads"], 3)

    def test_auto_one_core_still_runs(self):
        self.assertEqual(resources.resolve_threads(0, lambda: 1)["resolvedThreads"], 1)

    def test_manual_value_is_never_clamped(self):
        self.assertEqual(resources.resolve_threads(64, lambda: 10), {
            "requestedThreads": 64, "resolvedThreads": 64, "threadPolicy": "manual-v1"})

    def test_unknown_cpu_count_falls_back_to_two(self):
        self.assertEqual(resources.resolve_threads(0, lambda: None), {
            "requestedThreads": 0, "resolvedThreads": 2,
            "threadPolicy": "auto-fallback-v1"})

    def test_cpu_detection_exception_falls_back_to_two(self):
        def broken():
            raise OSError("simulated")
        self.assertEqual(resources.resolve_threads(0, broken)["resolvedThreads"], 2)

    def test_negative_and_non_integer_are_rejected(self):
        with self.assertRaises(ValueError):
            resources.resolve_threads(-1, lambda: 10)
        with self.assertRaises(ValueError):
            resources.resolve_threads("1.5", lambda: 10)


class CompressionCommandTests(unittest.TestCase):
    def test_seven_z_and_rar_commands_include_explicit_threads(self):
        builder = SimpleNamespace(zz="7zz", rar="rar")
        opts = {"format": "7z", "level": 3, "threads": 3,
                "output": "out.7z", "relative": ["input.txt"]}
        seven_z_command = engine.Engine.build_add_cmd(builder, opts, "")
        self.assertIn("-mmt=3", seven_z_command)
        opts = dict(opts, format="rar", output="out.rar")
        rar_command = engine.Engine.build_add_cmd(builder, opts, "")
        self.assertIn("-mt3", rar_command)

    def test_zstd_level_resolution_has_one_contract(self):
        self.assertEqual(zst.resolve_level(4), 19)
        self.assertEqual(zst.resolve_level(5), 19)
        self.assertEqual(zst.resolve_level(6), 6)
        self.assertEqual(zst.resolve_level(18), 18)
        self.assertEqual(zst.resolve_level(19), 19)

    def test_zstd_commands_use_resolved_level_and_threads(self):
        self.assertEqual(zst.build_compress_cmd("zstd", 4, 3), [
            "zstd", "-q", "-19", "--check", "-T3"])
        self.assertEqual(zst.build_compress_cmd("zstd", 5, 8), [
            "zstd", "-q", "-19", "--check", "-T8"])
        self.assertEqual(zst.build_compress_cmd("zstd", 6, 8), [
            "zstd", "-q", "-6", "--check", "-T8"])

    def test_worker_resolves_only_its_opts_copy_and_preserves_request(self):
        class EngineReached(Exception):
            pass

        with tempfile.TemporaryDirectory(prefix="arca-worker-") as tmp:
            source = Path(tmp) / "input.txt"
            source.write_text("fixture", encoding="utf-8")
            captured = {}

            def build_add_cmd(opts, _base):
                captured.update(opts)
                return []

            def run(*_args, **_kwargs):
                raise EngineReached()

            mgr = SimpleNamespace(engine=SimpleNamespace(
                build_add_cmd=build_add_cmd, run=run))
            opts = {"inputs": [str(source)], "format": "7z",
                    "output": str(Path(tmp) / "out.7z"), "threads": 0}
            original = dict(opts)
            job = jobs.Job("compress", "worker fixture", request={"threads": 0})
            with patch.object(resources.os, "cpu_count", return_value=10):
                with self.assertRaises(EngineReached):
                    jobs.make_compress_task(mgr, opts)(job)

            self.assertEqual(captured["threads"], 8)
            self.assertEqual(opts, original)
            self.assertEqual(job.request, {"threads": 0})
            self.assertEqual(job.result, {
                "requestedThreads": 0, "resolvedThreads": 8,
                "threadPolicy": "auto-v1"})

    def test_server_rejects_negative_threads_before_creating_job(self):
        with tempfile.TemporaryDirectory(prefix="arca-negative-") as tmp:
            source = Path(tmp) / "input.txt"
            source.write_text("fixture", encoding="utf-8")
            manager = Mock(_cv=server.threading.Condition(), _targets={})
            handler = object.__new__(server.Handler)
            handler.ctx = SimpleNamespace(
                engine=SimpleNamespace(rar=True, zstd=True, par2=True,
                                       resolve=lambda path: path, parts=lambda path: []),
                manager=manager)
            handler._err = lambda message: {"ok": False, "error": message}
            handler._json = lambda payload: payload
            result = handler._compress({
                "inputs": [str(source)], "format": "7z", "destDir": tmp,
                "name": "negative", "threads": -1})
            self.assertEqual(result, {"ok": False, "error": "线程数不能为负数"})
            manager.submit.assert_not_called()


class HeavyCompressionTests(unittest.TestCase):
    def test_only_actual_maximum_engine_levels_are_heavy(self):
        cases = [
            ({"format": "7z", "level": 5}, True),
            ({"format": "7z", "level": 4}, False),
            ({"format": "zip", "level": 5}, True),
            ({"format": "rar", "level": 5}, True),
            ({"format": "tar.zst", "level": 4}, True),
            ({"format": "tar.zst", "level": 5}, True),
            ({"format": "tar.zst", "level": 3}, False),
            ({"format": "tar.zst", "level": 6}, False),
            ({"format": "tar.zst", "level": 18}, False),
            ({"format": "tar.zst", "level": 19}, True),
            ({}, False),
            ({"format": "unknown", "level": 5}, False),
            ({"format": 7, "level": 5}, False),
            ({"format": "tar.zst", "level": "bad"}, False),
            ({"format": "tar.zst", "level": None}, False),
            ({"format": "7z", "level": float("inf")}, False),
            ({"format": "7z", "level": float("-inf")}, False),
            ({"format": "7z", "level": float("nan")}, False),
            ({"format": "tar.zst", "level": float("inf")}, False),
            ({"format": "tar.zst", "level": float("-inf")}, False),
            ({"format": "tar.zst", "level": float("nan")}, False),
        ]
        for opts, expected in cases:
            with self.subTest(opts=opts):
                self.assertEqual(jobs.is_heavy_compress(opts), expected)

    def test_job_heavy_is_internal_and_defaults_false(self):
        plain = jobs.Job("compress", "plain")
        heavy = jobs.Job("compress", "heavy", heavy=True)
        self.assertFalse(plain.heavy)
        self.assertTrue(heavy.heavy)
        self.assertNotIn("heavy", plain.to_dict())
        self.assertNotIn("heavy", heavy.to_dict())

    def test_server_marks_normalized_compression_job_heavy(self):
        with tempfile.TemporaryDirectory(prefix="arca-heavy-server-") as tmp:
            source = Path(tmp) / "input.txt"
            source.write_text("fixture", encoding="utf-8")
            manager = Mock(_cv=server.threading.Condition(), _targets={})
            handler = object.__new__(server.Handler)
            handler.ctx = SimpleNamespace(
                engine=SimpleNamespace(rar=True, zstd=True, par2=True,
                                       resolve=lambda path: path, parts=lambda path: []),
                manager=manager)
            handler._err = lambda message: {"ok": False, "error": message}
            handler._json = lambda payload: payload
            result = handler._compress({
                "inputs": [str(source)], "format": "7z", "destDir": tmp,
                "name": "heavy", "level": 5})
            self.assertTrue(result["ok"])
            job = manager.submit.call_args.args[0]
            self.assertTrue(job.heavy)
            self.assertNotIn("heavy", result["job"])


class CompressionResultTests(unittest.TestCase):
    def test_finish_compress_preserves_resolution_and_does_not_persist_it(self):
        with tempfile.TemporaryDirectory(prefix="arca-result-") as tmp:
            archive = Path(tmp) / "archive.7z"
            archive.write_bytes(b"archive")
            settings = Settings()
            settings_path = Path(settings._path)
            settings_path.parent.mkdir(parents=True, exist_ok=True)
            settings_path.write_text(json.dumps(settings.all()), encoding="utf-8")

            job = jobs.Job("compress", "result fixture")
            job.result = resources.resolve_threads(0, lambda: 10)
            mgr = SimpleNamespace(engine=SimpleNamespace(par2=None))
            jobs._finish_compress(
                job, mgr, {"par2Percent": 0}, 11, [str(archive)], str(archive), "")

            self.assertEqual(job.result["archive"], str(archive))
            self.assertEqual(job.result["size"], 7)
            self.assertEqual(job.result["total"], 11)
            self.assertEqual(job.result["requestedThreads"], 0)
            self.assertEqual(job.result["resolvedThreads"], 8)
            self.assertEqual(job.result["threadPolicy"], "auto-v1")

            raw = json.loads(settings_path.read_text(encoding="utf-8"))
            self.assertEqual(raw["threads"], 0)
            self.assertNotIn("resolvedThreads", raw)
            self.assertNotIn("threadPolicy", raw)


if __name__ == "__main__":
    unittest.main()
