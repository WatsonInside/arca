"""Phase 2.1 feedback UI regression tests (node + source contract checks).

The JavaScript side is exercised against the real ``src/arca/web/app.js``
(``scripts/extract_feedback_ui_test.mjs``): structured job error layering,
legacy recovery strings, cancel partial-write hint, askRecovery actions and
the askChoice modal (Esc cancels, focus returns).  Source-level assertions pin
the submit/queue wiring that the sliced harness cannot reach directly.
"""
from __future__ import annotations

import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP_JS = ROOT / "src/arca/web/app.js"
APP_PY = ROOT / "src/arca/app.py"
SCRIPT = ROOT / "scripts/extract_feedback_ui_test.mjs"

EXPECTED_CASES = [
    "jobSub-structured-dest-changed",
    "jobSub-structured-conflict-layering",
    "jobSub-legacy-recovery-fallback",
    "jobSub-cancelled-partial-hint",
    "askRecovery-dest-type-actions",
    "askRecovery-other-codes-and-guards",
    "askChoice-escape-and-focus-return",
    "askRecovery-modal-escape-and-rename",
    "extract-conflict-bound-to-request",
    "queue-error-announces-once",
    "submitted-task-stays-until-navigation",
    "extract-test-and-par2-do-not-steal-view",
    "late-poll-does-not-regress-task-status",
]


class FeedbackUiTests(unittest.TestCase):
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

    def test_all_feedback_cases_pass(self):
        passed = [line[5:].strip() for line in self.out.splitlines()
                  if line.startswith("PASS ")]
        self.assertEqual(passed, EXPECTED_CASES)

    def test_submit_extract_routes_conflicts_to_recovery_modal(self):
        start = self.app_js.index("async function submitExtract(onExists)")
        end = self.app_js.index("function askExists(data, current)", start)
        body = self.app_js[start:end]
        self.assertIn("if (data.code === 'exists') {", body)
        self.assertIn("askExists(data, current);", body)
        self.assertIn("if (askRecovery(data, current)) return;", body)
        self.assertIn("toast(err.message, 'err');", body)
        self.assertNotIn("startExtract('merge')", body)

    def test_ask_recovery_never_offers_merge(self):
        start = self.app_js.index("function askRecovery(data, current) {")
        end = self.app_js.index("function testArchive()", start)
        body = self.app_js[start:end]
        self.assertIn("另建名称", body)
        self.assertIn("更换位置", body)
        self.assertNotIn("合并", body)
        self.assertNotIn("'merge'", body)
        self.assertIn("'目标位置已有同名文件'", body)
        self.assertIn("'目标位置已发生变化'", body)
        self.assertIn("const known = ['dest_type', 'dest_changed', 'permission', 'read_only',",
                      body)
        self.assertIn("if (!code || code === 'exists') return false;", body)

    def test_queue_error_is_not_repeated_via_toast(self):
        self.assertIn("PASS queue-error-announces-once", self.out)
        self.assertIn("native('attention');", self.app_js)
        start = self.app_js.index("async function pollJobs()")
        end = self.app_js.index("state.pollBooted = true;", start)
        body = self.app_js[start:end]
        self.assertEqual(body.count("toast(j.error || '任务失败', 'err', null, j.id)"), 1)

    def test_job_card_separates_chinese_main_and_technical_detail(self):
        start = self.app_js.index("if (job.status === 'error') {")
        end = self.app_js.index('return `<span style="color:var(--err)">', start)
        body = self.app_js[start:end]
        self.assertIn("job.errorRecovery", body)
        self.assertIn("job.errorDetail", body)
        self.assertIn("技术详情", body)
        self.assertIn("job.errorTarget", body)
        self.assertIn('class="job-err"', body)
        self.assertIn("已取消，部分文件可能已写入，请检查目标目录", self.app_js)

    def test_native_drag_enter_sends_paths_for_preview(self):
        self.assertIn("window.__arcaDragEnter(%s, %s)", self.app_py)
        self.assertIn("json.dumps(paths, ensure_ascii=False)", self.app_py)
        self.assertIn("__arcaDragEnter = (n, paths) =>", self.app_js)
        self.assertIn("Array.isArray(paths) ? paths : null", self.app_js)


if __name__ == "__main__":
    unittest.main(verbosity=2)
