"""Contract tests for the reproducible UI benchmark (Task 6 Step 1).

These tests cover only what is verifiable without the new full-directory UI:
argument parsing, fixture generation and the result contract. They must fail
against the pre-Task-6 ``benchmark_ui.py`` (no ``--entries``, no group/needle
fixture, no four-case result) and pass after Step 2.

The real browser measurement is NOT exercised here; it needs the windowed
rendering and search UI from Tasks 1-5.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "scripts"))
sys.path.insert(0, os.path.join(ROOT, "src"))

import benchmark_ui  # noqa: E402


NEEDLE = "group-099/deep/needle-last.txt"
ALLOWED = (1000, 50000, 100000)
# `#x-filter-count` renders "匹配 N 项 · 已选 M 项 · 筛选外仍选 H 项".
FILTER_COUNT = "匹配 1 项 · 已选 0 项 · 筛选外仍选 0 项"


def _executable_js(js):
    """Drop whole-line // comments so prose cannot trip a guard.

    Only lines whose trimmed form starts with // are dropped; inline
    occurrences such as 'file://' stay intact.
    """
    return "\n".join(line for line in js.splitlines()
                     if not line.strip().startswith("//"))


def _js_block(code, marker, terminator):
    """Return the source slice from ``marker`` up to ``terminator``."""
    start = code.find(marker)
    if start < 0:
        return ""
    end = code.find(terminator, start)
    return code[start:end + len(terminator)] if end > start else code[start:]


class ArgParsingTests(unittest.TestCase):
    def test_allowed_entry_counts_are_accepted(self):
        for n in ALLOWED:
            with self.subTest(entries=n):
                self.assertEqual(benchmark_ui.parse_entries(["--entries", str(n)]), n)

    def test_illegal_entry_counts_exit_2(self):
        for bad in ("999", "0", "-1", "100001", "abc", "1000.5"):
            with self.subTest(entries=bad):
                with self.assertRaises(SystemExit) as ctx:
                    benchmark_ui.parse_entries(["--entries", bad])
                self.assertEqual(ctx.exception.code, 2)

    def test_missing_entries_uses_the_documented_default(self):
        self.assertEqual(benchmark_ui.parse_entries([]), 1000)


class FixtureTests(unittest.TestCase):
    def _names(self, n):
        with tempfile.TemporaryDirectory(prefix="arca-bench-fixture-") as tmp:
            path = Path(tmp) / f"entries-{n}.zip"
            made = benchmark_ui.make_archive(path, n)
            with zipfile.ZipFile(path) as zf:
                names = zf.namelist()
                infos = zf.infolist()
            return made, names, infos

    def test_each_allowed_size_writes_n_plus_one_entries(self):
        for n in ALLOWED:
            with self.subTest(entries=n):
                made, names, _ = self._names(n)
                self.assertEqual(len(names), n + 1)
                self.assertEqual(made, n + 1)

    def test_last_entry_is_always_the_fixed_needle(self):
        for n in ALLOWED:
            with self.subTest(entries=n):
                _, names, _ = self._names(n)
                self.assertEqual(names[-1], NEEDLE)
                self.assertEqual(names.count(NEEDLE), 1)

    def test_regular_entries_follow_the_group_path_pattern(self):
        _, names, _ = self._names(1000)
        regular = names[:-1]
        self.assertEqual(len(regular), 1000)
        for i in (0, 1, 99, 100, 500, 999):
            with self.subTest(i=i):
                self.assertEqual(regular[i], f"group-{i % 100:03d}/entry-{i:06d}.txt")
        self.assertEqual(len(set(regular)), len(regular))

    def test_entries_are_stored_not_deflated(self):
        _, _, infos = self._names(1000)
        self.assertTrue(infos)
        for info in infos:
            self.assertEqual(info.compress_type, zipfile.ZIP_STORED)


class SampleMetadataTests(unittest.TestCase):
    def test_archive_entries_records_the_real_n_plus_one(self):
        for n in ALLOWED:
            with self.subTest(entries=n):
                sample = benchmark_ui.sample_metadata(n)
                self.assertEqual(sample["archive_entries"], n + 1)
                self.assertEqual(sample["requested_entries"], n)

    def test_sample_declares_the_row_contract(self):
        sample = benchmark_ui.sample_metadata(1000)
        self.assertEqual(sample["initial_rows"], 200)
        self.assertEqual(sample["window_row_cap"], 80)


class ResultContractTests(unittest.TestCase):
    def test_required_cases_are_exactly_the_four_phases(self):
        self.assertEqual(
            benchmark_ui.REQUIRED_CASES,
            ("initial_200", "load_full", "scroll_last", "filter_deep"),
        )

    def _good(self):
        return {
            "initial_200": {"painted_ms": 1.0, "rows": 200, "nodes": 1000},
            "load_full": {"io_ms": 10.0, "ready_ms": 20.0, "rows": 80, "nodes": 900},
            "scroll_last": {"painted_ms": 2.0, "rows": 80, "nodes": 900,
                            "last_path": NEEDLE},
            "filter_deep": {"painted_ms": 3.0, "rows": 1, "nodes": 200,
                            "matched": 1, "first_path": NEEDLE,
                            "filter_count": FILTER_COUNT},
        }

    def test_good_result_has_no_problems(self):
        self.assertEqual(benchmark_ui.validate_cases(self._good()), [])

    def test_missing_case_is_reported(self):
        cases = self._good()
        del cases["filter_deep"]
        problems = benchmark_ui.validate_cases(cases)
        self.assertTrue(any("filter_deep" in p for p in problems), problems)

    def test_rows_and_nodes_are_required_in_every_phase(self):
        for name in benchmark_ui.REQUIRED_CASES:
            for key in ("rows", "nodes"):
                with self.subTest(case=name, key=key):
                    cases = self._good()
                    del cases[name][key]
                    problems = benchmark_ui.validate_cases(cases)
                    self.assertTrue(any(key in p for p in problems), problems)

    def test_initial_must_be_200_and_others_capped_at_80(self):
        cases = self._good()
        cases["initial_200"]["rows"] = 199
        self.assertTrue(benchmark_ui.validate_cases(cases))

        cases = self._good()
        cases["scroll_last"]["rows"] = 81
        problems = benchmark_ui.validate_cases(cases)
        self.assertTrue(any("scroll_last" in p and "80" in p for p in problems), problems)

        for name in ("load_full", "scroll_last", "filter_deep"):
            with self.subTest(case=name):
                cases = self._good()
                cases[name]["rows"] = 800
                self.assertTrue(benchmark_ui.validate_cases(cases))

    def test_load_full_must_not_report_painted_ms(self):
        """I/O time must never be presented as an interaction paint time."""
        cases = self._good()
        cases["load_full"]["painted_ms"] = 20.0
        problems = benchmark_ui.validate_cases(cases)
        self.assertTrue(any("painted_ms" in p for p in problems), problems)

    def test_load_full_must_separate_io_from_ready(self):
        cases = self._good()
        del cases["load_full"]["io_ms"]
        problems = benchmark_ui.validate_cases(cases)
        self.assertTrue(any("io_ms" in p for p in problems), problems)

    def test_filter_deep_must_match_exactly_the_needle(self):
        cases = self._good()
        cases["filter_deep"]["matched"] = 2
        self.assertTrue(benchmark_ui.validate_cases(cases))

        cases = self._good()
        cases["filter_deep"]["first_path"] = "group-000/entry-000000.txt"
        problems = benchmark_ui.validate_cases(cases)
        self.assertTrue(any("needle-last" in p for p in problems), problems)

    def test_scroll_last_must_reach_the_needle(self):
        cases = self._good()
        cases["scroll_last"]["last_path"] = "group-000/entry-000000.txt"
        problems = benchmark_ui.validate_cases(cases)
        self.assertTrue(any("needle-last" in p for p in problems), problems)

    # --- G-01 / G-02: complete match statistic, not DOM row count ---------

    def test_filter_deep_requires_the_statistic_text(self):
        cases = self._good()
        del cases["filter_deep"]["filter_count"]
        problems = benchmark_ui.validate_cases(cases)
        self.assertTrue(any("filter_count" in p for p in problems), problems)

        cases = self._good()
        cases["filter_deep"]["filter_count"] = "   "
        problems = benchmark_ui.validate_cases(cases)
        self.assertTrue(any("filter_count" in p for p in problems), problems)

    def test_filter_deep_rejects_a_stale_statistic(self):
        """The statistic must describe this query, not a previous one."""
        cases = self._good()
        cases["filter_deep"]["filter_count"] = "匹配 500 项 · 已选 0 项 · 筛选外仍选 0 项"
        problems = benchmark_ui.validate_cases(cases)
        self.assertTrue(any("匹配 1 项" in p for p in problems), problems)

    def test_filter_deep_matched_must_agree_with_the_statistic(self):
        cases = self._good()
        cases["filter_deep"]["matched"] = 1
        cases["filter_deep"]["filter_count"] = "匹配 7 项 · 已选 0 项 · 筛选外仍选 0 项"
        problems = benchmark_ui.validate_cases(cases)
        self.assertTrue(problems, "matched 与 filter_count 不一致必须被拒绝")

    def test_filter_deep_rows_and_matched_stay_separate(self):
        """rows is the rendered window; matched is the complete match count."""
        cases = self._good()
        cases["filter_deep"]["rows"] = 80
        cases["filter_deep"]["matched"] = 500
        cases["filter_deep"]["filter_count"] = "匹配 500 项 · 已选 0 项 · 筛选外仍选 0 项"
        problems = benchmark_ui.validate_cases(cases)
        self.assertTrue(any("matched" in p or "1 条" in p for p in problems), problems)


class PathSourceDriftTests(unittest.TestCase):
    """Guard against __lastPath() drifting away from the row's own path."""

    def test_last_path_reads_data_entry_and_no_cell_text_fallback(self):
        code = _executable_js(benchmark_ui.BENCH_JS)
        block = _js_block(code, "const __lastPath =", "\n};")
        self.assertTrue(block, "找不到 __lastPath 定义")
        self.assertIn("getAttribute('data-entry')", block,
                      "__lastPath() 必须读取 row 的 data-entry")
        self.assertNotIn("data-entry-path", block,
                         "data-entry-path 不是产品属性，不得在代码中读取")
        self.assertNotIn("textContent", block,
                         "__lastPath() 不得用 textContent：它会拼接大小与修改时间单元格")


class FilterDeepSourceTests(unittest.TestCase):
    """G-01 / G-02 source guards for filterDeep()."""

    def _block(self):
        code = _executable_js(benchmark_ui.BENCH_JS)
        block = _js_block(code, "filterDeep:", "\n  }),")
        self.assertTrue(block, "找不到 filterDeep 定义")
        return block

    def test_matched_is_not_taken_from_dom_row_count(self):
        """matched must come from the match statistic, never from DOM rows."""
        block = self._block()
        m = re.search(r"matched\s*:\s*([^,\n]+)", block)
        self.assertIsNotNone(m, "filterDeep 必须输出 matched")
        expr = m.group(1)
        self.assertNotIn("__rows(", expr,
                         "matched 不得用 __rows()（DOM 行数）赋值")
        self.assertNotIn("querySelectorAll", expr,
                         "matched 不得用 DOM 查询结果赋值")

    def test_filter_deep_waits_for_the_match_statistic(self):
        """painted_ms must cover both the result rows and the statistic."""
        block = self._block()
        self.assertIn("#x-filter-count", block,
                      "filterDeep 必须读取 #x-filter-count")
        self.assertIn("__filterDeepReady(", block,
                      "filterDeep 必须以 __filterDeepReady 作为完成条件")
        self.assertIn("__filterDeepReady(window.__needle, 1)", block,
                      "固定 needle 查询的完成条件必须要求匹配数恰为 1")

    def test_readiness_requires_an_exact_match_count(self):
        """A readable statistic is not enough; it must be this query's count."""
        code = _executable_js(benchmark_ui.BENCH_JS)
        block = _js_block(code, "const __filterDeepReady =", "\n};")
        self.assertTrue(block, "找不到 __filterDeepReady 定义")
        self.assertIn("__matchedFromCount() === expected", block,
                      "完成条件必须严格等于期望匹配数")
        self.assertNotIn("__matchedFromCount() !== null", block,
                         "不得用 !== null：上一条查询留下的统计也会满足")

    def test_filter_deep_reports_the_full_statistic_text(self):
        block = self._block()
        self.assertIn("filter_count", block,
                      "filter_deep 结果必须保留完整 filter_count 文本")

    def test_bench_js_reads_no_internal_state(self):
        code = _executable_js(benchmark_ui.BENCH_JS)
        for forbidden in ("state.x", "__arcaDirectoryContext", "viewEntries",
                          "viewIndex", "directoryQuery", "directoryMode"):
            with self.subTest(token=forbidden):
                self.assertNotIn(forbidden, code,
                                 "BENCH_JS 不得读取内部状态：%s" % forbidden)


class FilterDeepReadinessTests(unittest.TestCase):
    """G-02 behavioural guard: completion requires exactly one match.

    Executed in Node against a stubbed DOM, so this proves behaviour rather
    than asserting a source string. A statistic left over from a previous
    query ("匹配 500 项") must not satisfy the completion condition.
    """

    def _node(self, body):
        script = (
            "const assert = require('node:assert/strict');\n"
            "const window = globalThis;\n"
            "let __rows = [];\n"
            "let __countEl = null;\n"
            "const document = {\n"
            "  querySelectorAll: (s) => (s === 'tr[data-entry]' ? __rows : []),\n"
            "  querySelector: (s) => (s === '#x-filter-count' ? __countEl : null),\n"
            "};\n"
            "const mkRow = (p) => ({getAttribute: (k) => (k === 'data-entry' ? p : null)});\n"
            "const setScene = (paths, text) => {\n"
            "  __rows = paths.map(mkRow);\n"
            "  __countEl = text === null ? null : {textContent: text};\n"
            "};\n"
            f"const NEEDLE = {json.dumps(NEEDLE)};\n"
            f"eval({json.dumps(benchmark_ui.BENCH_JS)}"
            " + '\\n;globalThis.__probe = {ready: __filterDeepReady};');\n"
            "const ONE = '匹配 1 项 · 已选 0 项 · 筛选外仍选 0 项';\n"
            "const MANY = '匹配 500 项 · 已选 0 项 · 筛选外仍选 0 项';\n"
            + body
        )
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_fresh_single_match_completes(self):
        self._node(
            "setScene([NEEDLE], ONE);\n"
            "assert.equal(__probe.ready(NEEDLE, 1), true);\n")

    def test_stale_statistic_cannot_complete(self):
        """The previous query's count must not satisfy completion."""
        self._node(
            "setScene([NEEDLE], MANY);\n"
            "assert.equal(__probe.ready(NEEDLE, 1), false,\n"
            "  '过期统计 匹配 500 项 不得满足完成条件');\n")

    def test_missing_statistic_cannot_complete(self):
        self._node(
            "setScene([NEEDLE], null);\n"
            "assert.equal(__probe.ready(NEEDLE, 1), false);\n")

    def test_wrong_path_or_row_count_cannot_complete(self):
        self._node(
            "setScene(['group-000/entry-000000.txt'], ONE);\n"
            "assert.equal(__probe.ready(NEEDLE, 1), false);\n"
            "setScene([NEEDLE, 'group-000/entry-000000.txt'], ONE);\n"
            "assert.equal(__probe.ready(NEEDLE, 1), false);\n"
            "setScene([], ONE);\n"
            "assert.equal(__probe.ready(NEEDLE, 1), false);\n")

    def test_expected_count_is_strict(self):
        """A different expected count must not be satisfied by this scene."""
        self._node(
            "setScene([NEEDLE], ONE);\n"
            "assert.equal(__probe.ready(NEEDLE, 500), false);\n")


class HeadlessTeardownTests(unittest.TestCase):
    def test_null_runner_supports_headless_teardown_without_artifacts(self):
        """A browser-start failure must still satisfy and clean headless teardown."""
        with tempfile.TemporaryDirectory(prefix="arca-bench-teardown-") as tmp:
            build = Path(tmp)

            @contextmanager
            def fake_headless(runner):
                port = build / "fake-port.json"
                port.write_text(json.dumps({"port": 1, "token": "test"}))
                try:
                    yield port
                finally:
                    # Match all_test.headless: every runner must supply prefix.
                    evidence = build / f"{runner.prefix}-port.json"
                    evidence.write_text(port.read_text())
                    port.unlink()

            with mock.patch.object(benchmark_ui, "build_dir", return_value=build), \
                    mock.patch.object(benchmark_ui, "make_archive", return_value=1001), \
                    mock.patch.object(benchmark_ui.all_test, "headless", fake_headless), \
                    mock.patch.object(benchmark_ui.cdp, "launch",
                                      side_effect=RuntimeError("stop before browser")), \
                    mock.patch.object(sys, "argv", ["benchmark_ui.py", "--entries", "1000"]):
                with self.assertRaisesRegex(RuntimeError, "stop before browser"):
                    benchmark_ui.main()

            self.assertEqual(list(build.glob("bench-ui-*")), [],
                             "工作目录和端口证据都必须在失败后回收")


if __name__ == "__main__":
    unittest.main()
