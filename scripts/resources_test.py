import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "src"))

_TEST_HOME = tempfile.TemporaryDirectory(prefix="arca-resources-home-")
_ENV = patch.dict(os.environ, {"HOME": _TEST_HOME.name, "ARCA_HOME": _TEST_HOME.name})
_ENV.start()

from arca import resources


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


if __name__ == "__main__":
    unittest.main()
