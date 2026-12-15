"""Measure the real full-directory list path in headless Chrome (Task 6).

Why this exists: the windowed rendering, on-demand full-directory load and
temporary search must be driven by data before any of it is trusted. This
script loads the real UI from the current source tree (via all_test's bundle
sync), opens a synthetic N-entry ZIP and measures four phases:

  * ``initial_200``  drop -> first screen of 200 rows;
  * ``load_full``    click "load full directory" -> full view ready. Contains
                     listing I/O, so it is reported as ``io_ms`` / ``ready_ms``
                     and deliberately never as ``painted_ms``;
  * ``scroll_last``  top -> last entry, painted after two rAFs;
  * ``filter_deep``  type the needle -> exactly one match painted.

Every phase records ``rows`` and ``nodes``. The contract is: the first screen
stays at 200 rows, every later phase keeps at most ``WINDOW_ROW_CAP`` data rows
in the DOM, and the fixed needle ``group-099/deep/needle-last.txt`` is
reachable by both scrolling and searching.

Run:
    build/venv/bin/python -S -E -B scripts/benchmark_ui.py --entries 1000

The UI elements this script drives (full-directory load trigger, temporary
search, bounded window) are produced by the full-archive-directory work. When
they are absent the run fails with the missing contract element named, and no
result JSON is written that could be mistaken for a passing measurement.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

from _paths import build_dir  # noqa: E402
sys.path.insert(0, str(ROOT / "scripts"))
sys.path.insert(0, str(ROOT / "src"))

import all_test          # noqa: E402
import cdp               # noqa: E402

ZZ = ROOT / "vendor" / "7zz"

# ---------------------------------------------------------------- contract
ALLOWED_ENTRIES = (1000, 50000, 100000)
DEFAULT_ENTRIES = 1000
INITIAL_ROWS = 200
WINDOW_ROW_CAP = 80
NEEDLE = "group-099/deep/needle-last.txt"
NEEDLE_QUERY = "needle-last"
REQUIRED_CASES = ("initial_200", "load_full", "scroll_last", "filter_deep")


def _entries_type(raw):
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError(
            "--entries 必须是整数：%s" % ", ".join(str(n) for n in ALLOWED_ENTRIES))
    if value not in ALLOWED_ENTRIES:
        raise argparse.ArgumentTypeError(
            "--entries 只接受 %s，收到 %s"
            % (", ".join(str(n) for n in ALLOWED_ENTRIES), raw))
    return value


def parse_entries(argv):
    """``--entries N`` restricted to the documented sizes; illegal N exits 2."""
    parser = argparse.ArgumentParser(
        prog="benchmark_ui.py", add_help=True,
        description="Measure the real full-directory UI path.")
    parser.add_argument("--entries", type=_entries_type, default=DEFAULT_ENTRIES,
                        help="archive entry count: one of %s (default %d)"
                             % (", ".join(str(n) for n in ALLOWED_ENTRIES),
                                DEFAULT_ENTRIES))
    return parser.parse_args(argv).entries


def make_archive(path: Path, entries: int) -> int:
    """Write ``entries`` regular files plus the fixed needle; return the count.

    Regular paths are ``group-{i % 100:03d}/entry-{i:06d}.txt`` and the needle
    is always written last so it is the final archive entry.
    """
    with zipfile.ZipFile(path, "w", zipfile.ZIP_STORED) as zf:
        for i in range(entries):
            zf.writestr(f"group-{i % 100:03d}/entry-{i:06d}.txt",
                        (f"payload {i}\n" * 8).encode())
        zf.writestr(NEEDLE, b"needle\n")
    return entries + 1


def sample_metadata(entries: int) -> dict:
    return {
        "requested_entries": entries,
        "archive_entries": entries + 1,
        "initial_rows": INITIAL_ROWS,
        "window_row_cap": WINDOW_ROW_CAP,
        "needle": NEEDLE,
    }


def validate_cases(cases: dict) -> list[str]:
    """Return contract problems; empty list means the measurement is usable."""
    problems = []
    for name in REQUIRED_CASES:
        if name not in cases:
            problems.append("缺少 case：%s" % name)
            continue
        case = cases[name]
        if not isinstance(case, dict):
            problems.append("case %s 不是对象" % name)
            continue
        if "error" in case:
            problems.append("case %s 未完成：%s" % (name, case["error"]))
            continue
        for key in ("rows", "nodes"):
            if key not in case:
                problems.append("case %s 缺少 %s" % (name, key))
        rows = case.get("rows")
        if isinstance(rows, int):
            if name == "initial_200":
                if rows != INITIAL_ROWS:
                    problems.append("initial_200 数据行应为 %d，实际 %d"
                                    % (INITIAL_ROWS, rows))
            elif rows > WINDOW_ROW_CAP:
                problems.append("%s 数据行 %d 超过窗口上限 %d"
                                % (name, rows, WINDOW_ROW_CAP))

    full = cases.get("load_full")
    if isinstance(full, dict) and "error" not in full:
        if "painted_ms" in full:
            problems.append(
                "load_full 不得报告 painted_ms：I/O 时间不能冒充交互绘制时间")
        if "io_ms" not in full:
            problems.append("load_full 缺少 io_ms：必须把列举 I/O 单独标记")
        if "ready_ms" not in full:
            problems.append("load_full 缺少 ready_ms")

    scroll = cases.get("scroll_last")
    if isinstance(scroll, dict) and "error" not in scroll:
        if scroll.get("last_path") != NEEDLE:
            problems.append("scroll_last 未到达 needle-last：%r"
                            % scroll.get("last_path"))

    deep = cases.get("filter_deep")
    if isinstance(deep, dict) and "error" not in deep:
        # matched is the COMPLETE match count taken from the filter statistic;
        # rows stays the rendered window size. The two must never be conflated.
        matched = deep.get("matched")
        if matched != 1:
            problems.append("filter_deep 应恰好命中 1 条，实际 %r" % (matched,))
        count_text = deep.get("filter_count")
        if not isinstance(count_text, str) or not count_text.strip():
            problems.append(
                "filter_deep 缺少 filter_count：必须保留完整匹配统计文本")
        elif "匹配 1 项" not in count_text:
            # Missing or stale statistic: the text must describe this query.
            problems.append(
                "filter_deep 的 filter_count 未显示本次查询的完整匹配统计"
                "（应为“匹配 1 项”）：%r" % (count_text,))
        if deep.get("first_path") != NEEDLE:
            problems.append("filter_deep 未命中 needle-last：%r"
                            % deep.get("first_path"))

    return problems


BENCH_JS = r"""
window.__dropPaths = (paths) => {
  const dt = new DataTransfer();
  dt.setData('text/uri-list', paths.map(p => 'file://' + encodeURI(p)).join('\r\n'));
  window.dispatchEvent(new DragEvent('drop', {bubbles: true, cancelable: true,
                                             dataTransfer: dt}));
  return true;
};
const __rows = () => document.querySelectorAll('tr[data-entry]').length;
const __nodes = () => {
  const wrap = document.querySelector('#x-table-wrap');
  return wrap ? wrap.querySelectorAll('*').length
              : document.querySelectorAll('body *').length;
};
// The row's own path lives in data-entry (app.js renders
// `<tr data-entry="${esc(e.path)}">`). Never read data-entry-path (not a
// product attribute) and never fall back to textContent, which concatenates
// the size and modified-time cells.
const __lastPath = () => {
  const rows = document.querySelectorAll('tr[data-entry]');
  if (!rows.length) return null;
  return rows[rows.length - 1].getAttribute('data-entry');
};
const __waitFor = (pred, timeoutMs, label) => new Promise((resolve) => {
  const t0 = performance.now();
  const fail = setTimeout(
    () => resolve({error: label + ' 超时 ' + timeoutMs + 'ms'}), timeoutMs);
  const check = () => {
    if (pred()) { clearTimeout(fail); resolve({ms: performance.now() - t0}); }
    else { setTimeout(check, 10); }
  };
  check();
});
// The complete match count lives in the filter statistic, which renders
// "匹配 N 项 · 已选 M 项 · 筛选外仍选 H 项". DOM row count is NOT the match
// count: with a bounded window at most WINDOW_ROW_CAP rows exist even when the
// query matches thousands of entries.
const __filterCount = () => {
  const el = document.querySelector('#x-filter-count');
  if (!el) return null;
  return (el.textContent || '').trim();
};
const __matchedFromCount = () => {
  const text = __filterCount();
  if (text === null) return null;
  const m = text.match(/匹配\s*(\d+)\s*项/);
  return m ? Number(m[1]) : null;
};
// Completion needs the statistic to describe THIS query. A readable
// statistic is not enough: one left over from a previous query would satisfy
// a null check, so the count must equal the expected value exactly.
const __filterDeepReady = (needle, expected) => {
  const rows = document.querySelectorAll('tr[data-entry]');
  return rows.length === 1
      && __lastPath() === needle
      && __matchedFromCount() === expected;
};
const __afterPaint = () => new Promise(
  r => requestAnimationFrame(() => requestAnimationFrame(r)));

window.__bench = {
  load: (path) => new Promise((resolve) => {
    document.querySelector('[data-nav="extract"]').click();
    const t0 = performance.now();
    window.__dropPaths([path]);
    const fail = setTimeout(() => resolve({error: '首屏渲染超时'}), 60000);
    const check = () => {
      if (__rows() > 0) {
        clearTimeout(fail);
        __afterPaint().then(() => resolve({
          painted_ms: performance.now() - t0,
          rows: __rows(),
          nodes: __nodes(),
        }));
      } else { setTimeout(check, 10); }
    };
    setTimeout(check, 10);
  }),

  loadFull: () => new Promise((resolve) => {
    const btn = document.querySelector('#x-show-all');
    if (!btn) { resolve({error: '缺少 #x-show-all（加载完整目录触发器）'}); return; }
    const t0 = performance.now();
    btn.click();
    // I/O phase ends once the inline cancel affordance is gone.
    __waitFor(() => {
      const c = document.querySelector('#x-entries-cancel');
      return !c || c.classList.contains('hidden') || c.hidden;
    }, 300000, '完整目录加载').then((io) => {
      if (io.error) { resolve({error: io.error}); return; }
      const io_ms = io.ms;
      __afterPaint().then(() => resolve({
        io_ms: io_ms,
        ready_ms: performance.now() - t0,
        rows: __rows(),
        nodes: __nodes(),
      }));
    });
  }),

  scrollLast: () => new Promise((resolve) => {
    const wrap = document.querySelector('#x-table-wrap');
    if (!wrap) { resolve({error: '缺少 #x-table-wrap（窗口滚动容器）'}); return; }
    const t0 = performance.now();
    wrap.scrollTop = wrap.scrollHeight;
    wrap.dispatchEvent(new Event('scroll', {bubbles: true}));
    __waitFor(() => __lastPath() === window.__needle, 30000, '滚动到 needle')
      .then((w) => {
        if (w.error) { resolve({error: w.error}); return; }
        __afterPaint().then(() => resolve({
          painted_ms: performance.now() - t0,
          rows: __rows(),
          nodes: __nodes(),
          last_path: __lastPath(),
        }));
      });
  }),

  filterDeep: (query) => new Promise((resolve) => {
    const open = document.querySelector('#x-search-open');
    const input = document.querySelector('#x-search-input');
    if (!open) { resolve({error: '缺少 #x-search-open（临时搜索入口）'}); return; }
    if (!input) { resolve({error: '缺少 #x-search-input（临时搜索输入框）'}); return; }
    if (!document.querySelector('#x-filter-count')) {
      resolve({error: '缺少 #x-filter-count（匹配统计）'}); return;
    }
    const t0 = performance.now();
    open.click();
    input.value = query;
    input.dispatchEvent(new Event('input', {bubbles: true}));
    // Complete only when the needle row is rendered AND the match statistic
    // reports exactly one match for this query, so painted_ms covers both.
    __waitFor(() => __filterDeepReady(window.__needle, 1),
              30000, '搜索命中 needle 且匹配统计为 1 项').then((w) => {
      if (w.error) { resolve({error: w.error}); return; }
      __afterPaint().then(() => resolve({
        painted_ms: performance.now() - t0,
        rows: __rows(),
        nodes: __nodes(),
        matched: __matchedFromCount(),
        filter_count: __filterCount(),
        first_path: __lastPath(),
      }));
    });
  }),
};
'ok'
"""


class _NullRunner:
    """all_test.headless needs .env, .prefix and .log(); suppress only logs."""
    def __init__(self, env, prefix):
        self.env = env
        self.prefix = prefix

    def log(self, name, text):
        pass


def main():
    entries = parse_entries(sys.argv[1:])
    build = build_dir()
    profile_baseline = {p.name for p in build.glob("chrome-bench-*")}
    work = Path(tempfile.mkdtemp(prefix="bench-ui-", dir=build))
    archive = work / f"entries-{entries}.zip"
    made = make_archive(archive, entries)
    result = {
        "benchmark": "arca-ui-full-directory",
        "when": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "command": " ".join(sys.argv),
        "sample": sample_metadata(entries),
        "cases": {},
    }
    profile = build / f"chrome-bench-{int(time.time())}"
    with tempfile.TemporaryDirectory(prefix="arca-bench-ui-home-") as home:
        env = dict(os.environ, HOME=home, PYTHONDONTWRITEBYTECODE="1")
        runner = _NullRunner(env, work.name)
        port_evidence = build / f"{runner.prefix}-port.json"
        try:
            with all_test.headless(runner) as port:
                ports = json.loads(Path(port).read_text())
                proc = ws = None
                try:
                    proc, ws = cdp.launch(9453, str(profile))
                    ws.call("Page.enable")
                    ws.call("Runtime.enable")
                    ws.call("Emulation.setDeviceMetricsOverride", {
                        "width": 1120, "height": 764, "deviceScaleFactor": 2,
                        "mobile": False})
                    ws.call("Page.navigate", {
                        "url": f"http://127.0.0.1:{ports['port']}/index.html"
                               f"?t={ports['token']}"})
                    time.sleep(2.6)
                    ws.call("Runtime.evaluate", {
                        "expression": f"window.__needle = {json.dumps(NEEDLE)}; "
                                      + BENCH_JS,
                        "returnByValue": True})

                    def run(expr):
                        return ws.call("Runtime.evaluate", {
                            "expression": expr, "awaitPromise": True,
                            "returnByValue": True})["result"]["value"]

                    result["cases"]["initial_200"] = run(
                        f"window.__bench.load({json.dumps(str(archive))})")
                    result["cases"]["load_full"] = run("window.__bench.loadFull()")
                    if "error" not in result["cases"]["load_full"]:
                        result["cases"]["scroll_last"] = run(
                            "window.__bench.scrollLast()")
                        result["cases"]["filter_deep"] = run(
                            f"window.__bench.filterDeep({json.dumps(NEEDLE_QUERY)})")
                finally:
                    if ws is not None:
                        ws.close()
                    if proc is not None:
                        proc.terminate()
                        try:
                            proc.wait(timeout=10)
                        except subprocess.TimeoutExpired:
                            proc.kill()
                            proc.wait(timeout=10)
                    shutil.rmtree(profile, ignore_errors=True)
                    if profile.exists():
                        raise RuntimeError(f"Chrome profile not removed: {profile}")
        finally:
            shutil.rmtree(work, ignore_errors=True)
            port_evidence.unlink(missing_ok=True)
            leftover = {p.name for p in build.glob("chrome-bench-*")} - profile_baseline
            if leftover:
                raise RuntimeError(f"Chrome profile leaked: {sorted(leftover)}")

    problems = validate_cases(result["cases"])
    result["contract_ok"] = not problems
    result["problems"] = problems
    result["sample"]["archive_entries"] = made
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if problems:
        print("合同未通过，未写出结果 JSON：", file=sys.stderr)
        for p in problems:
            print("  - " + p, file=sys.stderr)
        return 1
    out_path = build / f"benchmark-ui-{time.strftime('%Y%m%d-%H%M%S')}.json"
    out_path.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    print(f"JSON written to {out_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
