from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "scripts"))

import adaptive_benchmark as bench


class AdaptiveBenchmarkTests(unittest.TestCase):
    def test_percentile_uses_linear_interpolation(self):
        self.assertEqual(bench.percentile([1, 2, 3, 4], 50), 2.5)
        self.assertEqual(bench.percentile([1, 2, 3, 4], 95), 3.85)
        self.assertIsNone(bench.percentile([], 95))

    def test_source_tree_hash_is_deterministic_and_content_sensitive(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            for root in (Path(a), Path(b)):
                (root / "sub").mkdir()
                (root / "sub/z.py").write_text("z = 1\n")
                (root / "a.py").write_text("a = 1\n")
            self.assertEqual(bench.source_tree_hash(Path(a)), bench.source_tree_hash(Path(b)))
            (Path(b) / "a.py").write_text("a = 2\n")
            self.assertNotEqual(bench.source_tree_hash(Path(a)), bench.source_tree_hash(Path(b)))

    def test_corpus_is_reproducible(self):
        with tempfile.TemporaryDirectory() as a, tempfile.TemporaryDirectory() as b:
            ma = bench.make_corpus(Path(a), total_mib=1)
            mb = bench.make_corpus(Path(b), total_mib=1)
            self.assertEqual(ma["files"], mb["files"])
            self.assertEqual(ma["totalBytes"], mb["totalBytes"])
            self.assertEqual(ma["sha256"], mb["sha256"])
            self.assertGreater(ma["compressibleBytes"], 0)
            self.assertGreater(ma["randomBytes"], 0)

    def test_pid_cpu_sampling_measures_known_busy_child(self):
        code = "import time; end=time.monotonic()+0.6; x=0\nwhile time.monotonic()<end: x+=1"
        proc = subprocess.Popen([sys.executable, "-c", code])
        samples = []
        try:
            while proc.poll() is None:
                sample = bench.sample_pid(proc.pid)
                if sample is not None:
                    samples.append(sample)
                time.sleep(0.05)
            proc.wait(timeout=5)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        self.assertGreaterEqual(len(samples), 2)
        delta = samples[-1]["cpuSeconds"] - samples[0]["cpuSeconds"]
        self.assertGreater(delta, 0.2, samples)
        self.assertGreater(samples[-1]["rssBytes"], 0)

    def test_completion_summary_never_hides_skips(self):
        summary = bench.completion_summary([{"status": "done"}, {"status": "skipped", "error": "disk"}])
        self.assertFalse(summary["complete"])
        self.assertEqual(summary["skipped"], 1)
        self.assertIn("disk", summary["errors"])

    def test_completion_summary_keeps_failures_and_rejects_empty_input(self):
        summary = bench.completion_summary([{"status": "done"}, {"status": "error", "error": "bad archive"}])
        self.assertFalse(summary["complete"])
        self.assertEqual(summary["failed"], 1)
        self.assertIn("bad archive", summary["errors"])
        self.assertFalse(bench.completion_summary([])["complete"])

    def test_mode_cannot_be_before_and_after_in_one_invocation(self):
        with self.assertRaises(ValueError):
            bench.parse_args(["--mode", "before", "--mode", "after", "--json", "result.json"])

    def test_argv_redaction_preserves_thread_evidence(self):
        argv = bench.sanitized_argv([
            "/private/test/7zz", "a", "-mmt=4", "-mx=9", "-psecret",
            "/private/test/output.7z", "--", "input.bin",
        ])
        self.assertIn("-mmt=4", argv)
        self.assertIn("-mx=9", argv)
        self.assertNotIn("secret", " ".join(argv))
        self.assertNotIn("/private/test", " ".join(argv))

    def test_heartbeat_attributes_short_jobs_by_sample_wall_time(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "heartbeat.jsonl"
            path.write_text(
                '{"wallTime": 1000.02, "monotonicTime": 1000.02, '
                '"intervalsMs": [50, 51], "intervalWallTimes": [1000.01, 1000.06], '
                '"visible": true, "keyWindow": true}\n', encoding="utf-8")
            summary = bench.heartbeat_summary(path, 1000.0, 1000.04)
        self.assertTrue(summary["available"])
        self.assertEqual(summary["eligibleIntervals"], 1)

    def test_heartbeat_summary_waits_for_pending_short_job_batch(self):
        import threading
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "heartbeat.jsonl"
            path.write_text("", encoding="utf-8")

            def publish():
                time.sleep(0.15)
                path.write_text(
                    '{"wallTime": 1000.02, "monotonicTime": 234000.02, '
                    '"intervalsMs": [50], "intervalWallTimes": [1000.01], '
                    '"visible": true, "keyWindow": true}\n', encoding="utf-8")

            writer = threading.Thread(target=publish)
            writer.start()
            summary = bench.heartbeat_summary(path, 1000.0, 1000.04)
            writer.join(timeout=2)
        self.assertTrue(summary["available"])
        self.assertEqual(summary["eligibleIntervals"], 1)

    def test_cancellation_preserves_output_cleanup_evidence_as_warning(self):
        import inspect
        source = inspect.getsource(bench.execute_scenario)
        self.assertIn("outputCleanupComplete", source)
        self.assertIn("cancelled output remained", source)
        self.assertNotIn('raise RuntimeError("cancelled archive output still exists")', source)

    def test_heartbeat_never_waits_for_webkit_callbacks_on_main_thread(self):
        source = (ROOT / "src/arca/app.py").read_text(encoding="utf-8")
        heartbeat = source.split("class _AdaptiveHeartbeat", 1)[1].split(
            "\nclass FakeDraggingInfo", 1)[0]
        self.assertIn("ctx.ui_ready.wait", heartbeat)
        self.assertNotIn("_js_value(", heartbeat)
        self.assertNotIn("_js_value_detail", heartbeat)
        self.assertIn("accept_page_samples", source)


if __name__ == "__main__":
    unittest.main(verbosity=2)
