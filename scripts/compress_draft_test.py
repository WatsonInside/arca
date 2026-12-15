"""Compress-draft lifecycle + cancelled-task state, through the real UI.

Runs against a real headless Arca instance (--port-file, same convention as
menu_test) and a real Chrome DevTools session, with isolated HOME and temp
fixtures.  Every scenario goes UI -> HTTP -> job -> disk; nothing is asserted
from state alone.

Covered regressions:
  * accepted /api/compress clears the submitted draft (no old "待压缩" rows);
  * failed submit keeps the current draft and explicit choices;
  * cancel -> cancelled, cancel card collapses, recent list includes it;
  * T02: cancel hint copy matches real cleanup for compress and for fresh/merge
    extract (queued jobs), retry hint copy, retry prefill does not auto-submit;
  * cancelled task can be retried from the queue: exactly one follow-up job,
    original request payload reused, target-change hint shown;
  * after cancelling A, dropping B never mixes A inputs or A directory;
  * add/remove inputs recompute automatic name and destination;
  * an explicit destination survives edits and receives the product;
  * "再次压缩这些文件" is a fresh draft without an unrelated E draft;
  * two Finder inbox requests stay independent;
  * edits made while a /api/compress response is delayed are not wiped.
  * UI-RETRY-001: retrying a cancelled job whose destination differs from the
    source directory keeps the original destination (asserted before submit);
  * UI-RETRY-002: failed 校验/PAR2 and unknown job kinds show no retry entry,
    while cancelled compress/extract jobs keep theirs.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import traceback
import urllib.request
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import cdp  # noqa: E402
import jobwait  # noqa: E402
from _paths import build_dir

TERMINAL = ("done", "error", "cancelled")
ZSTD_LEVEL = 5
COMPRESS_CANCEL_HINT = ("取消任务（本次未完成的归档/分卷会被清理；不会删除既有文件；"
                        "重试会重新压缩，目标同名文件可能被覆盖）")
FRESH_CANCEL_HINT = ("取消任务（本次解出的文件会被清理，本次新建的目标目录会"
                     "一并删除；重试会重新解压）")
MERGE_CANCEL_HINT = ("取消任务（本次新增的文件会被清理；未被覆盖的既有文件保留；"
                     "本次已覆盖的同名旧文件无法恢复；重试仍会合并，目标同名文件可能被覆盖）")
FRESH_RETRY_HINT = ("重试这个任务（目标已存在时合并，不删除原有文件；"
                    "只预填原参数，确认后再开始，不会自动排队）")
MERGE_RETRY_HINT = ("重试这个任务（合并到目标目录；同名文件可能被覆盖，无法撤销；"
                    "只预填原参数，确认后再开始，不会自动排队）")

NATIVE_SHIM = r"""
window.__nextDest = '';
window.webkit = {messageHandlers: {arca: {postMessage(raw) {
  const message = JSON.parse(raw);
  let result = {};
  if (message.method === 'pick') {
    result = {paths: message.params.kind === 'dest' && window.__nextDest
      ? [window.__nextDest] : []};
  }
  setTimeout(() => window.__arcaReply(message.id, result), 0);
}}}};
'native shim ready'
"""

HELPERS = r"""
window.__dropPaths = (paths) => {
  const dt = new DataTransfer();
  dt.setData('text/uri-list', paths.map(p => 'file://' + encodeURI(p)).join('\r\n'));
  dt.setData('text/plain', paths.map(p => 'file://' + encodeURI(p)).join('\r\n'));
  window.dispatchEvent(new DragEvent('drop', {bubbles: true, cancelable: true,
                                               dataTransfer: dt}));
  return true;
};
window.__compressCalls = [];
window.__preflightCalls = [];
window.__originalFetch = window.fetch;
window.__compressGate = null;
window.__preflightGate = null;
window.fetch = async function(input, init) {
  const url = typeof input === 'string' ? input : input.url;
  const kind = url.includes('/api/compress') ? 'compress'
    : url.includes('/api/preflight') ? 'preflight' : '';
  if (!kind) return window.__originalFetch.apply(this, arguments);
  const request = JSON.parse(init.body);
  const calls = kind === 'compress' ? window.__compressCalls : window.__preflightCalls;
  const record = {request, status: null, response: null};
  calls.push(record);
  const gate = kind === 'compress' ? window.__compressGate : window.__preflightGate;
  if (gate) {
    if (kind === 'compress') window.__compressGate = null;
    else window.__preflightGate = null;
    await gate;
  }
  const response = await window.__originalFetch.apply(this, arguments);
  try { record.response = await response.clone().json(); } catch (_) {}
  record.status = response.status;
  return response;
};
window.__draft = () => {
  const card = document.querySelector('#c-files');
  return {
    view: (document.querySelector('.view.is-active') || {}).id,
    viewTitle: document.querySelector('#view-title').textContent,
    cardHidden: card.classList.contains('hidden'),
    cardTitle: card.querySelector('.card-head .t').textContent,
    rows: [...document.querySelectorAll('#c-list .file-row')].map(row => ({
      name: row.querySelector('b').title,
      dir: row.querySelector('small').textContent,
    })),
    meta: document.querySelector('#c-meta').textContent,
    dest: document.querySelector('#c-dest-text').textContent,
    name: document.querySelector('#c-name').value,
    startDisabled: document.querySelector('#c-start').disabled,
    dropHidden: document.querySelector('#drop-c').classList.contains('hidden'),
    outPath: document.querySelector('#c-outpath').textContent,
  };
};
window.__jobCard = (id) => {
  const card = document.querySelector(`[data-job="${id}"]`);
  if (!card) return null;
  const bar = card.querySelector('.bar');
  return {
    className: card.className,
    barHidden: bar.classList.contains('hidden'),
    cancel: !!card.querySelector(`[data-cancel="${id}"]`),
    retry: !!card.querySelector(`[data-retry="${id}"]`),
    remove: !!card.querySelector(`[data-remove="${id}"]`),
    actions: card.querySelector('.job-actions').textContent,
  };
};
window.__recentIds = () => [...document.querySelectorAll('#rail-recent [data-recent]')]
  .map(el => el.dataset.recent);
window.__queueIds = () => [...document.querySelectorAll('#q-list [data-job]')]
  .map(el => el.dataset.job);
'helpers ready'
"""


def check(name, condition, detail=""):
    print(("  ok    " if condition else "  FAIL  ") + name
          + (f"   [{detail}]" if detail else ""), flush=True)
    if condition:
        check.ok += 1
    else:
        check.failed = True
        check.fail += 1


check.failed = False
check.ok = 0
check.fail = 0


class Harness:
    def __init__(self, port_file):
        ports = json.loads(Path(port_file).read_text())
        self.port = int(ports["port"])
        self.token = ports["token"]
        self.base = f"http://127.0.0.1:{self.port}/api"
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        self.ws = None
        self.proc = None

    # ------------------------------------------------------------------ HTTP
    def api(self, path, body=None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.base + path, data=data,
            headers={"X-Arca-Token": self.token,
                     "Content-Type": "application/json"})
        try:
            with self.opener.open(req, timeout=120) as res:
                return res.status, json.loads(res.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())

    def jobs(self):
        return self.api("/jobs")[1].get("jobs", [])

    def job(self, job_id):
        return next((j for j in self.jobs() if j["id"] == job_id), None)

    def wait_job(self, job_id, terminal=True, timeout=180):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self.job(job_id)
            if last and terminal and last["status"] in TERMINAL:
                return last
            if last and not terminal and last["status"] == "running":
                return last
            time.sleep(0.06)
        raise TimeoutError(f"job {job_id} did not reach the expected state: {last}")

    # ------------------------------------------------------------------- JS
    def js(self, expression):
        out = self.ws.call("Runtime.evaluate", {
            "expression": expression, "returnByValue": True,
            "awaitPromise": True})
        if out.get("exceptionDetails"):
            raise RuntimeError(out["exceptionDetails"].get("text")
                               or json.dumps(out["exceptionDetails"])[:400])
        return out.get("result", {}).get("value")

    def wait_js(self, expression, timeout=20):
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            last = self.js(expression)
            if last:
                return last
            time.sleep(0.05)
        raise TimeoutError(f"JS condition not ready: {expression}; last={last!r}")

    def click(self, selector):
        ok = self.js(f"""(() => {{
          const el = document.querySelector({json.dumps(selector)});
          if (!el) return false;
          el.click();
          return true;
        }})()""")
        if not ok:
            raise AssertionError(f"missing click target {selector}")

    def drop(self, paths):
        self.js(f"window.__dropPaths({json.dumps([str(p) for p in paths])})")

    def set_name(self, value):
        self.js(f"""(() => {{
          const el = document.querySelector('#c-name');
          el.value = {json.dumps(value)};
          el.dispatchEvent(new Event('input', {{bubbles: true}}));
          return true;
        }})()""")

    def choose_dest(self, path):
        self.js(f"window.__nextDest = {json.dumps(str(path))}; 'ok'")
        self.click("#c-dest")
        self.wait_js(f"document.querySelector('#c-dest-text').textContent"
                     f".includes({json.dumps(path.name)})")

    def frames(self):
        self.js("new Promise(r => requestAnimationFrame("
                "() => requestAnimationFrame(() => r(true))))")

    def draft(self):
        return self.js("window.__draft()")

    def page(self, token):
        self.ws.call("Page.navigate", {
            "url": f"http://127.0.0.1:{self.port}/index.html?t={token}"})
        self.wait_js("document.readyState === 'complete'")
        self.wait_js("document.querySelector('#c-format').children.length > 1")
        self.js(HELPERS)

    def _await_call(self, index):
        self.wait_js(f"window.__compressCalls.length > {index}"
                     f" && window.__compressCalls[{index}].status !== null")
        return self.js(f"window.__compressCalls[{index}]")

    def start(self, _index=None):
        index = self.js("window.__compressCalls.length")
        self.click("#c-start")
        call = self._await_call(index)
        if not (call.get("response") or {}).get("job"):
            raise AssertionError(f"compress rejected: {call}")
        return call, call["response"]["job"]["id"]

    def start_expect_failure(self, _index=None):
        index = self.js("window.__compressCalls.length")
        self.click("#c-start")
        call = self._await_call(index)
        if call.get("status") == 200:
            raise AssertionError(f"compress unexpectedly succeeded: {call}")
        return call

    def navigate(self, name):
        self.click(f'[data-nav="{name}"]')
        self.wait_js(f"document.querySelector('#view-{name}').classList.contains('is-active')")
        time.sleep(0.25)

    def click_menu_item(self, label):
        clicked = self.js(f"""(() => {{
          const btn = [...document.querySelectorAll('.menu-item')].find(
            b => (b.querySelector('.menu-label') || {{}}).textContent
                 === {json.dumps(label)});
          if (!btn) return false;
          btn.click();
          return true;
        }})()""")
        if not clicked:
            raise AssertionError(f"menu item not found: {label}")

    def force_queue_refresh(self):
        """Ask the page itself to refresh the queue right now.

        Idle polling backs off to 1.6 s and only reschedules after a refresh
        the page started; a job submitted through the API can otherwise finish
        before any card is painted.  The queue view's context menu exposes the
        app's own “刷新任务列表” action, which re-renders the running card."""
        self.wait_js("document.querySelector('#view-queue').classList.contains('is-active')")
        self.js("""(() => {
          const view = document.querySelector('#view-queue');
          view.dispatchEvent(new MouseEvent('contextmenu', {bubbles: true,
            cancelable: true, clientX: 420, clientY: 320}));
          return true;
        })()""")
        self.wait_js("!!document.querySelector('.menu')")
        self.click_menu_item('刷新任务列表')

    def archive_names(self, target):
        status, body = self.api("/inspect", {"path": str(target)})
        if status != 200 or not body.get("ok"):
            return None
        return {e["path"] for e in body["info"].get("entries", []) if not e.get("isDir")}


def build_fixtures(root: Path):
    dirs = {}
    for name in ("A_dir", "B_dir", "C_dir", "C2_dir", "D_dir", "E_dir",
                 "F_dir", "G_dir", "H_dir", "I_dir", "Old_dir", "New_dir",
                 "OldDest_dir", "NewDest_dir", "OldPre_dir", "NewPre_dir",
                 "RetryDest_dir"):
        path = root / name
        path.mkdir(parents=True)
        dirs[name] = path
    files = {}
    files["A"] = dirs["A_dir"] / "first.bin"
    files["A"].write_bytes(os.urandom(160 * 1024 * 1024))
    files["B"] = dirs["B_dir"] / "second.txt"
    files["B"].write_text("second input only\n", encoding="utf-8")
    files["C"] = dirs["C_dir"] / "alpha.txt"
    files["C"].write_text("alpha\n", encoding="utf-8")
    files["C2"] = dirs["C2_dir"] / "beta.txt"
    files["C2"].write_text("beta\n", encoding="utf-8")
    files["E"] = dirs["E_dir"] / "draft.txt"
    files["E"].write_text("unrelated draft\n", encoding="utf-8")
    files["F"] = dirs["F_dir"] / "inbox-one.txt"
    files["F"].write_text("inbox one\n", encoding="utf-8")
    files["G"] = dirs["G_dir"] / "inbox-two.txt"
    files["G"].write_text("inbox two\n", encoding="utf-8")
    for key, sub, text in (("Old", "Old_dir", "old"), ("New", "New_dir", "new"),
                           ("OldPre", "OldPre_dir", "old-pre"),
                           ("NewPre", "NewPre_dir", "new-pre")):
        files[key] = dirs[sub] / f"{text}.txt"
        files[key].write_text(text + " payload\n", encoding="utf-8")
    # T02：解压取消文案（fresh = 目标不存在；merge = 目标已存在且有既有文件）
    files["zip_fresh"] = root / "extract.zip"
    files["zip_merge"] = root / "extract-merge.zip"
    for key, payload in (("zip_fresh", "fresh-payload\n"),
                         ("zip_merge", "merge-payload\n")):
        with zipfile.ZipFile(files[key], "w", zipfile.ZIP_STORED) as zf:
            zf.writestr("inside.txt", payload)
            zf.writestr("nested/中文.txt", "中文 " + payload)
    merge_dest = dirs["H_dir"] / "extract-merge"
    merge_dest.mkdir()
    (merge_dest / "keep.txt").write_text("pre-existing keep\n", encoding="utf-8")
    # T02 running：条目足够多，取消时任务仍在运行且已写出部分文件，供真实
    # Chrome 读取 running 卡片文案并验证回滚只删除本次产物。
    bulk = root / "bulk.zip"
    with zipfile.ZipFile(bulk, "w", zipfile.ZIP_STORED) as zf:
        # First entry has the same name as a pre-existing merge file: with
        # overwrite it is fully replaced while the job is still running, and
        # the rollback afterwards must not pretend to restore the old bytes.
        zf.writestr("victim.txt", "new content\n")
        for i in range(30000):
            zf.writestr(f"bulk/{i:05d}.bin", b"x" * 512)
    for key, stem in (("zip_running_fresh", "bulk-fresh"),
                      ("zip_running_merge", "bulk-merge")):
        files[key] = root / f"{stem}.zip"
        files[key].write_bytes(bulk.read_bytes())
    bulk.unlink()
    running_merge = dirs["H_dir"] / "bulk-merge"
    (running_merge / "other-task").mkdir(parents=True)
    (running_merge / "keep.txt").write_text("pre-existing keep\n", encoding="utf-8")
    (running_merge / "victim.txt").write_text("old content\n", encoding="utf-8")
    (running_merge / "other-task" / "output.bin").write_text("other\n", encoding="utf-8")
    return dirs, files


def run(port_file):
    root = Path(tempfile.mkdtemp(prefix="compress-draft-", dir=build_dir()))
    profile = root / "chrome-profile"
    dirs, files = build_fixtures(root)
    h = Harness(port_file)
    try:
        h.api("/settings", {"patch": {
            "checkEngineUpdates": False, "checkAppUpdates": False,
            "suppressSound": True, "statsPrompted": True,
            "serviceAutoStart": False, "serviceFormat": "7z"}})
        h.api("/jobs/clear", {})
        h.proc, h.ws = cdp.launch(9474, str(profile))
        h.ws.call("Page.enable")
        h.ws.call("Runtime.enable")
        h.ws.call("Emulation.setDeviceMetricsOverride", {
            "width": 1120, "height": 764, "deviceScaleFactor": 2,
            "mobile": False})
        h.ws.call("Page.addScriptToEvaluateOnNewDocument",
                  {"source": NATIVE_SHIM})
        h.page(h.token)

        def hint_of(selector):
            return h.js(f"""(() => {{
              const b = document.querySelector({json.dumps(selector)});
              return b ? {{title: b.title, aria: b.getAttribute('aria-label')}} : null;
            }})()""")

        # ----------------------------------------------- 1. submit clears draft
        h.drop([files["A"]])
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 1")
        h.js("""(() => {
          const el = document.querySelector('#c-level');
          el.value = String(%d);
          el.dispatchEvent(new Event('input', {bubbles: true}));
          return el.value;
        })()""" % ZSTD_LEVEL)
        call_a, job_a = h.start(0)
        h.wait_js(f"!!document.querySelector('.toast[data-task-id=\"{job_a}\"] .toast-task')")
        check("提交压缩后留在当前页，并提供查看任务入口",
              h.draft()["view"] == "view-compress", h.draft()["view"])
        check("A 请求 inputs/dest 正确",
              call_a["request"]["inputs"] == [str(files["A"])]
              and call_a["request"]["destDir"] == str(dirs["A_dir"]),
              str(call_a["request"]))
        running = h.wait_job(job_a, terminal=False, timeout=60)
        progress = time.monotonic() + 45
        while time.monotonic() < progress:
            running = h.job(job_a)
            if running and running["status"] == "running" and running["percent"] > 0:
                break
            time.sleep(0.05)
        check("A 出现真实非零进度",
              running and running["status"] == "running" and running["percent"] > 0,
              f"status={running and running['status']} pct={running and running['percent']}")
        h.navigate("compress")
        drafted = h.draft()
        check("提交后压缩页不再保留 A 的待压缩草稿",
              drafted["cardHidden"] and not drafted["rows"]
              and drafted["name"] == "" and drafted["startDisabled"],
              str(drafted))

        # ---------------------------------- 2. cancel via real queue control
        h.navigate("queue")
        h.wait_js(f"!!document.querySelector('[data-cancel=\"{job_a}\"]')")
        compress_hint = hint_of(f'[data-cancel="{job_a}"]')
        check("压缩取消文案与真实清理一致（清理本次未完成归档、不动既有文件）",
              compress_hint and compress_hint["title"] == COMPRESS_CANCEL_HINT
              and compress_hint["aria"] == COMPRESS_CANCEL_HINT, str(compress_hint))
        h.click(f'[data-cancel="{job_a}"]')
        cancelled_a = h.wait_job(job_a)
        check("A 后端终态为 cancelled", cancelled_a["status"] == "cancelled",
              cancelled_a["status"])
        h.wait_js(f"document.querySelector('[data-job=\"{job_a}\"]')?.className.includes('cancelled')")
        card_a = h.js(f"window.__jobCard({json.dumps(job_a)})")
        check("取消卡片：已取消、进度条收起、取消按钮消失、移除可用",
              card_a and "cancelled" in card_a["className"]
              and card_a["barHidden"] and not card_a["cancel"] and card_a["remove"]
              and "已取消" in card_a["actions"], str(card_a))
        h.wait_js(f"window.__recentIds().includes({json.dumps(job_a)})")
        check("侧栏最近任务包含取消任务",
              job_a in (h.js("window.__recentIds()") or []))

        # ---------------------- 2b. cancelled task: retry opens prefilled draft
        h.wait_js(f"!!document.querySelector('[data-retry=\"{job_a}\"]')")
        hint = h.js(f"""(() => {{
          const b = document.querySelector('[data-retry="{job_a}"]');
          return b ? {{title: b.title, aria: b.getAttribute('aria-label')}} : null;
        }})()""")
        check("取消任务显示重试，且说明只预填不自动排队",
              hint and "预填" in hint["title"] and "不会自动排队" in hint["title"]
              and hint["aria"] == hint["title"], str(hint))
        original_a = h.job(job_a)
        before_ids = set(h.js("window.__queueIds()") or [])
        h.js(f"""(() => {{
          const b = document.querySelector('[data-retry="{job_a}"]');
          b.click();
          return true;
        }})()""")
        h.wait_js("(document.querySelector('#toasts')?.textContent || '').includes('已按上次参数预填')")
        time.sleep(1.0)
        after_prefill = set(h.js("window.__queueIds()") or [])
        check("预填不会自动提交新任务", after_prefill == before_ids,
              str(sorted(after_prefill - before_ids)))
        draft = h.draft()
        check("预填的草稿恢复原输入",
              [r["name"] for r in draft["rows"]]
              == [Path(p).name for p in original_a["inputs"]],
              str([r["name"] for r in draft["rows"]]))
        _, submitted_id = h.start()
        task_button = f'.toast.info[data-task-id="{submitted_id}"] .toast-task'
        h.wait_js(f"!!document.querySelector({json.dumps(task_button)})")
        check("重试确认后仍留在压缩页", h.draft()["view"] == "view-compress", h.draft()["view"])
        h.js(f"document.querySelector({json.dumps(task_button)}).click()")
        h.wait_js("!!document.querySelector('#view-queue.is-active')")
        new_id, extra_ids = None, []
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            extra_ids = [job_id for job_id in (h.js("window.__queueIds()") or [])
                         if job_id not in before_ids]
            if extra_ids:
                new_id = extra_ids[0]
                break
            time.sleep(0.05)
        check("用户确认后才提交，且只提交一个新任务",
              new_id is not None and len(extra_ids) == 1, str(extra_ids))
        h.wait_js(f"document.activeElement?.dataset.job === {json.dumps(new_id)}")
        retried_a = h.wait_job(new_id)
        check("重试任务按原请求参数重新执行",
              retried_a["status"] == "done"
              and retried_a["inputs"] == original_a["inputs"]
              and retried_a["destPath"] == original_a["destPath"]
              and retried_a["format"] == original_a["format"],
              f"status={retried_a['status']} inputs={retried_a['inputs']}")
        check("重试产物落在原目标目录",
              bool(retried_a["outputs"])
              and Path(retried_a["outputs"][0]).is_file()
              and Path(retried_a["outputs"][0]).parent == dirs["A_dir"],
              str(retried_a["outputs"]))

        # ------------------- 3. drop B after cancel, no manual clear; B only
        h.drop([files["B"]])
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 1")
        mixed = h.draft()
        check("取消 A 后拖入 B：草稿只有 B",
              [r["name"] for r in mixed["rows"]] == ["second.txt"]
              and dirs["B_dir"].name in mixed["dest"]
              and mixed["name"] == "second", str(mixed))
        call_b, job_b = h.start(1)
        check("B 请求不混入 A、目录为 B",
              call_b["request"]["inputs"] == [str(files["B"])]
              and call_b["request"]["destDir"] == str(dirs["B_dir"]),
              str(call_b["request"]))
        done_b = h.wait_job(job_b)
        target_b = Path(call_b["response"]["target"])
        check("B 真实完成且落盘在 B 目录",
              done_b["status"] == "done" and target_b.is_file()
              and target_b.parent == dirs["B_dir"]
              and (done_b.get("outputs") or [None])[0] == str(target_b),
              f"status={done_b['status']} target={target_b}")
        names_b = h.archive_names(target_b)
        check("B 归档内容只有 B，不含 A",
              names_b == {"second.txt"}, str(names_b))

        # queue order: cancelled before done, recent includes both
        h.navigate("queue")
        h.wait_js(f"window.__queueIds().includes({json.dumps(job_b)})")
        h.wait_js(f"window.__recentIds().includes({json.dumps(job_b)})")
        queue = h.js("window.__queueIds()") or []
        check("任务页排序：取消任务在完成之前",
              job_a in queue and job_b in queue
              and queue.index(job_a) < queue.index(job_b), str(queue))
        recent = h.js("window.__recentIds()") or []
        check("侧栏最近任务同时包含取消与完成",
              job_a in recent and job_b in recent, str(recent))

        # -------------------------- 4. add/remove recompute auto name & dest
        h.navigate("compress")
        h.drop([files["C"], files["C2"]])
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 2")
        auto_two = h.draft()
        check("两个目录的自动名称/目录：归档 + 与源文件相同",
              auto_two["name"] == "归档"
              and auto_two["dest"] == "与源文件相同", str(auto_two))
        h.click('#c-list .file-row[data-idx="0"] .file-x')
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 1")
        auto_one = h.draft()
        h.wait_js(f"document.querySelector('#c-outpath').textContent.includes("
                  f"{json.dumps(dirs['C2_dir'].name)})")
        check("删除首个输入后自动名称/目录跟随剩余输入",
              [r["name"] for r in auto_one["rows"]] == ["beta.txt"]
              and auto_one["name"] == "beta"
              and dirs["C2_dir"].name in auto_one["dest"], str(auto_one))
        h.click('#c-list .file-row[data-idx="0"] .file-x')
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 0")
        empty = h.draft()
        check("清空后回到空草稿，不残留旧目录/名称",
              empty["cardHidden"] and empty["dropHidden"] is False
              and empty["name"] == "" and empty["dest"] == "与源文件相同"
              and empty["startDisabled"], str(empty))

        # --------------------------------- 5. explicit dest survives edits
        h.drop([files["C"]])
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 1")
        h.js(f"window.__nextDest = {json.dumps(str(dirs['D_dir']))}; 'ok'")
        h.click("#c-dest")
        h.wait_js(f"document.querySelector('#c-dest-text').textContent.includes("
                  f"{json.dumps(dirs['D_dir'].name)})")
        h.drop([files["C2"]])
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 2")
        explicit = h.draft()
        check("显式选择 D 后添加输入仍使用 D",
              dirs["D_dir"].name in explicit["dest"], str(explicit))
        h.click('#c-list .file-row[data-idx="0"] .file-x')
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 1")
        after_remove = h.draft()
        check("显式选择 D 后删除输入仍使用 D",
              dirs["D_dir"].name in after_remove["dest"], str(after_remove))
        call_d, job_d = h.start(2)
        check("显式 D 请求 destDir 是 D",
              call_d["request"]["destDir"] == str(dirs["D_dir"]),
              str(call_d["request"]))
        done_d = h.wait_job(job_d)
        target_d = Path(call_d["response"]["target"])
        check("显式 D 产物真实落在 D",
              done_d["status"] == "done" and target_d.is_file()
              and target_d.parent == dirs["D_dir"], str(target_d))

        # ----------------------- 6. recompress ignores unrelated E draft
        h.navigate("compress")
        h.drop([files["E"]])
        h.wait_js("document.querySelector('#c-list .file-row b')?.title === 'draft.txt'")
        h.navigate("queue")
        h.wait_js(f"!!document.querySelector('[data-job=\"{job_b}\"]')")
        h.js(f"""(() => {{
          const card = document.querySelector('[data-job="{job_b}"]');
          const r = card.getBoundingClientRect();
          card.dispatchEvent(new MouseEvent('contextmenu', {{bubbles: true,
            cancelable: true, clientX: r.left + 30, clientY: r.top + 20}}));
          return true;
        }})()""")
        h.wait_js("[...document.querySelectorAll('.menu .menu-item')]"
                  ".some(x => x.textContent.includes('再次压缩这些文件'))")
        h.js("[...document.querySelectorAll('.menu .menu-item')]"
             ".find(x => x.textContent.includes('再次压缩这些文件')).click()")
        h.wait_js("document.querySelector('#view-compress').classList.contains('is-active')"
                  " && document.querySelector('#c-list .file-row b')?.title === 'second.txt'")
        redo = h.draft()
        check("再次压缩：只采用原任务 inputs，不继承 E",
              [r["name"] for r in redo["rows"]] == ["second.txt"]
              and redo["name"] == "second"
              and dirs["B_dir"].name in redo["dest"]
              and dirs["E_dir"].name not in redo["dest"], str(redo))
        call_r, job_r = h.start(3)
        check("再次压缩请求不携带 E 目录/无关输入",
              call_r["request"]["inputs"] == [str(files["B"])]
              and call_r["request"]["destDir"] == str(dirs["B_dir"]),
              str(call_r["request"]))
        done_r = h.wait_job(job_r)
        target_r = Path(call_r["response"]["target"])
        check("再次压缩产物落在 B 目录",
              done_r["status"] == "done" and target_r.is_file()
              and target_r.parent == dirs["B_dir"], str(target_r))

        # -------------------------- 7. two Finder inbox requests stay apart
        h.api("/jobs/clear", {})
        h.api("/settings", {"patch": {"serviceAutoStart": True}})
        h.page(h.token)
        h.api("/inbox", {"action": "compress", "paths": [str(files["F"])]})
        h.api("/inbox", {"action": "compress", "paths": [str(files["G"])]})
        h.wait_js("window.__compressCalls.length >= 2"
                  " && window.__compressCalls.every(c => c.status !== null)",
                  timeout=30)
        inbox_calls = h.js("window.__compressCalls") or []
        first, second = inbox_calls[0], inbox_calls[1]
        check("inbox 第一个请求 inputs/dest 正确",
              first["request"]["inputs"] == [str(files["F"])]
              and first["request"]["destDir"] == str(dirs["F_dir"]),
              str(first["request"]))
        check("inbox 第二个请求不混入第一个输入/目录",
              second["request"]["inputs"] == [str(files["G"])]
              and second["request"]["destDir"] == str(dirs["G_dir"]),
              str(second["request"]))
        inbox_jobs = [first["response"]["job"]["id"], second["response"]["job"]["id"]]
        for jid in inbox_jobs:
            h.wait_job(jid)
        check("inbox 两次任务均完成且产物在各自目录",
              Path(first["response"]["target"]).is_file()
              and Path(first["response"]["target"]).parent == dirs["F_dir"]
              and Path(second["response"]["target"]).is_file()
              and Path(second["response"]["target"]).parent == dirs["G_dir"])
        h.api("/settings", {"patch": {"serviceAutoStart": False}})

        # ------------------- 8. failed submit keeps draft and explicit choice
        h.page(h.token)
        h.navigate("compress")
        h.drop([files["C"]])
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 1")
        h.js("""(() => {
          const el = document.querySelector('#c-name');
          el.value = 'keep-me';
          el.dispatchEvent(new Event('input', {bubbles: true}));
          return true;
        })()""")
        missing = root / "missing-destination"
        h.js(f"window.__nextDest = {json.dumps(str(missing))}; 'ok'")
        h.click("#c-dest")
        h.wait_js(f"document.querySelector('#c-dest-text').textContent.includes('missing-destination')")
        failed_call = h.start_expect_failure(0)
        failed_draft = h.draft()
        check("提交失败保留输入、名称和显式目录",
              [r["name"] for r in failed_draft["rows"]] == ["alpha.txt"]
              and failed_draft["name"] == "keep-me"
              and "missing-destination" in failed_draft["dest"]
              and not failed_draft["startDisabled"], str(failed_draft))
        h.click("#c-clear")
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 0")
        time.sleep(0.9)   # ingest de-dupes an identical drop within 800ms

        # ---------------- 9. edits during delayed response are not wiped
        h.drop([files["C"]])
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 1")
        h.js("window.__compressGate = new Promise(r => { window.__releaseCompress = r; }); 'ok'")
        delayed_index = h.js("window.__compressCalls.length")
        h.click("#c-start")
        h.wait_js(f"window.__compressCalls.length > {delayed_index}")
        h.drop([files["C2"]])
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 2")
        h.js("window.__releaseCompress(); 'ok'")
        delayed_call = h._await_call(delayed_index)
        delayed_job = delayed_call["response"]["job"]["id"]
        h.wait_job(delayed_job)
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 1")
        delayed_draft = h.draft()
        h.wait_js(f"document.querySelector('#c-outpath').textContent.includes("
                  f"{json.dumps(dirs['C2_dir'].name)})")
        check("延迟响应期间的新编辑不被旧请求清理",
              [r["name"] for r in delayed_draft["rows"]] == ["beta.txt"]
              and delayed_draft["name"] == "beta"
              and dirs["C2_dir"].name in delayed_draft["dest"], str(delayed_draft))
        check("延迟请求本身只提交旧输入",
              delayed_call["request"]["inputs"] == [str(files["C"])]
              and delayed_call["request"]["destDir"] == str(dirs["C_dir"]),
              str(delayed_call["request"]))
        h.click("#c-clear")

        # ----------------- 10. ABA revisions: old compress response vs edits
        # Deterministic ordering: the old /api/compress is held by a gate through
        # clear + new draft + new manual name/destination, then released.
        h.page(h.token)
        h.drop([files["Old"]])
        h.wait_js("document.querySelector('#c-list .file-row b')?.title === 'old.txt'")
        h.set_name("old-manual")
        h.choose_dest(dirs["OldDest_dir"])
        h.js("window.__compressGate = new Promise(r => { window.__releaseCompress = r; }); 'ok'")
        old_index = h.js("window.__compressCalls.length")
        h.click("#c-start")
        h.wait_js(f"window.__compressCalls.length > {old_index}")
        h.click("#c-clear")
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 0")
        h.drop([files["New"]])
        h.wait_js("document.querySelector('#c-list .file-row b')?.title === 'new.txt'")
        h.set_name("new-manual")
        h.choose_dest(dirs["NewDest_dir"])
        h.js("window.__releaseCompress(); 'ok'")
        old_call = h._await_call(old_index)
        h.wait_job(old_call["response"]["job"]["id"])
        h.navigate("compress")
        aba = h.draft()
        check("延迟旧压缩响应：新输入保留",
              [r["name"] for r in aba["rows"]] == ["new.txt"], str(aba))
        check("延迟旧压缩响应：new-manual 保留",
              aba["name"] == "new-manual", aba["name"])
        check("延迟旧压缩响应：NewDest 保留",
              dirs["NewDest_dir"].name in aba["dest"], aba["dest"])
        h.click("#c-clear")
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 0")

        # --------------------- 11. stale /api/preflight (new draft wins)
        h.page(h.token)
        h.js("window.__preflightGate = new Promise(r => { window.__releasePreflight = r; }); 'ok'")
        pre_base = h.js("window.__preflightCalls.length")
        h.drop([files["OldPre"]])
        h.wait_js(f"window.__preflightCalls.length > {pre_base}")
        h.click("#c-clear")
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 0")
        h.drop([files["NewPre"]])
        h.wait_js("document.querySelector('#c-list .file-row b')?.title === 'new-pre.txt'")
        h.wait_js(f"window.__preflightCalls.length > {pre_base + 1}"
                  f" && window.__preflightCalls[{pre_base + 1}].status !== null")
        h.wait_js(f"document.querySelector('#c-outpath').textContent"
                  f".includes({json.dumps(dirs['NewPre_dir'].name)})")
        new_pre_path = h.js("document.querySelector('#c-outpath').textContent")
        h.js("window.__releasePreflight(); 'ok'")
        h.wait_js(f"window.__preflightCalls[{pre_base}].status !== null")
        h.frames()
        after_pre = h.draft()
        check("旧 preflight 不覆盖新草稿输出路径",
              dirs["NewPre_dir"].name in after_pre["outPath"]
              and dirs["OldPre_dir"].name not in after_pre["outPath"],
              f"before={new_pre_path} after={after_pre['outPath']}")

        # -------- 12. same draft, format-only switch: older preflight ignored
        h.page(h.token)
        h.drop([files["NewPre"]])
        h.wait_js("document.querySelector('#c-list .file-row b')?.title === 'new-pre.txt'")
        h.wait_js("window.__preflightCalls.length >= 1"
                  " && window.__preflightCalls[0].status !== null")
        h.wait_js("document.querySelector('#c-outpath').textContent.endsWith('.7z')")
        fmt_base = h.js("window.__preflightCalls.length")
        h.js("window.__preflightGate = new Promise(r => { window.__releasePreflight = r; }); 'ok'")
        h.click('#c-format button[data-id="zip"]')
        h.wait_js(f"window.__preflightCalls.length > {fmt_base}")
        h.click('#c-format button[data-id="7z"]')
        h.wait_js(f"window.__preflightCalls.length > {fmt_base + 1}"
                  f" && window.__preflightCalls[{fmt_base + 1}].status !== null")
        h.wait_js("document.querySelector('#c-outpath').textContent.endsWith('.7z')")
        fmt_before = h.js("document.querySelector('#c-outpath').textContent")
        h.js("window.__releasePreflight(); 'ok'")
        h.wait_js(f"window.__preflightCalls[{fmt_base}].status !== null")
        h.frames()
        fmt_after = h.js("document.querySelector('#c-outpath').textContent")
        check("同代仅切换 format 时旧 preflight 也不能覆盖新结果",
              fmt_after == fmt_before and fmt_after.endswith(".7z"),
              f"before={fmt_before} after={fmt_after}")
        h.click("#c-clear")
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 0")

        # ---- 2c. T02: fresh/merge extract cancel copy, through real Chrome.
        # Two ordinary-level compress holders occupy both workers, so the
        # extract jobs stay queued deterministically and their cancel/retry
        # hints can be read without racing a fast extraction. Maximum-level
        # jobs are intentionally serialized and cannot provide this fixture.
        holders = []
        for index in (1, 2):
            hold_dir = dirs["H_dir"] / f"hold{index}"
            hold_dir.mkdir()
            holder_request = dict(call_a["request"])
            holder_request["destDir"] = str(hold_dir)
            holder_request["level"] = 4
            holder_request["name"] = "hold"
            status, body = h.api("/compress", holder_request)
            check(f"holder 压缩任务 {index} 已提交",
                  status == 200 and (body.get("job") or {}).get("id"),
                  f"{status} {body}")
            holders.append(body["job"]["id"])
        for job_id in holders:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if (h.job(job_id) or {}).get("status") == "running":
                    break
                time.sleep(0.05)
        check("两个 worker 均被占用，后续解压任务会排队",
              all((h.job(job_id) or {}).get("status") == "running" for job_id in holders),
              str([(h.job(job_id) or {}).get("status") for job_id in holders]))

        status_f, fresh_body = h.api("/extract", {
            "path": str(files["zip_fresh"]), "destDir": str(dirs["H_dir"]),
            "onExists": "fresh", "overwrite": False})
        status_m, merge_body = h.api("/extract", {
            "path": str(files["zip_merge"]), "destDir": str(dirs["H_dir"]),
            "onExists": "merge", "overwrite": False})
        check("fresh/merge 解压任务已受理",
              status_f == 200 and status_m == 200
              and (fresh_body.get("job") or {}).get("id")
              and (merge_body.get("job") or {}).get("id"),
              f"{status_f} {fresh_body} / {status_m} {merge_body}")
        fresh_id = fresh_body["job"]["id"]
        merge_id = merge_body["job"]["id"]
        fresh_dest = Path(fresh_body["dest"])
        check("服务端创建任务时已预填 fresh/merge 模式",
              fresh_body["job"].get("mode") == "fresh"
              and merge_body["job"].get("mode") == "merge",
              f"fresh={fresh_body['job'].get('mode')} merge={merge_body['job'].get('mode')}")
        for job_id in (fresh_id, merge_id):
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                if (h.job(job_id) or {}).get("status") == "queued":
                    break
                time.sleep(0.05)
        check("worker 满时 fresh/merge 解压任务保持 queued",
              (h.job(fresh_id) or {}).get("status") == "queued"
              and (h.job(merge_id) or {}).get("status") == "queued",
              str([(h.job(job_id) or {}).get("status") for job_id in (fresh_id, merge_id)]))

        h.navigate("queue")
        h.wait_js(f"!!document.querySelector('[data-cancel=\"{merge_id}\"]')")
        fresh_hint = hint_of(f'[data-cancel="{fresh_id}"]')
        merge_hint = hint_of(f'[data-cancel="{merge_id}"]')
        check("fresh 解压取消文案准确（真实 Chrome）",
              fresh_hint and fresh_hint["title"] == FRESH_CANCEL_HINT
              and fresh_hint["aria"] == FRESH_CANCEL_HINT, str(fresh_hint))
        check("merge 解压取消文案说明合并/不可撤销（真实 Chrome）",
              merge_hint and merge_hint["title"] == MERGE_CANCEL_HINT
              and merge_hint["aria"] == MERGE_CANCEL_HINT, str(merge_hint))

        h.click(f'[data-cancel="{merge_id}"]')
        h.wait_job(merge_id)
        h.wait_js(f"!!document.querySelector('[data-retry=\"{merge_id}\"]')")
        merge_retry = hint_of(f'[data-retry="{merge_id}"]')
        check("merge 解压取消后可重试，重试文案说明覆盖边界（真实 Chrome）",
              merge_retry and merge_retry["title"] == MERGE_RETRY_HINT
              and merge_retry["aria"] == MERGE_RETRY_HINT, str(merge_retry))
        keep = dirs["H_dir"] / "extract-merge" / "keep.txt"
        check("merge 取消不删除既有文件",
              keep.is_file() and keep.read_text(encoding="utf-8") == "pre-existing keep\n",
              "keep.txt 丢失或被改写")

        h.api("/job/cancel", {"id": fresh_id})
        h.wait_job(fresh_id)
        h.wait_js(f"!!document.querySelector('[data-retry=\"{fresh_id}\"]')")
        fresh_retry = hint_of(f'[data-retry="{fresh_id}"]')
        check("fresh 解压取消后可重试，重试文案说明合并而非删除（真实 Chrome）",
              fresh_retry and fresh_retry["title"] == FRESH_RETRY_HINT
              and fresh_retry["aria"] == FRESH_RETRY_HINT, str(fresh_retry))
        check("fresh 解压未开始即取消，不创建目标目录",
              not fresh_dest.exists(), str(fresh_dest))

        before_retry_ids = set(h.js("window.__queueIds()") or [])
        h.js(f"""(() => {{
          document.querySelector('[data-retry="{merge_id}"]').click();
          return true;
        }})()""")
        h.wait_js("(document.querySelector('#toasts')?.textContent || '').includes('已按上次参数预填')")
        time.sleep(0.5)
        after_retry_ids = set(h.js("window.__queueIds()") or [])
        check("解压取消任务的重试只预填、不自动提交",
              after_retry_ids == before_retry_ids,
              str(sorted(after_retry_ids - before_retry_ids)))

        for job_id in holders:
            h.api("/job/cancel", {"id": job_id})
        for job_id in holders:
            h.wait_job(job_id)

        # ---- 2d. T02 running: the same hints on live jobs, plus the disk
        # rollback they promise.  Workers are free again, so each job really
        # enters `running`; force_queue_refresh asks the page to repaint the
        # queue with the app's own menu action, and the bulk fixtures keep
        # the job running long enough for real partial output to exist.
        def files_under(path):
            path = Path(path)
            if not path.is_dir():
                return set()
            return {p.relative_to(path) for p in path.rglob("*") if p.is_file()}

        running_expected = {"fresh": FRESH_CANCEL_HINT,
                            "merge": MERGE_CANCEL_HINT}

        def running_cancel(kind):
            archive = files[f"zip_running_{kind}"]
            dest = dirs["H_dir"] / f"bulk-{kind}"
            baseline = files_under(dest)
            status, body = h.api("/extract", {
                "path": str(archive), "destDir": str(dirs["H_dir"]),
                "onExists": kind,
                # merge: request overwrite so the same-name entry really
                # replaces the pre-existing victim file while still running.
                "overwrite": "overwrite" if kind == "merge" else False})
            check(f"running {kind} 解压任务已受理",
                  status == 200 and (body.get("job") or {}).get("id")
                  and body.get("dest") == str(dest), f"{status} {body}")
            job_id = body["job"]["id"]
            h.wait_job(job_id, terminal=False, timeout=60)
            h.navigate("queue")
            h.force_queue_refresh()
            h.wait_js(f"!!document.querySelector('[data-cancel=\"{job_id}\"]')", timeout=15)
            deadline = time.monotonic() + 20
            produced = set()
            while time.monotonic() < deadline:
                produced = files_under(dest) - baseline
                if produced:
                    break
                time.sleep(0.02)
            if kind == "merge":
                victim = dest / "victim.txt"
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    if victim.is_file() and victim.read_bytes() == b"new content\n":
                        break
                    time.sleep(0.02)
                live = h.job(job_id) or {}
                check("running merge：同名旧文件已被完整覆盖且任务仍在运行",
                      victim.is_file()
                      and victim.read_bytes() == b"new content\n"
                      and live.get("status") == "running",
                      f"status={live.get('status')} "
                      f"content={victim.read_bytes()[:24]!r}")
            live = h.job(job_id) or {}
            check(f"running {kind}：取消时任务仍在运行且已解出部分文件",
                  live.get("status") == "running" and bool(produced),
                  f"status={live.get('status')} produced={len(produced)}")
            hint = hint_of(f'[data-cancel="{job_id}"]')
            check(f"running {kind} 解压取消文案与回滚语义一致（真实 Chrome）",
                  hint and hint["title"] == running_expected[kind]
                  and hint["aria"] == running_expected[kind], str(hint))
            h.click(f'[data-cancel="{job_id}"]')
            gone = h.wait_job(job_id)
            check(f"running {kind} 取消后状态为 cancelled 且保存 mode",
                  gone["status"] == "cancelled" and gone.get("mode") == kind,
                  str({k: gone.get(k) for k in ("status", "mode")}))
            if kind == "fresh":
                check("running fresh 取消删除本次创建的目标目录",
                      not dest.exists(), str(dest))
            else:
                keep = dest / "keep.txt"
                other = dest / "other-task" / "output.bin"
                victim = dest / "victim.txt"
                check("running merge 取消不恢复已被覆盖的旧内容",
                      victim.is_file()
                      and victim.read_bytes() == b"new content\n",
                      f"content={victim.read_bytes()[:24]!r}")
                remain = files_under(dest)
                check("running merge 取消只删除本次新增文件，既有/其他任务产物保留",
                      keep.is_file()
                      and keep.read_text(encoding="utf-8") == "pre-existing keep\n"
                      and other.is_file()
                      and other.read_text(encoding="utf-8") == "other\n"
                      and remain == baseline,
                      f"remain={sorted(str(p) for p in remain)[:6]} n={len(remain)}")

        for kind in ("fresh", "merge"):
            running_cancel(kind)

        # ---- 13. UI-RETRY-001: retry must keep the ORIGINAL destination dir.
        # Source dir (A_dir) and destination dir (RetryDest_dir) are different on
        # purpose: the old fixture put both in A_dir, so a regression that fell
        # back to the source directory could not be told apart from a correct
        # prefill.  The destination is asserted BEFORE “开始压缩” is clicked, so
        # an unfixed build never writes a product into the source directory.
        h.navigate("compress")
        h.click("#c-clear")
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 0")
        h.drop([files["A"]])
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 1")
        h.click('#c-format button[data-id="7z"]')
        h.js("""(() => {
          const el = document.querySelector('#c-level');
          el.value = String(%d);
          el.dispatchEvent(new Event('input', {bubbles: true}));
          return el.value;
        })()""" % ZSTD_LEVEL)
        h.choose_dest(dirs["RetryDest_dir"])
        call_x, job_x = h.start()
        check("重试场景：请求 destDir 是独立输出目录",
              call_x["request"]["destDir"] == str(dirs["RetryDest_dir"])
              and call_x["request"]["inputs"] == [str(files["A"])],
              str(call_x["request"]))
        deadline = time.monotonic() + 45
        running_x = None
        while time.monotonic() < deadline:
            running_x = h.job(job_x)
            if (running_x and running_x["status"] == "running"
                    and running_x["percent"] > 0):
                break
            time.sleep(0.05)
        check("重试场景：任务真实运行后才取消",
              running_x and running_x["status"] == "running"
              and running_x["percent"] > 0,
              f"status={running_x and running_x['status']} "
              f"pct={running_x and running_x['percent']}")
        h.navigate("queue")
        h.wait_js(f"!!document.querySelector('[data-cancel=\"{job_x}\"]')")
        h.click(f'[data-cancel="{job_x}"]')
        cancelled_x = h.wait_job(job_x)
        check("重试场景：任务进入 cancelled",
              cancelled_x["status"] == "cancelled", cancelled_x["status"])
        original_x = h.job(job_x)
        # For a compress job destPath is the destination directory itself.
        original_dest_dir = original_x["destPath"]

        h.wait_js(f"!!document.querySelector('[data-retry=\"{job_x}\"]')")
        before_retry_x = set(h.js("window.__queueIds()") or [])
        pre_base_x = h.js("window.__preflightCalls.length")
        h.js(f"""(() => {{
          document.querySelector('[data-retry="{job_x}"]').click();
          return true;
        }})()""")
        h.wait_js("(document.querySelector('#toasts')?.textContent || '')"
                  ".includes('已按上次参数预填')")
        h.wait_js(f"window.__preflightCalls.length > {pre_base_x}"
                  f" && window.__preflightCalls[{pre_base_x}].status !== null",
                  timeout=20)
        time.sleep(0.6)
        after_retry_x = set(h.js("window.__queueIds()") or [])
        check("重试场景：预填不自动新增任务",
              after_retry_x == before_retry_x,
              str(sorted(after_retry_x - before_retry_x)))
        prefill_call = h.js(f"window.__preflightCalls[{pre_base_x}]")
        prefill_dest = (prefill_call or {}).get("request", {}).get("destDir")
        draft_x = h.draft()
        prefill_format = h.js("""(() => {
          const b = document.querySelector('#c-format [aria-checked="true"]');
          return b ? b.dataset.id : null;
        })()""")
        prefill_level = h.js("document.querySelector('#c-level').value")
        dest_preserved = (prefill_dest == original_dest_dir
                          == str(dirs["RetryDest_dir"]))
        check("重试预填保留原任务输出目录（提交前）",
              dest_preserved,
              f"prefill={prefill_dest} original={original_dest_dir}")
        check("重试预填的界面目录不是源文件目录",
              draft_x["dest"].endswith(dirs["RetryDest_dir"].name)
              and dirs["A_dir"].name not in draft_x["dest"],
              draft_x["dest"])
        check("重试预填保留原输入、格式和级别",
              [r["name"] for r in draft_x["rows"]] == ["first.bin"]
              and prefill_format == call_x["request"]["format"] == "7z"
              and prefill_level == str(ZSTD_LEVEL)
              and call_x["request"]["level"] == ZSTD_LEVEL,
              f"rows={[r['name'] for r in draft_x['rows']]} "
              f"format={prefill_format} level={prefill_level}")

        if dest_preserved:
            # Only a correct prefill may be submitted; otherwise the archive
            # would land in the source directory.
            h.start()
            h.navigate("queue")
            new_x = None
            extra_x = []
            deadline = time.monotonic() + 30
            while time.monotonic() < deadline:
                extra_x = [jid for jid in (h.js("window.__queueIds()") or [])
                           if jid not in before_retry_x]
                if extra_x:
                    new_x = extra_x[0]
                    break
                time.sleep(0.05)
            check("重试场景：确认后只新增一个任务",
                  new_x is not None and len(extra_x) == 1, str(extra_x))
            if new_x is not None:
                retried_x = h.wait_job(new_x)
                check("重试任务仍使用原输出目录",
                      retried_x["status"] == "done"
                      and retried_x["destPath"] == original_x["destPath"]
                      and retried_x["inputs"] == original_x["inputs"],
                      f"status={retried_x['status']} dest={retried_x['destPath']}")
                check("重试产物真实落在原输出目录",
                      bool(retried_x["outputs"])
                      and Path(retried_x["outputs"][0]).is_file()
                      and Path(retried_x["outputs"][0]).parent == dirs["RetryDest_dir"],
                      str(retried_x["outputs"]))
        else:
            print("  skip  预填目录错误：未点击「开始压缩」，避免把产物写入源目录",
                  flush=True)
        h.navigate("compress")
        h.click("#c-clear")
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 0")

        # ---- 14. UI-RETRY-001 compat: a request without destDir still falls
        # back to the automatic source directory after a retry prefill.
        status_nd, body_nd = h.api("/compress", {
            "inputs": [str(files["A"])], "name": "no-dest", "format": "7z",
            "level": 5})
        check("无 destDir 的任务已受理",
              status_nd == 200 and (body_nd.get("job") or {}).get("id"),
              f"{status_nd} {body_nd}")
        job_nd = body_nd["job"]["id"]
        h.api("/job/cancel", {"id": job_nd})
        cancelled_nd = h.wait_job(job_nd)
        check("无 destDir 的任务进入 cancelled",
              cancelled_nd["status"] == "cancelled", cancelled_nd["status"])
        h.navigate("queue")
        h.wait_js(f"!!document.querySelector('[data-retry=\"{job_nd}\"]')")
        pre_base_nd = h.js("window.__preflightCalls.length")
        h.js(f"""(() => {{
          document.querySelector('[data-retry="{job_nd}"]').click();
          return true;
        }})()""")
        h.wait_js("(document.querySelector('#toasts')?.textContent || '')"
                  ".includes('已按上次参数预填')")
        h.wait_js(f"window.__preflightCalls.length > {pre_base_nd}"
                  f" && window.__preflightCalls[{pre_base_nd}].status !== null",
                  timeout=20)
        nd_call = h.js(f"window.__preflightCalls[{pre_base_nd}]")
        nd_dest = (nd_call or {}).get("request", {}).get("destDir")
        check("原任务无输出目录时重试仍使用默认源目录",
              nd_dest == str(dirs["A_dir"]), str(nd_dest))
        h.navigate("compress")
        h.click("#c-clear")
        h.wait_js("document.querySelectorAll('#c-list .file-row').length === 0")

        # ---- 15. UI-RETRY-002: a failed 校验 job must not offer a retry entry
        # it cannot honour; the remove action has to stay.
        invalid = root / "invalid-archive.zip"
        invalid.write_bytes(b"this is deliberately not a zip archive\n" * 64)
        status_t, body_t = h.api("/test", {"path": str(invalid)})
        check("无效 ZIP 的校验任务已受理",
              status_t == 200 and (body_t.get("job") or {}).get("id"),
              f"{status_t} {body_t}")
        job_t = body_t["job"]["id"]
        failed_t = h.wait_job(job_t)
        check("校验任务真实失败（error）",
              failed_t["status"] == "error" and failed_t["kind"] == "test",
              f"status={failed_t['status']} kind={failed_t['kind']}")
        h.navigate("queue")
        h.wait_js(f"!!document.querySelector('[data-job=\"{job_t}\"]')", timeout=30)
        card_t = h.js(f"window.__jobCard({json.dumps(job_t)})")
        check("失败校验任务不显示重试入口",
              bool(card_t) and not card_t["retry"], str(card_t))
        check("失败校验任务仍可移除",
              bool(card_t) and card_t["remove"], str(card_t))
        card_x = h.js(f"window.__jobCard({json.dumps(job_x)})")
        check("已取消压缩任务仍保留重试入口（未误伤支持重试的任务）",
              bool(card_x) and card_x["retry"], str(card_x))

        # PAR2 jobs share the same queue but retryPrefill only implements
        # compress/extract.  A malformed index gives a deterministic real error.
        invalid_par2 = root / "invalid-recovery.zip"
        shutil.copyfile(files["zip_fresh"], invalid_par2)
        Path(str(invalid_par2) + ".par2").write_bytes(b"not a PAR2 recovery index\n")
        status_p, body_p = h.api("/par2/verify", {"path": str(invalid_par2)})
        check("损坏 PAR2 的校验任务已受理",
              status_p == 200 and (body_p.get("job") or {}).get("id"),
              f"{status_p} {body_p}")
        job_p = body_p["job"]["id"]
        failed_p = h.wait_job(job_p)
        check("PAR2 任务真实失败（error / kind=par2）",
              failed_p["status"] == "error" and failed_p["kind"] == "par2",
              f"status={failed_p['status']} kind={failed_p['kind']}")
        h.navigate("queue")
        h.wait_js(f"!!document.querySelector('[data-job=\"{job_p}\"]')", timeout=30)
        card_p = h.js(f"window.__jobCard({json.dumps(job_p)})")
        check("失败 PAR2 任务不显示重试入口",
              bool(card_p) and not card_p["retry"], str(card_p))
        check("失败 PAR2 任务仍可移除",
              bool(card_p) and card_p["remove"], str(card_p))

        # Unknown kinds cannot be submitted through the API.  Evaluate the exact
        # action functions served by this instance, without reimplementing their
        # condition, to cover missing/malformed kind and both terminal statuses.
        with h.opener.open(
                f"http://127.0.0.1:{h.port}/app.js?t={h.token}", timeout=20) as response:
            served_js = response.read().decode("utf-8")
        helpers = served_js[served_js.index("const esc ="):served_js.index("const UNITS")]
        actions = served_js[served_js.index("function retryHint"):
                            served_js.index("function makeJobEl")]
        matrix = h.js(helpers + "\n" + actions + """\n(() => {
          const kinds = ['test', 'par2', 'compress', 'extract', 'TEST', '', undefined];
          const out = [];
          for (const status of ['error', 'cancelled']) for (const kind of kinds) {
            const html = jobActions({id: 'matrix', kind, status, outputs: [],
              destPath: '', srcPath: '', result: {}});
            out.push({kind: kind === undefined ? '<undefined>' : kind || '<empty>',
              status, retry: html.some(x => x.includes('data-retry'))});
          }
          return out;
        })()""")
        wrong = [row for row in matrix
                 if row["retry"] != (row["kind"] in ("compress", "extract"))]
        check("重试动作矩阵仅压缩/解压可重试，PAR2 和未知 kind 均隐藏",
              not wrong, str(wrong or matrix))
        return not check.failed
    finally:
        try:
            for job in h.jobs():
                if job["status"] in ("queued", "running"):
                    h.api("/job/cancel", {"id": job["id"]})
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if not [j for j in h.jobs() if j["status"] in ("queued", "running")]:
                    break
                time.sleep(0.05)
            h.api("/jobs/clear", {})
            h.api("/settings", {"patch": {"serviceAutoStart": False}})
        except Exception:
            pass
        try:
            if h.ws is not None:
                h.ws.close()
        except Exception:
            pass
        try:
            if h.proc is not None:
                h.proc.terminate()
                try:
                    h.proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    h.proc.kill()
                    h.proc.wait(timeout=10)
        except Exception:
            pass
        shutil.rmtree(profile, ignore_errors=True)
        shutil.rmtree(root, ignore_errors=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port-file", required=True)
    args = parser.parse_args()
    started = time.monotonic()
    try:
        ok = run(args.port_file)
    except Exception:
        traceback.print_exc()
        ok = False
    print(f"compress-draft: {time.monotonic() - started:.1f}s")
    print(f"{check.ok} passed, {check.fail} failed")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
