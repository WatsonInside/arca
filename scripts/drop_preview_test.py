"""Phase 2.1 drop preview / dispatch regression tests.

Runs the node harness against the real ``app.js`` drag section: the original
24-combination dispatch matrix, preview wording (archive / non-archive /
unknown paths / count-only), multi-archive confirmation, native-vs-DOM ordering
and the 800 ms de-dup window.  Source-level assertions pin the native bridge
payload and that the preview never claims a recognised archive by default.
"""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "src/arca/web/app.js"
APP_PY = ROOT / "src/arca/app.py"
SCRIPT = ROOT / "scripts/drop_preview_test.mjs"

EXPECTED_CASES = [
    "dispatch-24-combinations",
    "preview-extract-archive",
    "preview-extract-non-archive",
    "preview-extract-count-only",
    "preview-compress-and-queue",
    "preview-multiple-archives-confirm",
    "batch-finder-cancel-and-single",
    "batch-confirm-before-submission-and-no-overlap",
    "batch-finder-shared-destination-partial-error",
    "preview-count-only-then-drop",
    "preview-dom-fallback-count",
    "drag-leave-hides-overlay",
    "dedup-window-800ms",
    "dom-drop-without-paths-toasts",
]


class DropPreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        result = subprocess.run(
            ["node", str(SCRIPT)], cwd=ROOT, text=True,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        cls.code = result.returncode
        cls.out = result.stdout
        cls.app_js = APP_JS.read_text(encoding="utf-8")
        cls.app_py = APP_PY.read_text(encoding="utf-8")

    def test_node_harness_exits_zero(self):
        self.assertEqual(self.code, 0, self.out)
        self.assertIn(f"{len(EXPECTED_CASES)} passed, 0 failed", self.out)

    def test_dispatch_matrix_24_of_24(self):
        self.assertIn("dispatch matrix: 24/24 combinations", self.out)
        self.assertIn("PASS dispatch-24-combinations", self.out)

    def test_all_drop_cases_pass(self):
        passed = [line[5:].strip() for line in self.out.splitlines()
                  if line.startswith("PASS ")]
        self.assertEqual(passed, EXPECTED_CASES)

    def test_extract_preview_matches_available_information(self):
        start = self.app_js.index("const known = Array.isArray(paths)")
        end = self.app_js.index("const hide = () =>", start)
        body = self.app_js[start:end]
        self.assertIn("松手打开所选项目", body)
        self.assertIn("const archives = archiveSelection(known);", body)
        self.assertIn("松手确认批量解压", body)
        self.assertIn("松手打开压缩包", body)
        self.assertIn("松手打开文件", body)
        self.assertNotIn("松手打开压缩包", body.split("if (!known)")[1].split("const arch")[0])

    def test_preview_still_receives_native_paths(self):
        self.assertIn("window.__arcaDragEnter(%s, %s)", self.app_py)
        self.assertIn("window.__arcaDragEnter = (n, paths) =>", self.app_js)
        self.assertIn("show(Number(n) || 0, Array.isArray(paths) ? paths : null);",
                      self.app_js)
        self.assertIn("const r = await native('dragPaths', {});", self.app_js)

    def test_batch_dispatch_and_dedup_window(self):
        ingest = self.app_js[self.app_js.index("async function ingest(paths) {"):]
        self.assertIn("key === lastIngest.key && now - lastIngest.at < 800", ingest)
        self.assertIn("if (archives.length > 1) return startBatch(archives, paths.length);", ingest)
        self.assertIn("return loadArchive(archives[0] || paths[0]);", ingest)
        self.assertIn("if (state.view === 'queue') setView('compress');", ingest)
        self.assertIn("return addToCompress(paths);", ingest)
        self.assertNotIn("addToCompress(paths.filter", ingest)

    def test_compress_and_queue_preview_keeps_group_wording(self):
        self.assertIn("松手加入压缩列表", self.app_js)
        self.assertIn("`${n} 项将加入压缩列表`", self.app_js)
        self.assertIn("'文件和文件夹将加入压缩列表'", self.app_js)


if __name__ == "__main__":
    unittest.main(verbosity=2)
