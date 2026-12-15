from __future__ import annotations

import json
import os
from pathlib import Path
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import patch
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))

from arca import engine, server
from arca.settings import Settings
import cdp
from menu_test import UI, api


class ExtractListTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(prefix="arca-extract-list-")
        cls.root = Path(cls.tmp.name)
        cls.addClassCleanup(cls.tmp.cleanup)
        cls.engine = engine.Engine()
        for count in (800, 805):
            with zipfile.ZipFile(cls.root / f"{count}.zip", "w") as archive:
                for n in range(count - 60):
                    archive.writestr(f"file-{n:04}.txt", b"abc")
                for n in range(60):
                    archive.writestr(f"dir-{n:04}/", b"")
        # 1200 条：最后一条 deep/needle-1199.txt，用于验证窗口渲染与跨窗口键盘。
        with zipfile.ZipFile(cls.root / "1200.zip", "w") as archive:
            for n in range(1199):
                archive.writestr(f"file-{n:04}.txt", b"abc")
            archive.writestr("deep/needle-1199.txt", b"abc")
        with zipfile.ZipFile(cls.root / "empty.zip", "w"):
            pass
        # 批量入口不得绕过既有深度与目录数×条目数预算。
        with zipfile.ZipFile(cls.root / "deep.zip", "w") as archive:
            archive.writestr("a/b/c/d/e/f/deep.txt", b"deep")
        with zipfile.ZipFile(cls.root / "product-cap.zip", "w") as archive:
            for directory in range(1001):
                parent = f"dir-{directory:04}"
                archive.writestr(f"{parent}/", b"")
                for n in range(20):
                    archive.writestr(f"{parent}/file-{n:02}.txt", b"abc")
        # 嵌套 ZIP：目录半选/文件例外/clearedAll 在浏览↔平铺往返后 payload 一致。
        with zipfile.ZipFile(cls.root / "nested.zip", "w") as archive:
            archive.writestr("a.txt", b"a")
            archive.writestr("b.txt", b"b")
            archive.writestr("dir/", b"")
            archive.writestr("dir/c.txt", b"c")
            archive.writestr("dir/sub/", b"")
            archive.writestr("dir/sub/d.txt", b"d")
        # 裸 .tar.zst：可完整列举，但 single stream 没有逐条定位语义，禁止搜索。
        with tarfile.open(cls.root / "plain.tar", "w") as tar:
            payload = b"inside\n"
            info = tarfile.TarInfo("inside.txt")
            info.size = len(payload)
            import io
            tar.addfile(info, io.BytesIO(payload))
        subprocess.run([cls.engine.zstd, "-q", "-f", str(cls.root / "plain.tar"),
                        "-o", str(cls.root / "stream.tar.zst")], check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        # Task 5：可选“压缩后大小”列的真实格式样本。
        # ZIP 必须区分压缩与存储：deflate 的空文件仍占 2 字节元数据，
        # 只有 STORED 的空文件才是真正的 0 字节 compress_size。
        for name, method in (("deflate-empty.zip", zipfile.ZIP_DEFLATED),
                             ("stored-empty.zip", zipfile.ZIP_STORED)):
            with zipfile.ZipFile(cls.root / name, "w", method) as archive:
                archive.writestr("empty.txt", b"")
                archive.writestr("normal.txt", b"a" * 100)
        # 7Z solid 与非 solid：展示层必须靠 info.solid 区分，不能只看条目 packed。
        # 样本与取证脚本一致：空文件、随机文件、可压缩文件与目录；两个文件的
        # 7Z 不会真的写成 solid 归档，必须用多条目样本。
        (cls.root / "seven-empty.txt").write_bytes(b"")
        (cls.root / "seven-random.bin").write_bytes(os.urandom(4096))
        (cls.root / "seven-second.txt").write_bytes(b"second file content " * 300)
        (cls.root / "seven-text.txt").write_bytes(b"0123456789abcdef" * 650)
        (cls.root / "seven-dir").mkdir()
        for name, mode in (("nonsolid.7z", "off"), ("solid.7z", "on")):
            subprocess.run([cls.engine.zz, "a", "-t7z", f"-ms={mode}",
                            str(cls.root / name), "seven-empty.txt", "seven-random.bin",
                            "seven-second.txt", "seven-text.txt", "seven-dir/"],
                           cwd=cls.root, check=True,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        # 裸 .zst：packed 是整条流的物理大小，可以展示真实值。
        (cls.root / "bare.txt").write_bytes(b"bare stream payload\n")
        subprocess.run([cls.engine.zstd, "-q", "-f", str(cls.root / "bare.txt"),
                        "-o", str(cls.root / "single.zst")], check=True,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        (cls.root / "broken.zip").write_bytes(b"not an archive")
        (cls.root / "secret.txt").write_text("secret fixture")
        subprocess.run([cls.engine.zz, "a", "-t7z", "-pfixture-password", "-mhe=on",
                        str(cls.root / "locked.7z"), "secret.txt"], cwd=cls.root,
                       check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        # 仅数据加密（无 -mhe 的 7z、AES 加密 ZIP）：目录无需密码即可列举，
        # “验证”必须实际解密数据后才允许报“密码正确”。
        for name, args in (
                ("dataonly.7z", ["-t7z"]),
                ("dataonly.zip", ["-tzip", "-mem=AES256"]),
        ):
            subprocess.run([cls.engine.zz, "a", *args, "-pfixture-password",
                            str(cls.root / name), "secret.txt"], cwd=cls.root,
                           check=True, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        cls.ctx = server.AppContext(cls.engine, Settings(), str(ROOT / "src/arca/web"))
        cls.ctx.settings.patch({"checkEngineUpdates": False})
        cls.service = server.Server(cls.ctx)
        cls.service.start()
        cls.addClassCleanup(cls.service.httpd.server_close)
        cls.addClassCleanup(cls.service.stop)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        cls.proc, cls.ws = cdp.launch(port, str(cls.root / "chrome"))
        cls.addClassCleanup(cls.stop_browser)
        cls.ui = UI(cls.ws)
        cls.ws.call("Page.enable")
        cls.ws.call("Page.navigate", {"url": f"http://127.0.0.1:{cls.service.port}/index.html?t={cls.ctx.token}"})
        deadline = time.monotonic() + 20
        while not cls.ui.js("document.querySelector('[data-nav=extract]')?.click(); !!document.querySelector('#view-extract.is-active') && typeof window.__arcaDrop === 'function'"):
            if time.monotonic() >= deadline:
                raise AssertionError("real extract navigation never became interactive")
            time.sleep(.1)
        print("UI READY: real extract navigation active and native drop hook installed")

    @classmethod
    def stop_browser(cls):
        cls.ws.close()
        cls.proc.terminate()
        cls.proc.wait(timeout=10)

    def load(self, fixture, expected):
        path = self.root / f"{self._testMethodName}-{fixture}"
        shutil.copyfile(self.root / fixture, path)
        # 上一个用例真实启动的抽取任务可能仍在跑；它完成时会把视图切到任务页，
        # 之后所有焦点断言都会在不可见容器上失败。等所有任务结束、视图稳定后再进入。
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            jobs = api(self.service.port, self.ctx.token, "/jobs").get("jobs", [])
            if not [j for j in jobs if j.get("status") in ("queued", "running")]:
                break
            time.sleep(.1)
        time.sleep(.25)
        self.ui.js("(() => { if (document.querySelector('.sheet-ask'))"
                   " document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));"
                   " return true; })()")
        self.ui.js("(() => { if (!document.querySelector('#view-extract')"
                   ".classList.contains('is-active')) "
                   "document.querySelector('[data-nav=\"extract\"]').click();"
                   " return true; })()")
        self.ui.js(f"window.__arcaDrop([{json.dumps(str(path))}]); true")
        deadline = time.monotonic() + 20
        while not self.ui.js(f"document.querySelector('#x-name').textContent === {json.dumps(path.name)} && document.querySelector('#x-table').textContent.includes({json.dumps(expected)})"):
            if time.monotonic() >= deadline:
                diag = self.ui.js("({name: document.querySelector('#x-name').textContent, err: document.querySelector('#x-error').textContent, table: document.querySelector('#x-table').textContent.slice(0,200)})")
                self.fail(f"archive DOM never settled: {fixture} diag={diag}")
            time.sleep(.1)
        # 前一个用例真实启动的抽取任务完成后会把视图切到任务页；这里复位到解压页，
        # 以免后续布局断言在 display:none 的容器上测量。
        self.ui.js("(() => { const v = document.querySelector('#view-extract');"
                   " if (!v.classList.contains('is-active'))"
                   " document.querySelector('[data-nav=\"extract\"]').click();"
                   " return true; })()")
        return api(self.service.port, self.ctx.token, "/inspect", {"path": str(path)})["info"] if fixture != "broken.zip" else None

    def snapshot(self):
        return self.ui.js("""(() => {
          const button = document.querySelector('#x-show-all');
          const table = document.querySelector('#x-table').closest('table');
          const rows = [...document.querySelectorAll('#x-table tr[data-entry]')];
          const shown = (node) => getComputedStyle(node).display !== 'none';
          const headCount = [...table.querySelectorAll('thead th')].filter(shown).length;
          return {paths: rows.map(e => e.dataset.entry),
            rows: rows.length,
            rowcount: table.getAttribute('aria-rowcount'),
            columns: rows.every(e => [...e.children].filter(shown).length === headCount),
            visible: getComputedStyle(button).display !== 'none', label: button.textContent,
            hint: document.querySelector('#x-more').textContent,
            text: document.querySelector('#x-table').textContent,
            disabled: document.querySelector('#x-start').disabled};
        })()""")

    @staticmethod
    def fmt_size(n):
        """与 app.js fmtSize 同口径的期望值计算，避免测试里写死格式。"""
        units = ["B", "KB", "MB", "GB", "TB"]
        value = float(n)
        i = 0
        while value >= 1024 and i < len(units) - 1:
            value /= 1024.0
            i += 1
        if i == 0:
            text = str(int(round(value)))
        else:
            text = f"{value:.0f}" if value >= 100 else f"{value:.1f}"
        return f"{text} {units[i]}"

    def packed_state(self):
        """读取“压缩后大小”列/开关/占位行的真实 DOM 状态。"""
        return self.ui.js("""(() => {
          const table = document.querySelector('#x-table').closest('table');
          const toggle = document.querySelector('#x-packed-toggle');
          const heads = [...table.querySelectorAll('thead th')];
          const packedHead = heads.find(th => th.classList.contains('packedcol'));
          const rows = [...document.querySelectorAll('#x-table tr[data-entry]')];
          const visibleCells = (tr) => [...tr.children]
            .filter(td => getComputedStyle(td).display !== 'none').length;
          return {
            hasToggle: !!toggle,
            toggleVisible: !!toggle && getComputedStyle(toggle).display !== 'none',
            pressed: toggle ? toggle.getAttribute('aria-pressed') : null,
            label: toggle ? toggle.textContent.trim() : null,
            tableClass: table.classList.contains('show-packed'),
            headVisible: packedHead ? getComputedStyle(packedHead).display !== 'none' : false,
            headText: packedHead ? packedHead.textContent.trim() : null,
            headScope: packedHead ? packedHead.getAttribute('scope') : null,
            headAlign: packedHead ? getComputedStyle(packedHead).textAlign : null,
            headers: heads.filter(th => getComputedStyle(th).display !== 'none')
              .map(th => th.textContent.trim()),
            visibleColumns: rows.length ? visibleCells(rows[0]) : null,
            packedCells: rows.map(tr => {
              const td = tr.querySelector('td.packedcol');
              return td ? td.textContent.trim() : null;
            }),
            spacerColspans: [...document.querySelectorAll('#x-table tr.virtual-spacer td')]
              .map(td => Number(td.getAttribute('colspan'))),
          };
        })()""")

    def rows_cells(self):
        return self.ui.js("""[...document.querySelectorAll('#x-table tr[data-entry]')].map(tr => {
          const packed = tr.querySelector('td.packedcol');
          return {path: tr.dataset.entry,
            size: tr.children[2].textContent.trim(),
            packed: packed ? packed.textContent.trim() : null};
        })""")

    def placeholder_colspan(self):
        return self.ui.js("""(() => {
          const tr = document.querySelector('#x-table tr:not([data-entry]):not(.virtual-spacer)');
          const td = tr && tr.querySelector('td[colspan]');
          return td ? Number(td.getAttribute('colspan')) : null;
        })()""")

    def toggle_packed(self):
        self.ui.js("document.querySelector('#x-packed-toggle').click(); true")

    def install_inspect_gate(self):
        """只拦 /api/inspect 并继续转发：用于观察 loading 占位行的列数。"""
        self.ui.js("""(() => {
          window.__nativeFetchInspect = window.fetch.bind(window);
          window.__inspectPending = [];
          window.fetch = (input, options = {}) => {
            const url = typeof input === 'string' ? input : input.url;
            if (!url.includes('/api/inspect')) return window.__nativeFetchInspect(input, options);
            return new Promise((resolve, reject) => {
              options.signal?.addEventListener('abort', () =>
                reject(new DOMException('Aborted', 'AbortError')), { once: true });
              window.__inspectPending.push({
                release: () => window.__nativeFetchInspect(input, options).then(resolve, reject),
              });
            });
          };
          return true;
        })()""")

    def release_inspect(self):
        return self.ui.js("""(() => {
          const pending = (window.__inspectPending || []).splice(0);
          for (const p of pending) p.release();
          return pending.length;
        })()""")

    def restore_inspect(self):
        self.ui.js("""(() => {
          if (window.__nativeFetchInspect) {
            window.fetch = window.__nativeFetchInspect;
            window.__nativeFetchInspect = null;
          }
          window.__inspectPending = [];
          return true;
        })()""")

    def expand(self):
        self.ui.js("document.querySelector('#x-show-all').click(); true")
        self.wait_for("(() => { const n = document.querySelectorAll('#x-table tr[data-entry]').length;"
                      " return n > 0 && n <= 80; })()", timeout=20)
        result = self.snapshot()
        self.assertGreater(result["rows"], 0)
        self.assertLessEqual(result["rows"], 80)
        self.assertFalse(result["visible"])
        self.assertTrue(result["columns"])
        return result

    def wait_for(self, expression, timeout=15, message=""):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.ui.js(expression):
                return
            time.sleep(.05)
        self.fail(message or f"timeout waiting for: {expression}")

    def entry_rows(self):
        return self.ui.js("[...document.querySelectorAll('#x-table tr[data-entry]')]"
                          ".map(e => e.dataset.entry)")

    def search_open(self):
        self.ui.js("document.querySelector('#x-search-open').click(); true")
        self.wait_for("!document.querySelector('#x-search-row').classList.contains('hidden')",
                      timeout=10)

    def search_type(self, value):
        self.ui.js("(() => { const i = document.querySelector('#x-search-input'); "
                   "i.value = " + json.dumps(value) + "; "
                   "i.dispatchEvent(new Event('input', {bubbles: true})); return true; })()")
        time.sleep(0.35)

    def filter_text(self):
        return self.ui.js("document.querySelector('#x-filter-count').textContent")

    def install_extract_capture(self):
        """包装真实 fetch 并继续转发：记录每个 /api/extract 请求 body。"""
        self.ui.js("""(() => {
          window.__extractRequests = [];
          window.__nativeFetch2 = window.fetch.bind(window);
          window.fetch = (input, init) => {
            try {
              const url = typeof input === 'string' ? input : input.url;
              if (url.includes('/api/extract')) {
                window.__extractRequests.push(JSON.parse(init.body));
              }
            } catch (_) {}
            return window.__nativeFetch2(input, init);
          };
          return true;
        })()""")

    def extract_requests(self):
        return self.ui.js("window.__extractRequests || []")

    def restore_extract_capture(self):
        self.ui.js("(() => { if (window.__nativeFetch2) {"
                   " window.fetch = window.__nativeFetch2; window.__nativeFetch2 = null; }"
                   " return true; })()")

    def click_start_wait(self):
        self.ui.js("document.querySelector('#x-start').click(); true")
        self.wait_for("(window.__extractRequests || []).length === 1", timeout=30)
        return self.extract_requests()[0]

    def capture_start(self):
        """真实点击开始解压，捕获实际 /api/extract body 后继续转发。"""
        self.install_extract_capture()
        try:
            return self.click_start_wait()
        finally:
            self.restore_extract_capture()

    def settle_extract_job(self):
        """等真实抽取任务结束再进入下一用例，避免任务完成事件切走解压页造成串扰。"""
        # A captured fetch can precede enqueue; wait for its response before polling jobs.
        self.wait_for("!document.querySelector('#x-panel .actionbar[aria-busy=true]')", timeout=30)
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            jobs = api(self.service.port, self.ctx.token, "/jobs").get("jobs", [])
            if not [j for j in jobs if j.get("status") in ("queued", "running")]:
                break
            time.sleep(.1)
        self.ui.js("""(() => {
          const v = document.querySelector('#view-extract');
          if (!v.classList.contains('is-active'))
            document.querySelector('[data-nav="extract"]').click();
          return true;
        })()""")
        self.wait_for("document.querySelector('#view-extract').classList.contains('is-active')")

    def remove_output(self, fixture):
        """清掉该用例上一次真实抽取产生的同名目标目录，避免“已存在”对话框串场。"""
        shutil.rmtree(self.root / f"{self._testMethodName}-{Path(fixture).stem}",
                      ignore_errors=True)

    def selection_label(self):
        return self.ui.js("document.querySelector('#x-sel-count').textContent")

    def fixture_path(self, fixture):
        return str(self.root / f"{self._testMethodName}-{fixture}")

    def install_entries_gate(self):
        self.ui.js("""(() => {
          window.__nativeFetch = window.fetch.bind(window);
          window.__entriesMode = 'hold';
          window.__entriesCalls = [];
          window.__entriesPending = [];
          window.fetch = (url, options = {}) => {
            if (url !== '/api/entries') return window.__nativeFetch(url, options);
            const body = JSON.parse(options.body || '{}');
            window.__entriesCalls.push(body);
            if (window.__entriesMode === 'native') return window.__nativeFetch(url, options);
            return new Promise((resolve, reject) => {
              options.signal?.addEventListener('abort', () =>
                reject(new DOMException('Aborted', 'AbortError')), { once: true });
              window.__entriesPending.push({
                path: body.path,
                release: async () => {
                  try {
                    if (window.__entriesMode === 'fail500') {
                      resolve(new Response('stub failure', { status: 500 }));
                    } else if (window.__entriesMode === 'okfalse') {
                      resolve(new Response(JSON.stringify({ ok: false, error: 'stub entries failure' }),
                                           { status: 200 }));
                    } else {
                      resolve(await window.__nativeFetch(url, options));
                    }
                  } catch (err) { reject(err); }
                },
              });
            });
          };
          return true;
        })()""")

    def restore_fetch(self):
        self.ui.js("""(() => {
          if (window.__nativeFetch) {
            window.fetch = window.__nativeFetch;
            window.__nativeFetch = null;
          }
          window.__entriesMode = 'native';
          window.__entriesPending = [];
          return true;
        })()""")

    def set_entries_mode(self, mode):
        self.ui.js(f"window.__entriesMode = {json.dumps(mode)}; true")

    def release_entries(self, path):
        return self.ui.js("""(() => {
          const list = window.__entriesPending || [];
          const i = list.findIndex((p) => p.path === %s);
          if (i < 0) return false;
          const [p] = list.splice(i, 1);
          p.release();
          return true;
        })()""" % json.dumps(path))

    def entries_calls(self):
        return self.ui.js("window.__entriesCalls || []")

    @staticmethod
    def ordered(info):
        return [e["path"] for e in info["entries"] if e["isDir"]] + [e["path"] for e in info["entries"] if not e["isDir"]]

    def test_batch_sheet_requires_consent_and_preserves_options(self):
        self.ui.js("""(() => {
          document.querySelector('[data-nav=extract]').click();
          window.__batchFetch = window.fetch;
          window.__batchRequests = [];
          window.fetch = (url, init) => {
            if (url !== '/api/extract') return window.__batchFetch(url, init);
            window.__batchRequests.push(JSON.parse(init.body));
            return Promise.resolve(new Response(JSON.stringify({ok:true,job:{id:'batch'}})));
          };
          document.activeElement.blur();
          window.__arcaDrop(['/alpha/a.zip','/beta/b.7z']);
          return true;
        })()""")
        try:
            self.wait_for("document.querySelectorAll('.batch-sheet li').length === 2")
            self.assertTrue(self.ui.js("document.activeElement.closest('.batch-sheet') !== null"))
            self.ui.js("""document.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',metaKey:true}));
                document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'})); true""")
            self.wait_for("!document.querySelector('.batch-sheet')")
            self.assertEqual(self.ui.js("window.__batchRequests"), [])
            self.assertIn(self.ui.js("document.activeElement.id"), ('drop-x', 'x-change'))
            self.ui.js("document.querySelector('#btn-theme').focus(); true")
            self.ui.js("window.__arcaDrop(['/one/<i>.zip','/two/b.7z','/two/x.txt']); true")
            self.wait_for("document.querySelectorAll('.batch-sheet li').length === 2")
            self.assertTrue(self.ui.js("""(() => {
              const q = id => document.getElementById(id);
              if (document.querySelector('.batch-sheet i') || q('batch-over').value !== 'rename'
                  || q('batch-folder').getAttribute('aria-checked') !== 'true') return false;
              for (const [id, title] of [['batch-pick', '解压到'], ['batch-folder', '为每个压缩包创建独立文件夹']]) {
                const name = q(q(id).getAttribute('aria-labelledby'));
                const hint = q(q(id).getAttribute('aria-describedby'));
                if (!name || name.textContent !== title || !hint?.textContent
                    || hint.getAttribute('aria-live') !== 'polite' || name.contains(hint)) return false;
              }
              const over = q('batch-over'), overwrite = over.querySelector('[value="overwrite"]');
              over.value = 'overwrite'; q('batch-folder').click();
              if (!overwrite.disabled || over.value !== 'rename') return false;
              q('batch-folder').click();
              if (overwrite.disabled || over.value !== 'rename') return false;
              q('batch-folder').click(); over.value = 'skip';
              q('batch-over').dispatchEvent(new Event('change'));
              const btn = q('batch-start'); btn.click(); btn.click(); return true;
            })()"""))
            self.wait_for("window.__batchRequests.length === 2")
            self.assertEqual(self.ui.js("document.activeElement.id"), 'btn-theme')
            self.assertEqual(self.ui.js("window.__batchRequests"), [
                {"path": path, "destDir": str(Path(path).parent), "autoFolder": False, "overwrite": "skip"}
                for path in ('/one/<i>.zip', '/two/b.7z')])
            self.ui.js("document.activeElement.blur(); window.__arcaDrop(['/c.zip','/d.zip']); true")
            self.wait_for("!!document.querySelector('#batch-start')")
            self.ui.js("document.querySelector('#batch-start').focus(); true")
            self.ui.key('Enter', 'Enter', 13)
            probe = """(() => {
              const el = document.activeElement;
              let reached = false;
              const listener = e => { reached = true; e.stopImmediatePropagation(); };
              el.addEventListener('keydown', listener, true);
              el.dispatchEvent(new KeyboardEvent('keydown',{key:'Enter',cancelable:true}));
              el.removeEventListener('keydown', listener, true);
              return reached;
            })()"""
            self.assertFalse(self.ui.js(probe))
            self.wait_for("window.__batchRequests.length === 4")
            time.sleep(.4)
            self.assertTrue(self.ui.js(probe))
        finally:
            self.ui.js("""window.fetch = window.__batchFetch; delete window.__batchFetch;
                document.querySelector('#batch-cancel')?.click();
                document.querySelector('[data-nav=extract]').click(); true""")

    def test_800_entries_expand_and_directories(self):
        info = self.load("800.zip", "dir-0059")
        self.assertEqual(len(info["entries"]), 800)
        self.assertEqual(info["entriesTruncated"], 0)
        first = self.snapshot()
        self.assertEqual(first["paths"], self.ordered(info)[:200])
        self.assertTrue(first["columns"])
        self.assertTrue(first["visible"])
        self.assertEqual(first["label"], "显示全部 800 条")
        self.assertEqual(sum(p.startswith("dir-") for p in first["paths"]), 60)
        result = self.expand()
        self.assertEqual(result["paths"][0], "dir-0000")
        self.assertIn("共 800 条", result["hint"])
        self.assertEqual(result["rowcount"], "801")
        print("REAL HTTP/DOM: 800 ZIP entries, initial 200 includes all 60 directories; expanded view is windowed (<=80 rows), four columns intact, button hidden")

    def test_windowed_rendering_and_spacers(self):
        self.load("1200.zip", "file-0000")
        result = self.expand()
        self.assertLessEqual(result["rows"], 80)
        self.assertIn("共 1200 条", result["hint"])
        first = self.ui.js("""(() => {
          const table = document.querySelector('#x-table').closest('table');
          const rows = [...document.querySelectorAll('#x-table tr[data-entry]')];
          const spacers = [...document.querySelectorAll('#x-table tr.virtual-spacer')];
          const total = rows.reduce((s, r) => s + r.getBoundingClientRect().height, 0)
            + spacers.reduce((s, r) => s + r.getBoundingClientRect().height, 0);
          return {count: rows.length, first: rows[0].dataset.entry,
            firstIndex: rows[0].getAttribute('aria-rowindex'),
            rowcount: table.getAttribute('aria-rowcount'),
            rowHeight: rows[0].getBoundingClientRect().height,
            spacerCount: spacers.length,
            spacersHidden: spacers.every((r) => r.getAttribute('aria-hidden') === 'true'),
            spacerEntries: spacers.reduce((s, r) => s + r.querySelectorAll('[data-entry]').length, 0),
            total};
        })()""")
        self.assertEqual(first["first"], "file-0000.txt")
        self.assertEqual(first["firstIndex"], "2")
        self.assertEqual(first["rowcount"], "1201")
        self.assertAlmostEqual(first["rowHeight"], 32, delta=1.5)
        self.assertEqual(first["spacerCount"], 2)
        self.assertTrue(first["spacersHidden"])
        self.assertEqual(first["spacerEntries"], 0)
        self.assertAlmostEqual(first["total"], 1200 * 32, delta=60)

        def scroll_to(expr):
            self.ui.js("(() => { const w = document.querySelector('#x-table-wrap');"
                       f" {expr}; w.dispatchEvent(new Event('scroll')); return true; }})()")
        scroll_to("w.scrollTop = w.scrollHeight")
        self.wait_for("document.querySelector('#x-table').textContent.includes('deep/needle-1199.txt')", timeout=10)
        bottom = self.ui.js("""(() => {
          const rows = [...document.querySelectorAll('#x-table tr[data-entry]')];
          return {rows: rows.length, last: rows[rows.length - 1].dataset.entry,
            paths: rows.map((r) => r.dataset.entry)};
        })()""")
        self.assertEqual(bottom["last"], "deep/needle-1199.txt")
        self.assertLessEqual(bottom["rows"], 80)
        for _ in range(2):
            scroll_to("w.scrollTop = 0")
            self.wait_for("(() => { const r = document.querySelector('#x-table tr[data-entry]');"
                          " return r && r.dataset.entry === 'file-0000.txt'; })()", timeout=10)
            scroll_to("w.scrollTop = w.scrollHeight")
            self.wait_for("document.querySelector('#x-table').textContent.includes('deep/needle-1199.txt')", timeout=10)
            rows = self.ui.js("[...document.querySelectorAll('#x-table tr[data-entry]')].map((r) => r.dataset.entry)")
            self.assertLessEqual(len(rows), 80)
            self.assertEqual(len(rows), len(set(rows)))
        scroll_to("w.scrollTop = 0")
        self.wait_for("(() => { const r = document.querySelector('#x-table tr[data-entry]');"
                      " return r && r.dataset.entry === 'file-0000.txt'; })()", timeout=10)
        top = self.ui.js("""(() => ({
          first: document.querySelector('#x-table tr[data-entry]').dataset.entry,
          checked: document.querySelector('#x-table tr[data-entry] .row-sel').checked,
        }))()""")
        self.assertEqual(top["first"], "file-0000.txt")
        self.assertTrue(top["checked"])
        print("REAL HTTP/DOM: 1200 entries => windowed DOM (<=80 rows), two spacers keep logical height, bottom entry reachable, repeated scrolling bounded")

    def test_virtual_resize_preserves_row_focus(self):
        self.load('1200.zip', 'file-0000')
        self.expand()
        rows = "document.querySelectorAll('#x-table tr[data-entry]')"
        self.ui.js("document.querySelector('#x-table-wrap').style.cssText = "
                   "'height:180px;min-height:180px;max-height:180px'; true")
        self.wait_for(f"{rows}.length < 22")
        target = self.ui.js(f"(() => {{const row = {rows}[2]; "
                            "row.focus({preventScroll:true}); return row.dataset.entry;})()")
        self.ui.js("document.querySelector('#x-table-wrap').style.cssText = "
                   "'height:560px;min-height:560px;max-height:560px'; true")
        self.wait_for(f"{rows}.length >= 25")
        self.assertEqual(self.ui.js('document.activeElement.dataset.entry'), target)
        self.assertEqual(self.ui.js("document.querySelector('#x-table-wrap').scrollTop"), 0)

    def test_scroll_updates_footer_range(self):
        # 真实缺陷：窗口滚到底部、最后一行已可见，但 #x-more 仍停在顶部
        # 区间（如“显示 1–18/1200 条”）。窗口变化必须同步页脚，且只更新
        # 文字、不重建被聚焦的行。
        self.load("1200.zip", "file-0000")
        self.expand()
        self.assertIn("/1200 条", self.snapshot()["hint"])
        self.ui.js("(() => { const w = document.querySelector('#x-table-wrap');"
                   " w.scrollTop = w.scrollHeight; w.dispatchEvent(new Event('scroll')); return true; })()")
        self.wait_for("document.querySelector('#x-table').textContent.includes('deep/needle-1199.txt')", timeout=10)
        self.wait_for("document.querySelector('#x-more').textContent.includes('–1200/1200 条')", timeout=10)
        last = self.ui.js("""(() => {
          const rows = [...document.querySelectorAll('#x-table tr[data-entry]')];
          const tr = rows[rows.length - 1];
          tr.focus({ preventScroll: true });
          window.__footerRow = tr;
          return tr.dataset.entry;
        })()""")
        self.assertEqual(last, "deep/needle-1199.txt")
        self.ui.js("(() => { const w = document.querySelector('#x-table-wrap');"
                   " w.dispatchEvent(new Event('scroll')); return true; })()")
        time.sleep(0.25)
        self.assertTrue(self.ui.js("document.activeElement === window.__footerRow"),
                        "更新页脚不得重建焦点行")
        self.assertIn("–1200/1200 条", self.snapshot()["hint"])
        self.ui.js("(() => { const w = document.querySelector('#x-table-wrap');"
                   " w.scrollTop = 0; w.dispatchEvent(new Event('scroll')); return true; })()")
        self.wait_for("(() => { const h = document.querySelector('#x-more').textContent;"
                      " return h.includes('显示 1–') && h.includes('/1200 条'); })()", timeout=10)
        top_hint = self.snapshot()["hint"]
        self.assertIn("显示 1–", top_hint)
        self.assertIn("/1200 条", top_hint)
        print("REAL HTTP/DOM: scrolling the 1200-entry window refreshes footer range without rebuilding the focused row")

    def test_keyboard_crosses_windows(self):
        self.load("1200.zip", "file-0000")
        self.expand()
        self.ui.js("(() => { const w = document.querySelector('#x-table-wrap');"
                   " w.scrollTop = 840 * 32; w.dispatchEvent(new Event('scroll')); return true; })()")
        self.wait_for("(() => { const r = document.querySelector('#x-table tr[data-entry]');"
                      " return r && Number(r.getAttribute('aria-rowindex')) > 800; })()", timeout=10)
        start = self.ui.js("""(() => {
          const rows = [...document.querySelectorAll('#x-table tr[data-entry]')];
          const tr = rows[rows.length - 1];
          tr.focus({ preventScroll: true });
          window.__crossRow = tr;
          return {path: tr.dataset.entry, index: Number(tr.getAttribute('aria-rowindex'))};
        })()""")
        self.assertIsNotNone(start)
        self.ui.js("document.activeElement.dispatchEvent(new KeyboardEvent('keydown',"
                   " {key: 'ArrowDown', bubbles: true, cancelable: true})); true")
        self.wait_for(f"document.activeElement.dataset.entry !== {json.dumps(start['path'])}", timeout=10)
        down = self.ui.js("""(() => ({path: document.activeElement.dataset.entry,
          index: Number(document.activeElement.getAttribute('aria-rowindex')),
          inTable: !!document.activeElement.closest('#x-table')}))()""")
        self.assertTrue(down["inTable"])
        self.assertEqual(down["index"], start["index"] + 1)
        self.ui.js("document.activeElement.dispatchEvent(new KeyboardEvent('keydown',"
                   " {key: 'ArrowUp', bubbles: true, cancelable: true})); true")
        self.wait_for(f"document.activeElement.dataset.entry === {json.dumps(start['path'])}", timeout=10)
        print("REAL HTTP/DOM: Arrow keys cross the windowed range, keep focus on a real row and step exactly one logical entry")

    def test_space_patches_selection_without_rebuilding_row(self):
        self.load("1200.zip", "file-0000")
        self.expand()
        before = self.ui.js("""(() => {
          const tr = document.querySelector('#x-table tr[data-entry]');
          tr.focus();
          window.__spaceRow = tr;
          return {path: tr.dataset.entry, selected: tr.getAttribute('aria-selected')};
        })()""")
        self.assertEqual(before["selected"], "true")
        self.ui.js("document.activeElement.dispatchEvent(new KeyboardEvent('keydown',"
                   " {key: ' ', bubbles: true, cancelable: true})); true")
        self.wait_for("document.querySelector('#x-sel-count').textContent.startsWith('已选 ')", timeout=10)
        self.assertNotEqual(self.selection_label(), "整包解压")
        after = self.ui.js("""(() => ({
          same: document.activeElement === window.__spaceRow,
          selected: document.querySelector('#x-table tr[data-entry]').getAttribute('aria-selected'),
          rows: document.querySelectorAll('#x-table tr[data-entry]').length}))()""")
        self.assertTrue(after["same"], "Space must not rebuild the focused row")
        self.assertEqual(after["selected"], "false")
        self.assertLessEqual(after["rows"], 80)
        print("REAL HTTP/DOM: Space toggles selection in place without replacing the focused row node")

    def test_new_archive_resets_expansion(self):
        self.load("800.zip", "dir-0059")
        self.expand()
        self.load("805.zip", "file-0000")
        result = self.snapshot()
        self.assertEqual(len(result["paths"]), 200)
        self.assertTrue(result["visible"])
        print("REAL HTTP/DOM: opening a new archive resets expanded 800 to initial 200")

    def test_backend_truncation_is_separate(self):
        info = self.load("805.zip", "file-0000")
        self.assertEqual(len(info["entries"]), 800)
        self.assertEqual(info["entriesTruncated"], 5)
        button = "document.querySelector('#x-start').textContent"
        self.assertEqual(self.ui.js(button), "解压整个归档⌘↵")
        self.assertEqual(self.snapshot()["label"], "加载完整目录")
        self.assertIn("另有 5 条未返回（后端列表上限）", self.snapshot()["hint"])
        self.ui.js("document.querySelector('#x-show-all').click(); true")
        self.wait_for("(() => { const n = document.querySelectorAll('#x-table tr[data-entry]').length;"
                      " return n > 0 && n <= 80 && document.querySelector('#x-more').textContent.includes('共 805 条'); })()", timeout=25)
        result = self.snapshot()
        self.assertIn("共 805 条", result["hint"])
        self.assertEqual(self.ui.js(button), "解压选中 805 项⌘↵")
        self.assertNotIn("后端列表上限", result["hint"])
        self.assertFalse(result["visible"])
        self.assertLessEqual(result["rows"], 80)
        print("REAL HTTP/DOM: 805 ZIP entries => initial 800 from inspect, expand materialized /api/entries, footer 共 805 条 and DOM rows bounded by 80")

    def test_truncated_archive_still_supports_partial_selection(self):
        # T5：后端 800 条上限不再关闭部分选择能力；完整层级由可恢复预检
        # 按需物化（/api/entries），表格本身仍只显示后端返回的那 800 条。
        info = self.load("805.zip", "file-0000")
        self.assertEqual(info["entriesTruncated"], 5)
        before = self.ui.js("""(() => ({
          toolsHidden: document.querySelector('#x-sel-tools').classList.contains('hidden'),
          count: document.querySelector('#x-sel-count').textContent,
          rows: document.querySelectorAll('#x-table tr[data-entry]').length,
        }))()""")
        self.assertFalse(before["toolsHidden"], "截断归档必须保留部分选择能力")
        self.assertEqual(before["count"], "整包解压")
        self.assertEqual(before["rows"], 200)

        self.ui.js("""(() => {
          const box = document.querySelector('#x-table tr[data-entry="file-0000.txt"] .row-sel');
          box.checked = false;
          box.dispatchEvent(new Event('change', { bubbles: true }));
          return true;
        })()""")
        deadline = time.monotonic() + 30
        count = ""
        while time.monotonic() < deadline:
            count = self.ui.js("document.querySelector('#x-sel-count').textContent")
            if count.startswith("已选 804 项"):
                break
            time.sleep(.1)
        self.assertTrue(count.startswith("已选 804 项"),
                        f"物化全量后应精确下发 804 项，实际：{count}")

        after = self.snapshot()
        self.assertEqual(len(after["paths"]), 200, "物化不得改变已渲染的行数")
        self.assertIn("共 805 条", after["hint"])
        self.assertNotIn("后端列表上限", after["hint"])
        self.assertEqual(len(after["paths"]), 200, "物化不得自动展开")
        print("REAL HTTP/DOM: 805 ZIP => selection stays available past the 800 cap, /api/entries materialized the full listing once, payload exact at 804 entries, table unchanged")

    def test_materialize_keeps_focused_row_and_updates_footer(self):
        # 真实缺陷：截断归档首次选择会走预检物化；物化完成后若重绘表格，
        # 焦点行会被替换、activeElement 落 BODY。这里锁住“不重建当前行”。
        self.load("805.zip", "file-0000")
        before = self.ui.js("""(() => {
          const tr = document.querySelector('#x-table tr[data-entry="dir-0000"]');
          tr.focus();
          window.__materializeRow = tr;
          return {path: tr.dataset.entry,
            rows: document.querySelectorAll('#x-table tr[data-entry]').length};
        })()""")
        self.assertEqual(before["path"], "dir-0000")
        self.assertEqual(before["rows"], 200)
        self.ui.js("document.activeElement.dispatchEvent(new KeyboardEvent('keydown',"
                   " {key: ' ', bubbles: true, cancelable: true})); true")
        self.wait_for("document.querySelector('#x-more').textContent.includes('共 805 条')", timeout=30)
        self.wait_for("document.querySelector('#x-sel-count').textContent.startsWith('已选 ')", timeout=10)
        after = self.ui.js("""(() => ({
          same: document.activeElement === window.__materializeRow,
          connected: !!(window.__materializeRow && window.__materializeRow.isConnected),
          path: document.activeElement && document.activeElement.dataset
            ? (document.activeElement.dataset.entry || '') : '',
          rows: document.querySelectorAll('#x-table tr[data-entry]').length,
          hint: document.querySelector('#x-more').textContent,
          label: document.querySelector('#x-sel-count').textContent}))()""")
        self.assertTrue(after["same"], "物化完整目录不得替换焦点行")
        self.assertTrue(after["connected"], "原焦点行必须仍在 DOM 中")
        self.assertEqual(after["path"], "dir-0000")
        self.assertEqual(after["rows"], 200, "物化不得自动展开")
        self.assertIn("共 805 条", after["hint"])
        self.assertNotIn("后端列表上限", after["hint"])
        self.assertTrue(after["label"].startswith("已选 "), after["label"])
        print("REAL HTTP/DOM: materializing a truncated archive keeps the focused row node and only refreshes footer/count")

    def test_full_load_progress_and_cancel(self):
        self.load("805.zip", "file-0000")
        before = self.snapshot()
        self.assertEqual(len(before["paths"]), 200)
        before_label = self.selection_label()
        self.install_entries_gate()
        try:
            self.ui.js("document.querySelector('#x-show-all').click(); true")
            self.wait_for("!document.querySelector('#x-entries-cancel').classList.contains('hidden')")
            mid = self.snapshot()
            self.assertEqual(len(mid["paths"]), 200)
            self.assertIn("正在读取完整目录", mid["hint"])
            self.assertEqual(self.selection_label(), before_label)
            self.ui.js("document.querySelector('#x-entries-cancel').click(); true")
            self.wait_for("document.querySelector('#x-entries-cancel').classList.contains('hidden')")
            self.assertEqual(len(self.entry_rows()), 200)
            self.assertNotIn("正在读取完整目录", self.snapshot()["hint"])
        finally:
            self.ui.js("document.querySelector('#x-entries-cancel').click(); true")
            self.release_entries(self.fixture_path("805.zip"))
            self.restore_fetch()
        print("REAL HTTP/DOM: expanding truncated archive shows inline progress + cancel, keeps the 200 inspect rows and selection")

    def test_cancel_discards_late_entries_response(self):
        self.load("805.zip", "file-0000")
        path = self.fixture_path("805.zip")
        self.install_entries_gate()
        try:
            self.ui.js("document.querySelector('#x-show-all').click(); true")
            self.wait_for("!document.querySelector('#x-entries-cancel').classList.contains('hidden')")
            self.ui.js("document.querySelector('#x-entries-cancel').click(); true")
            self.wait_for("document.querySelector('#x-entries-cancel').classList.contains('hidden')")
            self.release_entries(path)
            time.sleep(0.8)
            self.assertEqual(len(self.entry_rows()), 200)
            self.assertEqual(self.snapshot()["label"], "加载完整目录")
        finally:
            self.release_entries(path)
            self.restore_fetch()
        print("REAL HTTP/DOM: cancel aborts front-end request and a late 805-entry response never overwrites the 200-row view")

    def test_full_load_failure_keeps_state_and_retry_works(self):
        for mode in ("fail500", "okfalse"):
            with self.subTest(mode=mode):
                # 同一测试方法内两次 load 同一个路径时，DOM 等待条件会立刻
                # 成立；先切到另一个归档，确保第二次 load 真正完成。
                if mode != "fail500":
                    self.load("800.zip", "dir-0059")
                self.load("805.zip", "file-0000")
                path = self.fixture_path("805.zip")
                self.install_entries_gate()
                try:
                    self.set_entries_mode(mode)
                    self.ui.js("document.querySelector('#x-show-all').click(); true")
                    self.wait_for("!document.querySelector('#x-entries-cancel').classList.contains('hidden')")
                    self.release_entries(path)
                    self.wait_for("document.querySelector('#x-more').textContent.includes('读取完整目录失败')")
                    failed = self.snapshot()
                    self.assertEqual(len(failed["paths"]), 200)
                    self.assertEqual(self.selection_label(), "整包解压")
                    self.assertEqual(failed["label"], "加载完整目录")
                    self.set_entries_mode("native")
                    self.ui.js("document.querySelector('#x-show-all').click(); true")
                    self.wait_for("(() => { const n = document.querySelectorAll('#x-table tr[data-entry]').length;"
                                  " return n > 0 && n <= 80 && document.querySelector('#x-more').textContent.includes('共 805 条'); })()", timeout=25)
                    self.assertNotIn("读取完整目录失败", self.snapshot()["hint"])
                finally:
                    self.restore_fetch()
        print("REAL HTTP/DOM: HTTP 500 and {ok:false} keep rows/selection/count and are retryable to the full 805 rows")

    def test_stale_entries_from_archive_a_never_enter_b(self):
        self.load("805.zip", "file-0000")
        path_a = self.fixture_path("805.zip")
        self.install_entries_gate()
        try:
            self.ui.js("document.querySelector('#x-show-all').click(); true")
            self.wait_for("!document.querySelector('#x-entries-cancel').classList.contains('hidden')")
            self.load("800.zip", "dir-0059")
            self.assertEqual(len(self.entry_rows()), 200)
            self.release_entries(path_a)
            time.sleep(0.8)
            self.assertEqual(len(self.entry_rows()), 200)
            self.assertEqual(self.snapshot()["label"], "显示全部 800 条")
            self.assertIn("800.zip", self.ui.js("document.querySelector('#x-name').textContent"))
        finally:
            self.release_entries(path_a)
            self.restore_fetch()
        print("REAL HTTP/DOM: archive A's late entries response is discarded after archive B becomes current")

    def test_expand_and_precheck_share_one_entries_request(self):
        self.load("805.zip", "file-0000")
        path = self.fixture_path("805.zip")
        self.install_entries_gate()
        try:
            self.ui.js("document.querySelector('#x-show-all').click(); true")
            self.wait_for("!document.querySelector('#x-entries-cancel').classList.contains('hidden')")
            self.ui.js("""(() => {
              const box = document.querySelector('#x-table tr[data-entry="file-0000.txt"] .row-sel');
              box.checked = false;
              box.dispatchEvent(new Event('change', { bubbles: true }));
              return true;
            })()""")
            time.sleep(0.4)
            self.assertEqual(len(self.entries_calls()), 1)
            self.release_entries(path)
            self.wait_for("(() => { const n = document.querySelectorAll('#x-table tr[data-entry]').length;"
                          " return n > 0 && n <= 80 && document.querySelector('#x-more').textContent.includes('共 805 条'); })()", timeout=25)
            self.assertEqual(len(self.entries_calls()), 1)
        finally:
            self.release_entries(path)
            self.restore_fetch()
        print("REAL HTTP/DOM: expansion and selection precheck share one /api/entries request per archive/password context")

    def test_search_entry_only_after_complete_and_not_for_zstd(self):
        info = self.load("805.zip", "file-0000")
        self.assertEqual(info["entriesTruncated"], 5)
        self.assertTrue(self.ui.js("document.querySelector('#x-search-open')"
                                   ".classList.contains('hidden')"))
        self.expand()
        self.wait_for("!document.querySelector('#x-search-open').classList.contains('hidden')")
        self.load("stream.tar.zst", "inside.txt")
        self.assertTrue(self.ui.js("document.querySelector('#x-search-open')"
                                   ".classList.contains('hidden')"))
        self.load("1200.zip", "file-0000")
        self.assertTrue(self.ui.js("document.querySelector('#x-search-open')"
                                   ".classList.contains('hidden')"))
        print("REAL HTTP/DOM: search entry opens only after /api/entries materializes the complete list; tar.zst stays closed")

    def test_search_flat_mode_deep_match_empty_state_and_close(self):
        self.load("1200.zip", "file-0000")
        self.expand()
        self.search_open()
        self.wait_for("document.querySelector('#x-filter-count').textContent.includes('匹配 1200 项')")
        self.assertTrue(self.ui.js("document.activeElement === document.querySelector('#x-search-input')"))
        self.assertEqual(self.entry_rows()[0], "deep/needle-1199.txt")
        self.search_type("NEEDLE-1199")
        self.wait_for("(() => { const r = [...document.querySelectorAll('#x-table tr[data-entry]')];"
                      " return r.length === 1 && r[0].dataset.entry === 'deep/needle-1199.txt'; })()")
        self.assertIn("匹配 1 项", self.filter_text())
        self.assertIn("已选 1 项", self.filter_text())
        self.assertIn("筛选外仍选 1199 项", self.filter_text())
        self.search_type("no-such-entry")
        self.wait_for("document.querySelector('#x-table').textContent.includes('没有匹配项')")
        self.assertTrue(self.ui.js("!!document.querySelector('#x-search-clear')"))
        self.ui.js("(() => { const w = document.querySelector('#x-table-wrap');"
                   " w.scrollTop = w.scrollHeight; return true; })()")
        self.ui.js("document.querySelector('#x-search-clear').click(); true")
        self.wait_for("document.querySelector('#x-search-input').value === ''"
                      " && document.querySelectorAll('#x-table tr[data-entry]').length > 0")
        self.assertIn("匹配 1200 项", self.filter_text())
        self.ui.js("document.querySelector('#x-search-close').click(); true")
        self.wait_for("document.querySelector('#x-search-row').classList.contains('hidden')")
        self.assertEqual(self.entry_rows()[0], "file-0000.txt")
        self.assertEqual(self.ui.js("document.querySelector('#x-sel-all')"
                                    ".getAttribute('aria-label')"), "全选所有条目")
        self.assertEqual(self.ui.js("document.querySelector('#x-sel-all-btn')"
                                    ".textContent"), "全选")
        self.assertEqual(self.ui.js("document.querySelector('#x-table-wrap').scrollTop"), 0)
        print("REAL HTTP/DOM: temporary flat search matches full path case-insensitively, shows empty state/clear and returns to scrolled-to-top browse mode")

    def test_search_preserves_selection_outside_filter(self):
        self.load("805.zip", "file-0000")
        self.expand()
        self.ui.js("""(() => {
          const b = document.querySelector('#x-table tr[data-entry="dir-0000"] .row-sel');
          b.checked = false;
          b.dispatchEvent(new Event('change', {bubbles: true}));
          return true;
        })()""")
        self.wait_for("document.querySelector('#x-sel-count').textContent.startsWith('已选 804 项')",
                      timeout=30)
        self.search_open()
        self.search_type("dir-0059")
        self.wait_for("document.querySelector('#x-filter-count').textContent.includes('匹配 1 项')")
        self.assertIn("已选 1 项", self.filter_text())
        self.assertIn("筛选外仍选 803 项", self.filter_text())
        self.ui.js("document.querySelector('#x-search-close').click(); true")
        self.wait_for("document.querySelector('#x-search-row').classList.contains('hidden')")
        self.assertTrue(self.selection_label().startswith("已选 804 项"))
        print("REAL HTTP/DOM: filtering hides the exception file but keeps the outside-filter selection and reports it")

    def test_search_selection_roundtrip_payload(self):
        self.load("nested.zip", "a.txt")
        self.ui.js("""(() => {
          const tr = [...document.querySelectorAll('#x-table tr[data-entry]')]
            .find(r => r.dataset.entry === 'dir/c.txt');
          tr.querySelector('.row-sel').click();
          return true;
        })()""")
        self.wait_for("document.querySelector('#x-start').textContent.includes('解压选中 4 项')")
        self.search_open()
        self.search_type("a.txt")
        self.wait_for("document.querySelectorAll('#x-table tr[data-entry]').length === 1")
        self.ui.js("document.querySelector('#x-search-close').click(); true")
        self.wait_for("document.querySelector('#x-search-row').classList.contains('hidden')")
        body = self.capture_start()
        self.assertEqual(sorted(body["entries"]), ["a.txt", "b.txt", "dir/sub"])
        self.assertEqual(self.ui.js("document.querySelector('#x-sel-all-btn')"
                                    ".textContent"), "全选")

        # clearedAll 后从平铺批量选中一个匹配文件：payload 必须是单文件。
        self.load("805.zip", "file-0000")
        self.expand()
        self.ui.js("document.querySelector('#x-sel-clear').click(); true")
        self.wait_for("document.querySelector('#x-sel-count').textContent.includes('已选 0 项')")
        self.search_open()
        self.search_type("dir-0059")
        self.wait_for("document.querySelector('#x-filter-count').textContent.includes('匹配 1 项')")
        self.ui.js("document.querySelector('#x-sel-all').click(); true")
        self.wait_for("document.querySelector('#x-sel-count').textContent.includes('已选 1 项')")
        self.ui.js("document.querySelector('#x-search-close').click(); true")
        self.wait_for("document.querySelector('#x-search-row').classList.contains('hidden')")
        body2 = self.capture_start()
        self.assertEqual(body2["entries"], ["dir-0059"])
        print("REAL HTTP/DOM: half-selected subtree and clearedAll+matched selection survive browse/flat round trips; real /api/extract body keeps intent")

    def test_select_matched_directory_merge_and_limit(self):
        self.load("805.zip", "file-0000")
        self.expand()
        self.ui.js("document.querySelector('#x-sel-clear').click(); true")
        self.wait_for("document.querySelector('#x-sel-count').textContent.includes('已选 0 项')")
        self.search_open()
        self.search_type("dir-000")
        self.wait_for("document.querySelector('#x-filter-count').textContent.includes('匹配 10 项')")
        self.assertEqual(self.ui.js("document.querySelector('#x-sel-all')"
                                    ".getAttribute('aria-label')"), "选择所有匹配项")
        self.assertEqual(self.ui.js("document.querySelector('#x-sel-all-btn')"
                                    ".textContent"), "选择匹配项")
        self.ui.js("document.querySelector('#x-sel-all').click(); true")
        self.wait_for("document.querySelector('#x-sel-count').textContent.includes('已选 10 项')")
        self.assertIn("已选 10 项", self.filter_text())
        body = self.capture_start()
        self.assertEqual(sorted(body["entries"]), [f"dir-{i:04d}" for i in range(10)])

        # 1200 个独立文件匹配 → 一次下发的 payload 超 1000，整体拒绝。
        self.load("1200.zip", "file-0000")
        self.expand()
        self.ui.js("document.querySelector('#x-sel-clear').click(); true")
        self.search_open()
        self.search_type("file-")
        self.wait_for("document.querySelector('#x-filter-count').textContent.includes('匹配 1199 项')")
        self.ui.js("document.querySelector('#x-sel-all').click(); true")
        self.wait_for("document.querySelector('#toasts').textContent.includes('1000')")
        toast_text = self.ui.js("document.querySelector('#toasts').textContent")
        self.assertIn("可改选整个目录", toast_text)
        self.assertIn("已选 0 项", self.ui.js("document.querySelector('#x-sel-count').textContent"))
        self.assertFalse(self.ui.js("document.querySelector('#x-sel-all').checked"))
        print("REAL HTTP/DOM: matched directories merge into one payload; 1199 independent matches are rejected whole with intent unchanged")

    def test_select_matched_respects_depth_and_product_caps(self):
        self.install_extract_capture()
        try:
            for fixture, expected, query, matched, message, expand in (
                    ("deep.zip", "deep.txt", "deep.txt", "匹配 1 项",
                     "目录嵌套超过 5 层", False),
                    ("product-cap.zip", "dir-0000", "dir-0000/file-", "匹配 20 项",
                     "超出当前上限", True)):
                with self.subTest(fixture=fixture):
                    self.load(fixture, expected)
                    if expand:
                        self.expand()
                    self.ui.js("document.querySelector('#x-sel-clear').click(); true")
                    self.wait_for("document.querySelector('#x-sel-count').textContent.includes('已选 0 项')")
                    self.search_open()
                    self.search_type(query)
                    self.wait_for(f"document.querySelector('#x-filter-count').textContent.includes({json.dumps(matched)})")
                    self.ui.js("document.querySelector('#x-sel-all').click(); true")
                    self.wait_for(f"document.querySelector('#toasts').textContent.includes({json.dumps(message)})")
                    self.assertIn("已选 0 项", self.selection_label())
                    self.assertFalse(self.ui.js("document.querySelector('#x-sel-all').checked"),
                                     "拒绝后表头不得保持虚假的已选状态")
                    self.assertEqual(self.extract_requests(), [],
                                     "上限拒绝不得产生真实 /api/extract 请求")
        finally:
            self.restore_extract_capture()
        print("REAL HTTP/DOM: matched selection preserves depth/product caps, intent and zero extract requests")

    def test_whole_archive_request_omits_entries(self):
        self.load("800.zip", "dir-0059")
        self.install_extract_capture()
        try:
            self.assertEqual(self.extract_requests(), [], "非 /api/extract 操作不得产生抽取请求")
            body = self.click_start_wait()
        finally:
            self.restore_extract_capture()
            self.settle_extract_job()
        self.assertNotIn("entries", body)
        self.assertEqual(self.ui.js("document.querySelector('#x-sel-count')"
                                    ".textContent"), "整包解压")
        print("REAL HTTP/DOM: default whole-archive extract still omits entries; browse mode keeps 全选=整包 semantics")

    def test_flat_browse_roundtrip_payload_identical_and_no_extract_on_select(self):
        # browse 勾选 dir-0059，真实 /api/extract body 作为对照。
        self.load("805.zip", "file-0000")
        self.expand()
        self.assertIn("dir-0000", self.snapshot()["paths"])
        self.ui.js("document.querySelector('#x-sel-clear').click(); true")
        self.wait_for("document.querySelector('#x-sel-count').textContent.includes('已选 0 项')")
        self.ui.js("""(() => {
          const tr = [...document.querySelectorAll('#x-table tr[data-entry]')]
            .find(r => r.dataset.entry === 'dir-0000');
          tr.querySelector('.row-sel').click();
          return true;
        })()""")
        self.wait_for("document.querySelector('#x-sel-count').textContent.includes('已选 1 项')")
        self.install_extract_capture()
        try:
            self.assertEqual(self.extract_requests(), [])
            body_browse = self.click_start_wait()
        finally:
            self.restore_extract_capture()
            self.settle_extract_job()
            self.remove_output("805.zip")

        # 同一意图经 flat 搜索批量选中：批量选择/关闭搜索都不得发 /api/extract，
        # 真正点击后才产生与 browse 完全一致的 payload。
        self.load("805.zip", "dir-0000")
        self.expand()
        self.ui.js("document.querySelector('#x-sel-clear').click(); true")
        self.wait_for("document.querySelector('#x-sel-count').textContent.includes('已选 0 项')")
        self.install_extract_capture()
        try:
            self.search_open()
            self.search_type("dir-0000")
            self.wait_for("document.querySelector('#x-filter-count').textContent.includes('匹配 1 项')")
            self.ui.js("document.querySelector('#x-sel-all').click(); true")
            self.wait_for("document.querySelector('#x-sel-count').textContent.includes('已选 1 项')")
            self.assertEqual(self.extract_requests(), [], "批量选择不得触发 /api/extract")
            self.ui.js("document.querySelector('#x-search-close').click(); true")
            self.wait_for("document.querySelector('#x-search-row').classList.contains('hidden')")
            self.assertEqual(self.extract_requests(), [], "关闭搜索不得触发 /api/extract")
            body_flat = self.click_start_wait()
        finally:
            self.restore_extract_capture()
            self.settle_extract_job()
        self.assertEqual(body_flat, body_browse)
        self.assertEqual(body_flat["entries"], ["dir-0000"])
        print("REAL HTTP/DOM: browse/flat selection round trip yields identical /api/extract body; batch select issues no request")

    def test_search_focus_debounce_keyboard_and_close(self):
        self.load("1200.zip", "file-0000")
        self.expand()
        self.search_open()
        self.assertEqual(self.ui.js("document.activeElement.id"), "x-search-input")
        # 真实 input 事件 + debounce 更新：输入焦点不得被窗口重绘抢走。
        self.ui.js("""(() => {
          const i = document.querySelector('#x-search-input');
          i.focus();
          i.value = 'file-';
          i.dispatchEvent(new Event('input', {bubbles: true}));
          return true;
        })()""")
        self.wait_for("document.querySelector('#x-filter-count').textContent.includes('匹配 1199 项')")
        self.assertEqual(self.ui.js("document.activeElement.id"), "x-search-input")
        result = self.snapshot()
        self.assertLessEqual(result["rows"], 80, "计数不能靠 DOM 行数")
        self.assertIn("匹配 1199 项", self.filter_text())

        # 键盘在平铺窗口内移动：焦点保持在真实 data-entry 行上。
        self.ui.js("""(() => {
          const rows = [...document.querySelectorAll('#x-table tr[data-entry]')];
          rows[0].focus({preventScroll: true});
          return true;
        })()""")
        for _ in range(2):
            self.ui.js("document.activeElement.dispatchEvent("
                       "new KeyboardEvent('keydown', {key: 'ArrowDown', bubbles: true}))")
            time.sleep(0.15)
        self.assertEqual(self.ui.js("document.activeElement.dataset.entry"), "file-0002.txt")

        # 滚到窗口底部：页脚匹配数仍取完整匹配集合，不随 DOM 行数变化。
        self.ui.js("(() => { const w = document.querySelector('#x-table-wrap');"
                   " w.scrollTop = w.scrollHeight; return true; })()")
        time.sleep(0.3)
        self.assertIn("匹配 1199 项", self.filter_text())
        self.assertLessEqual(self.snapshot()["rows"], 80)
        self.assertIn("/1199 条", self.snapshot()["hint"])

        # 关闭搜索：回 browse、焦点落在搜索入口、query 与筛选统计清空。
        self.ui.js("document.querySelector('#x-search-close').click(); true")
        self.wait_for("document.querySelector('#x-search-row').classList.contains('hidden')")
        self.assertEqual(self.ui.js("document.activeElement.id"), "x-search-open")
        self.assertEqual(self.ui.js("document.querySelector('#x-search-input').value"), "")
        self.assertEqual(self.ui.js("document.querySelector('#x-filter-count').textContent"), "")
        print("REAL HTTP/DOM: debounce keeps input focus; flat keyboard crosses window; match count uses full set; close restores focus")

    def test_empty_hides_old_button(self):
        self.load("800.zip", "dir-0059")
        self.expand()
        info = self.load("empty.zip", "空归档")
        self.assertEqual(info["entries"], [])
        result = self.snapshot()
        self.assertEqual(result["paths"], [])
        self.assertFalse(result["visible"])
        self.assertEqual(result["hint"], "0 个文件 · 0 个文件夹")
        print("REAL HTTP/DOM: empty ZIP clears old rows and hides expansion button")

    def test_password_hides_old_button(self):
        self.load("800.zip", "dir-0059")
        self.expand()
        info = self.load("locked.7z", "目录已加密")
        self.assertTrue(info["needsPassword"])
        self.assertEqual(info["entries"], [])
        result = self.snapshot()
        self.assertEqual(result["paths"], [])
        self.assertFalse(result["visible"])
        self.assertTrue(result["disabled"])
        self.assertEqual(result["hint"], "文件列表已加密")
        print("REAL HTTP/DOM: actual 7zz header-encrypted archive clears old rows, hides expansion button and gates extraction")

    def test_password_verify_resets_search_without_internal_hook(self):
        # Task 4 收尾：密码上下文必须由真实搜索 UI 驱动；生产钩子已删除。
        self.assertIsNone(self.ui.js("typeof window.__arcaDirectoryContext === 'function'"
                                     " ? window.__arcaDirectoryContext : null"))
        # 先在可搜索归档里设置真实查询，确保待复位的是旧密码上下文。
        self.load("800.zip", "file-0000")
        self.expand()
        self.search_open()
        self.search_type("dir-0059")
        self.wait_for("document.querySelector('#x-filter-count').textContent.includes('匹配 1 项')")

        self.load("locked.7z", "目录已加密")
        self.assertTrue(self.ui.js("document.querySelector('#x-search-row')"
                                   ".classList.contains('hidden')"))
        self.assertEqual(self.ui.js("document.querySelector('#x-search-input').value"), "")
        self.ui.js("""(() => {
          const box = document.querySelector('#x-pw');
          box.value = 'fixture-password';
          box.dispatchEvent(new Event('input', {bubbles: true}));
          document.querySelector('#x-verify').click();
          return true;
        })()""")
        self.wait_for("document.querySelector('#x-table').textContent.includes('secret.txt')",
                      timeout=30)
        self.wait_for("!document.querySelector('#x-search-open').classList.contains('hidden')")
        # 验证密码后必须回到 browse/空 query：搜索行隐藏、输入为空、无筛选统计，列表是真实条目。
        self.assertTrue(self.ui.js("document.querySelector('#x-search-row')"
                                   ".classList.contains('hidden')"))
        self.assertEqual(self.ui.js("document.querySelector('#x-search-input').value"), "")
        self.assertEqual(self.filter_text(), "")
        self.assertEqual(self.ui.js("document.querySelector('#x-sel-all')"
                                    ".getAttribute('aria-label')"), "全选所有条目")
        self.ui.js("document.querySelector('#x-search-open').click(); true")
        self.wait_for("!document.querySelector('#x-search-row').classList.contains('hidden')")
        self.search_type("secret")
        self.wait_for("document.querySelector('#x-filter-count').textContent.includes('匹配 1 项')")
        self.ui.js("document.querySelector('#x-search-close').click(); true")
        self.wait_for("document.querySelector('#x-search-row').classList.contains('hidden')")
        print("REAL HTTP/DOM: real search query survives into locked archive; password verify resets mode/query/rows and reopens browse search")

    def test_directory_error_replaces_search_and_recovers(self):
        self.load('locked.7z', '目录已加密')

        def verify(value):
            self.ui.js(f"""(() => {{
              const box = document.querySelector('#x-pw');
              box.value = {json.dumps(value)};
              box.dispatchEvent(new Event('input', {{bubbles:true}}));
              document.querySelector('#x-verify').click();
              return true;
            }})()""")
            self.wait_for("!document.querySelector('#x-verify').disabled", timeout=30)

        verify('fixture-password')
        self.search_open()
        self.search_type('secret')
        self.wait_for("document.querySelector('#x-filter-count').textContent.includes('匹配 1 项')")
        verify('wrong-password')
        self.assertEqual(self.ui.js("document.querySelector('#x-error-text').textContent"),
                         '新密码未通过验证，请重新输入')
        self.wait_for("document.querySelector('#x-error-live').textContent === '新密码未通过验证，请重新输入'")
        self.assertTrue(self.ui.js("""document.querySelector('#x-error-live').role === 'alert'
            && !document.querySelector('#x-error').matches('[role],[aria-live]')
            && !document.querySelector('#x-pw-status').matches('[role],[aria-live]')"""))
        self.assertEqual(self.filter_text(), '')
        self.assertTrue(self.ui.js("""(() => {
          const q = id => document.getElementById(id);
          return q('x-error').offsetHeight > 0 && !q('x-search-open').offsetHeight
            && !q('x-search-row').offsetHeight && document.activeElement === q('x-pw')
            && q('x-error').getBoundingClientRect().bottom <= q('x-pw').getBoundingClientRect().top;
        })()"""))
        verify('fixture-password')
        self.assertTrue(self.ui.js("""!document.querySelector('#x-error').offsetHeight
          && document.querySelector('#x-search-open').offsetHeight > 0
          && document.querySelector('#x-table').textContent.includes('secret.txt')
          && !document.querySelector('#x-panel').classList.contains('directory-unavailable')"""))

    # ---- Task 5：默认隐藏的“压缩后大小”列（真实 HTTP/DOM） ----

    def test_packed_column_default_hidden_and_toggle_shows_zip_sizes(self):
        info = self.load("800.zip", "dir-0059")
        self.assertEqual(len(info["entries"]), 800)
        # 不写入任何持久设置：设置载荷里不得出现 packed 字段。
        settings = api(self.service.port, self.ctx.token, "/settings")["settings"]
        self.assertFalse([k for k in settings if "packed" in k.lower()],
                         "列显隐不得写入持久设置")
        before = self.packed_state()
        self.assertTrue(before["hasToggle"])
        self.assertTrue(before["toggleVisible"])
        self.assertEqual(before["pressed"], "false")
        self.assertEqual(before["label"], "显示压缩后大小")
        self.assertFalse(before["headVisible"])
        self.assertFalse(before["tableClass"])
        self.assertEqual(before["visibleColumns"], 4)
        self.assertEqual(before["headers"], ["", "名称", "大小", "修改时间"])
        self.assertTrue(self.snapshot()["columns"])
        # 未展开时只渲染首批 200 行，ARIA rowcount = 200 + 表头。
        self.assertEqual(self.snapshot()["rowcount"], "201")

        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        after = self.packed_state()
        self.assertTrue(after["toggleVisible"])
        self.assertEqual(after["pressed"], "true")
        self.assertEqual(after["label"], "隐藏压缩后大小")
        self.assertTrue(after["headVisible"])
        self.assertTrue(after["tableClass"])
        self.assertEqual(after["headText"], "压缩后大小")
        self.assertEqual(after["headScope"], "col")
        self.assertEqual(after["headAlign"], "right")
        self.assertEqual(after["headers"], ["", "名称", "大小", "压缩后大小", "修改时间"])
        self.assertEqual(after["visibleColumns"], 5)
        cells = {row["path"]: row for row in self.rows_cells()}
        self.assertEqual(cells["dir-0000"]["packed"], "—")
        self.assertEqual(cells["file-0000.txt"]["size"], "3 B")
        self.assertEqual(cells["file-0000.txt"]["packed"], "3 B")
        # 列显隐不得改变 ARIA 行口径。
        self.assertEqual(self.snapshot()["rowcount"], "201")
        self.assertEqual(self.ui.js("document.querySelector('#x-table tr[data-entry]')"
                                    ".getAttribute('aria-rowindex')"), "2")
        expanded = self.expand()
        self.assertEqual(expanded["rowcount"], "801")
        self.assertTrue(expanded["columns"])
        print("REAL HTTP/DOM: packed column hidden by default; toggle reveals real ZIP packed sizes, "
              "no persisted setting, ARIA row model unchanged")

    def test_packed_zip_empty_file_semantics_keep_real_compress_size(self):
        info = self.load("deflate-empty.zip", "empty.txt")
        by_path = {entry["path"]: entry for entry in info["entries"]}
        # deflate 的 0 字节文件 compress_size=2，不是缺失。
        self.assertEqual(by_path["empty.txt"]["packed"], 2)
        self.assertGreater(by_path["normal.txt"]["packed"], 0)
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        cells = {row["path"]: row for row in self.rows_cells()}
        self.assertEqual(cells["empty.txt"]["size"], "0 B")
        self.assertEqual(cells["empty.txt"]["packed"], "2 B")
        self.assertEqual(cells["normal.txt"]["packed"],
                         self.fmt_size(by_path["normal.txt"]["packed"]))

        stored = self.load("stored-empty.zip", "empty.txt")
        stored_by_path = {entry["path"]: entry for entry in stored["entries"]}
        # STORED 的 0 字节文件 compress_size=0 是真实值，必须显示 0 B。
        self.assertEqual(stored_by_path["empty.txt"]["packed"], 0)
        self.assertEqual(self.packed_state()["pressed"], "false")
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        cells = {row["path"]: row for row in self.rows_cells()}
        self.assertEqual(cells["empty.txt"]["size"], "0 B")
        self.assertEqual(cells["empty.txt"]["packed"], "0 B")
        self.assertEqual(cells["normal.txt"]["packed"],
                         self.fmt_size(stored_by_path["normal.txt"]["packed"]))
        print("REAL HTTP/DOM: deflate empty file shows 2 B, STORED empty file shows 0 B; "
              "no missing-value collapse")

    def test_packed_solid_7z_hidden_and_non_solid_7z_real(self):
        info = self.load("nonsolid.7z", "seven-text.txt")
        self.assertFalse(info["solid"])
        by_path = {entry["path"]: entry for entry in info["entries"]}
        self.assertEqual(by_path["seven-empty.txt"]["packed"], 0)
        self.assertGreater(by_path["seven-text.txt"]["packed"], 0)
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        cells = {row["path"]: row for row in self.rows_cells()}
        self.assertEqual(cells["seven-empty.txt"]["packed"], "0 B")
        self.assertEqual(cells["seven-text.txt"]["packed"],
                         self.fmt_size(by_path["seven-text.txt"]["packed"]))
        self.assertEqual(cells["seven-text.txt"]["size"], self.fmt_size(10400))
        self.assertEqual(cells["seven-dir"]["packed"], "—")

        solid = self.load("solid.7z", "seven-text.txt")
        self.assertTrue(solid["solid"])
        # 新归档回到默认隐藏。
        self.assertEqual(self.packed_state()["pressed"], "false")
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        state = self.packed_state()
        self.assertTrue(state["headVisible"])
        self.assertEqual(state["visibleColumns"], 5)
        self.assertEqual(len(state["packedCells"]), 5)
        self.assertTrue(all(cell == "—" for cell in state["packedCells"]),
                        state["packedCells"])
        cells = {row["path"]: row for row in self.rows_cells()}
        self.assertEqual(cells["seven-empty.txt"]["size"], "0 B")
        self.assertEqual(cells["seven-text.txt"]["size"], self.fmt_size(10400))
        print("REAL HTTP/DOM: solid 7Z shows — for every entry; "
              "non-solid 7Z shows real packed sizes")

    def test_packed_tar_zst_missing_but_bare_zst_real(self):
        info = self.load("stream.tar.zst", "inside.txt")
        self.assertEqual(info["type"], "tar.zst")
        # 后端对 tar.zst 条目硬编码 packed=0，展示层必须整体视为缺失。
        self.assertEqual(info["entries"][0]["packed"], 0)
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        state = self.packed_state()
        self.assertEqual(state["packedCells"], ["—"])
        self.assertEqual(self.rows_cells()[0]["size"],
                         self.fmt_size(info["entries"][0]["size"]))

        single = self.load("single.zst", "single")
        self.assertEqual(single["type"], "zst")
        self.assertTrue(single.get("single"))
        self.assertEqual(self.packed_state()["pressed"], "false")
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        row = self.rows_cells()[0]
        self.assertEqual(row["size"], self.fmt_size(single["entries"][0]["size"]))
        self.assertEqual(row["packed"], self.fmt_size(single["entries"][0]["packed"]))
        self.assertNotEqual(row["packed"], "—")
        print("REAL HTTP/DOM: tar.zst packed is missing (—); bare zst shows real stream size")

    def test_packed_toggle_preserves_focus_selection_and_extract_payload(self):
        self.load("805.zip", "dir-0000")
        self.expand()
        # 先把默认整包意图清空，再点选单个文件，得到可逐字节核对的最小 payload。
        self.ui.js("document.querySelector('#x-sel-clear').click(); true")
        self.wait_for("document.querySelector('#x-sel-count')"
                      ".textContent.includes('已选 0 项')")
        # 滚过 60 个目录行，真实点击一个文件行的复选框。
        self.ui.js("(() => { const w = document.querySelector('#x-table-wrap');"
                   " w.scrollTop = 60 * 32; return true; })()")
        self.wait_for("[...document.querySelectorAll('#x-table tr[data-entry]')]"
                      ".some(r => r.dataset.entry === 'file-0000.txt')")
        self.ui.js("""(() => {
          const row = [...document.querySelectorAll('#x-table tr[data-entry]')]
            .find(r => r.dataset.entry === 'file-0000.txt');
          row.querySelector('.row-sel').click();
          return true;
        })()""")
        self.wait_for("document.querySelector('#x-sel-count')"
                      ".textContent.includes('已选 1 项')")
        self.install_extract_capture()
        try:
            body_before = self.click_start_wait()
        finally:
            self.restore_extract_capture()
            self.settle_extract_job()
            self.remove_output("805.zip")

        # 切换列不得重建行：焦点节点、窗口、选择状态都必须原样保留。
        self.ui.js("""(() => {
          const row = [...document.querySelectorAll('#x-table tr[data-entry]')]
            .find(r => r.dataset.entry === 'file-0000.txt')
            || document.querySelector('#x-table tr[data-entry]');
          row.focus({preventScroll: true});
          window.__packedFocusRow = row;
          return true;
        })()""")
        focused = self.ui.js("document.activeElement.dataset.entry")
        rows_before = self.entry_rows()
        count_before = self.snapshot()["rowcount"]
        self.install_entries_gate()
        try:
            self.toggle_packed()
            self.wait_for("document.querySelector('#x-packed-toggle')"
                          ".getAttribute('aria-pressed') === 'true'")
            self.assertEqual(self.entries_calls(), [], "切换列不得重新请求目录")
        finally:
            self.restore_fetch()
        self.assertTrue(self.ui.js("document.activeElement === window.__packedFocusRow"))
        self.assertEqual(self.ui.js("document.activeElement.dataset.entry"), focused)
        self.assertEqual(self.entry_rows(), rows_before)
        self.assertEqual(self.snapshot()["rowcount"], count_before)
        self.assertLessEqual(self.snapshot()["rows"], 80)
        self.assertEqual(self.packed_state()["visibleColumns"], 5)
        self.assertTrue(self.ui.js("document.querySelector('#x-sel-count')"
                                   ".textContent.includes('已选 1 项')"))

        # 真实 /api/extract payload 与切换前逐字段一致。
        self.install_extract_capture()
        try:
            body_after = self.click_start_wait()
        finally:
            self.restore_extract_capture()
            self.settle_extract_job()
            self.remove_output("805.zip")
        self.assertEqual(body_after, body_before)
        print("REAL HTTP/DOM: toggling the column keeps focus node, window, selection and "
              "/api/extract payload byte-identical; no /api/entries reload")

    def test_packed_column_resets_on_new_archive_and_password_context(self):
        self.load("800.zip", "dir-0059")
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        info = self.load("empty.zip", "空归档")
        self.assertEqual(info["entries"], [])
        state = self.packed_state()
        self.assertEqual(state["pressed"], "false")
        self.assertFalse(state["headVisible"])
        self.assertTrue(state["toggleVisible"])
        self.assertEqual(self.placeholder_colspan(), 4)
        # 空态也能切列，占位行必须跟随统一列数。
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        self.assertEqual(self.placeholder_colspan(), 5)

        locked = self.load("locked.7z", "目录已加密")
        self.assertTrue(locked["needsPassword"])
        state = self.packed_state()
        self.assertEqual(state["pressed"], "false")
        self.assertFalse(state["headVisible"])
        self.assertEqual(self.placeholder_colspan(), 4)
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        self.assertEqual(self.placeholder_colspan(), 5)

        # 正确密码 = 新密码上下文：列回到默认隐藏。
        self.ui.js("""(() => {
          const box = document.querySelector('#x-pw');
          box.value = 'fixture-password';
          box.dispatchEvent(new Event('input', {bubbles: true}));
          document.querySelector('#x-verify').click();
          return true;
        })()""")
        self.wait_for("document.querySelector('#x-table').textContent.includes('secret.txt')",
                      timeout=30)
        self.wait_for("!document.querySelector('#x-search-open').classList.contains('hidden')")
        state = self.packed_state()
        self.assertEqual(state["pressed"], "false")
        self.assertFalse(state["headVisible"])
        self.assertFalse(state["tableClass"])
        self.assertEqual(state["visibleColumns"], 4)
        print("REAL HTTP/DOM: packed column resets to hidden on new archive and on password context; "
              "empty/locked placeholders follow the shared column count")

    def test_packed_column_hides_after_wrong_password_on_locked_archive(self):
        """R-03：错误密码验证失败后，锁定页不得残留 packed 列/开关状态。"""
        locked = self.load("locked.7z", "目录已加密")
        self.assertTrue(locked["needsPassword"])
        state = self.packed_state()
        self.assertEqual(state["pressed"], "false")
        self.assertTrue(state["toggleVisible"])
        self.assertFalse(state["headVisible"])
        self.assertFalse(state["tableClass"])
        # 锁定态选择列隐藏，可见表头是 3 列；占位行 colspan 仍按统一列数 4。
        self.assertEqual(state["headers"], ["名称", "大小", "修改时间"])
        self.assertEqual(self.placeholder_colspan(), 4)

        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        state = self.packed_state()
        self.assertTrue(state["headVisible"])
        self.assertEqual(state["headers"], ["名称", "大小", "压缩后大小", "修改时间"])
        self.assertEqual(self.placeholder_colspan(), 5)

        self.ui.js("""(() => {
          const box = document.querySelector('#x-pw');
          box.value = 'wrong-password';
          box.dispatchEvent(new Event('input', {bubbles: true}));
          document.querySelector('#x-verify').click();
          return true;
        })()""")
        self.wait_for("""(() => {
          const error = document.querySelector('#x-error');
          const verify = document.querySelector('#x-verify');
          return !error.classList.contains('hidden')
            && !verify.disabled
            && verify.textContent.trim() === '验证'
            && document.querySelector('#x-pw-status').textContent
                  === '';
        })()""", timeout=30, message="wrong password did not settle into the error state")

        # 错误横幅、密码状态行都给出直接可行动文案；不再把输入错密码误报成“设置清除”。
        self.assertEqual(self.ui.js("document.querySelector('#x-error-text').textContent"),
                         "密码不正确，请重新输入")
        self.assertEqual(self.ui.js("document.querySelector('#x-pw-status').textContent"),
                         "")
        # 失败后立即复位：表头/开关/占位行/文案回到 4 列默认隐藏，且不出现旧条目/旧 packed 值。
        state = self.packed_state()
        self.assertEqual(state["pressed"], "false")
        self.assertEqual(state["label"], "显示压缩后大小")
        self.assertFalse(state["tableClass"])
        self.assertFalse(state["headVisible"])
        self.assertEqual(state["headers"], ["名称", "大小", "修改时间"])
        self.assertTrue(state["toggleVisible"])
        self.assertEqual(self.placeholder_colspan(), 4)
        self.assertEqual(self.entry_rows(), [])
        self.assertEqual(self.rows_cells(), [])
        snap = self.snapshot()
        self.assertEqual(snap["rows"], 0)
        self.assertIn("目录已加密", snap["text"])
        self.assertNotIn("secret.txt", snap["text"])
        self.assertEqual(snap["hint"], "文件列表已加密")
        # 既有失败交互保持：密码框留值、聚焦并全选，便于直接重输。
        self.assertEqual(self.ui.js("document.querySelector('#x-pw').value"), "wrong-password")
        self.assertEqual(self.ui.js("document.activeElement.id"), "x-pw")
        self.assertEqual(self.ui.js("""(() => { const b = document.querySelector('#x-pw');
          return [b.selectionStart, b.selectionEnd]; })()"""), [0, len("wrong-password")])
        self.assertFalse(snap["disabled"])

        # 错误上下文下再次手动开启 packed；随后正确密码解锁仍必须回到默认隐藏（不继承开关）。
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        self.assertEqual(self.placeholder_colspan(), 5)
        self.ui.js("""(() => {
          const box = document.querySelector('#x-pw');
          box.value = 'fixture-password';
          box.dispatchEvent(new Event('input', {bubbles: true}));
          document.querySelector('#x-verify').click();
          return true;
        })()""")
        self.wait_for("document.querySelector('#x-table').textContent.includes('secret.txt')",
                      timeout=30)
        self.wait_for("document.querySelector('#x-error').classList.contains('hidden')")
        state = self.packed_state()
        self.assertEqual(state["pressed"], "false")
        self.assertEqual(state["label"], "显示压缩后大小")
        self.assertFalse(state["tableClass"])
        self.assertFalse(state["headVisible"])
        self.assertEqual(state["visibleColumns"], 4)
        self.assertEqual(self.entry_rows(), ["secret.txt"])
        self.assertEqual(self.ui.js("""(() => {
          const td = document.querySelector('#x-table tr[data-entry] td.packedcol');
          return td ? getComputedStyle(td).display : null;
        })()"""), "none")
        self.assertEqual(self.ui.js("document.querySelector('#x-pw-status').textContent"), "")
        self.assertEqual(self.snapshot()["hint"], "1 个文件 · 0 个文件夹")
        print("REAL HTTP/DOM: wrong password resets packed column/toggle/colspan to hidden default; "
              "error-state toggle still works and correct unlock stays hidden")

    def test_packed_column_hides_after_wrong_password_with_stale_archive_state(self):
        """R-03 旧值场景：旧归档真实 packed 值不得在错误密码后残留或串入锁定页。"""
        self.load("800.zip", "dir-0059")
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        before = {row["path"]: row for row in self.rows_cells()}
        self.assertEqual(self.packed_state()["visibleColumns"], 5)
        self.assertEqual(before["dir-0000"]["packed"], "—")
        self.assertEqual(before["file-0000.txt"]["packed"], "3 B")

        locked = self.load("locked.7z", "目录已加密")
        self.assertTrue(locked["needsPassword"])
        state = self.packed_state()
        self.assertEqual(state["pressed"], "false")
        self.assertFalse(state["headVisible"])
        self.assertFalse(state["tableClass"])
        self.assertEqual(self.placeholder_colspan(), 4)
        snap = self.snapshot()
        self.assertEqual(snap["paths"], [])
        self.assertNotIn("dir-0059", snap["text"])
        self.assertNotIn("file-0000", snap["text"])
        self.assertEqual(snap["hint"], "文件列表已加密")

        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        self.assertEqual(self.placeholder_colspan(), 5)
        self.ui.js("""(() => {
          const box = document.querySelector('#x-pw');
          box.value = 'wrong-password';
          box.dispatchEvent(new Event('input', {bubbles: true}));
          document.querySelector('#x-verify').click();
          return true;
        })()""")
        self.wait_for("""(() => {
          const error = document.querySelector('#x-error');
          const verify = document.querySelector('#x-verify');
          return !error.classList.contains('hidden')
            && !verify.disabled
            && verify.textContent.trim() === '验证'
            && document.querySelector('#x-pw-status').textContent
                  === '';
        })()""", timeout=30, message="wrong password did not settle into the error state")

        # 旧归档（800.zip）曾显示真实 packed 值；错误密码后必须 4 列隐藏、无旧行/旧值/旧归档名。
        state = self.packed_state()
        self.assertEqual(state["pressed"], "false")
        self.assertEqual(state["label"], "显示压缩后大小")
        self.assertFalse(state["tableClass"])
        self.assertFalse(state["headVisible"])
        self.assertEqual(state["headers"], ["名称", "大小", "修改时间"])
        self.assertEqual(self.placeholder_colspan(), 4)
        self.assertEqual(self.entry_rows(), [])
        self.assertEqual(self.rows_cells(), [])
        snap = self.snapshot()
        self.assertEqual(snap["rows"], 0)
        for stale in ("dir-0059", "file-0000", "secret.txt"):
            self.assertNotIn(stale, snap["text"])
        self.assertIn("目录已加密", snap["text"])
        self.assertEqual(snap["hint"], "文件列表已加密")
        self.assertTrue(self.ui.js("!document.querySelector('#x-error')"
                                   ".classList.contains('hidden')"))
        self.assertTrue(self.ui.js("document.querySelector('#x-pw-status').textContent"
                                   " === ''"))

        # 正确密码解锁：只显示真实 secret.txt 行，仍为 4 列默认隐藏。
        self.ui.js("""(() => {
          const box = document.querySelector('#x-pw');
          box.value = 'fixture-password';
          box.dispatchEvent(new Event('input', {bubbles: true}));
          document.querySelector('#x-verify').click();
          return true;
        })()""")
        self.wait_for("document.querySelector('#x-table').textContent.includes('secret.txt')",
                      timeout=30)
        self.wait_for("document.querySelector('#x-error').classList.contains('hidden')")
        state = self.packed_state()
        self.assertEqual(state["pressed"], "false")
        self.assertEqual(state["label"], "显示压缩后大小")
        self.assertFalse(state["tableClass"])
        self.assertFalse(state["headVisible"])
        self.assertEqual(state["visibleColumns"], 4)
        self.assertEqual(self.entry_rows(), ["secret.txt"])
        self.assertNotIn("dir-0059", self.snapshot()["text"])
        self.assertNotIn("file-0000", self.snapshot()["text"])
        self.assertEqual(self.ui.js("document.querySelector('#x-pw-status').textContent"), "")
        print("REAL HTTP/DOM: stale archive packed values/rows never leak into locked page after "
              "wrong password; correct unlock shows only real entries with packed hidden")

    def test_verify_rejects_wrong_password_on_dataonly_encrypted_archives(self):
        """仅数据加密归档：目录任意密码可列，“验证”必须解密数据后才报密码正确。"""
        for fixture in ("dataonly.7z", "dataonly.zip"):
            info = self.load(fixture, "secret.txt")
            self.assertTrue(info.get("encrypted"), fixture)
            self.assertFalse(info.get("needsPassword"), fixture)
            self.assertTrue(self.packed_state()["toggleVisible"], fixture)
            # 错误上下文复位（隐藏 packed）同样要覆盖仅数据加密归档。
            self.toggle_packed()
            self.wait_for("document.querySelector('#x-packed-toggle')"
                          ".getAttribute('aria-pressed') === 'true'")
            self.ui.js("""(() => {
              // 上一轮正确密码的 toast 可能还在：先清掉瞬时提示，才能断言本轮失败不报“密码正确”。
              document.querySelector('#toasts').innerHTML = '';
              const box = document.querySelector('#x-pw');
              box.value = 'wrong-password';
              box.dispatchEvent(new Event('input', {bubbles: true}));
              document.querySelector('#x-verify').click();
              return true;
            })()""")
            self.wait_for(
                "!document.querySelector('#x-error').classList.contains('hidden')"
                " && !document.querySelector('#x-verify').disabled"
                " && document.querySelector('#x-error-text').textContent"
                " === '密码不正确，请重新输入'"
                " && document.querySelector('#x-pw-status').textContent"
                " === ''", timeout=30)
            state = self.packed_state()
            self.assertEqual(state["pressed"], "false", fixture)
            self.assertFalse(state["headVisible"], fixture)
            toasts = self.ui.js("[...document.querySelectorAll('#toasts .toast')]"
                                ".map(e => e.textContent).join('|')")
            self.assertNotIn("密码正确", toasts, fixture)
            self.assertEqual(self.ui.js("document.querySelector('#x-pw').value"),
                             "wrong-password", fixture)
            # 正确密码：验证通过，错误清空，列表恢复，packed 保持默认隐藏。
            self.ui.js("""(() => {
              const box = document.querySelector('#x-pw');
              box.value = 'fixture-password';
              box.dispatchEvent(new Event('input', {bubbles: true}));
              document.querySelector('#x-verify').click();
              return true;
            })()""")
            self.wait_for(
                "document.querySelector('#x-error').classList.contains('hidden')"
                " && !document.querySelector('#x-verify').disabled"
                " && document.querySelector('#x-table').textContent.includes('secret.txt')"
                " && document.querySelector('#x-pw-status').textContent === ''", timeout=30)
            state = self.packed_state()
            self.assertEqual(state["pressed"], "false", fixture)
            self.assertFalse(state["headVisible"], fixture)
            self.assertEqual(self.entry_rows(), ["secret.txt"], fixture)
            toasts = self.ui.js("[...document.querySelectorAll('#toasts .toast')]"
                                ".map(e => e.textContent).join('|')")
            self.assertIn("密码正确", toasts, fixture)
        print("REAL HTTP/DOM: data-only encrypted 7z/AES zip reject wrong password on verify; "
              "correct password succeeds and packed stays hidden")

    def test_verify_password_ignores_second_submit_while_in_flight(self):
        """校验请求在途时，按钮与 Enter 都不得重复发起第二次验证。"""
        self.load("locked.7z", "目录已加密")
        self.install_inspect_gate()
        try:
            self.ui.js("""(() => {
              const box = document.querySelector('#x-pw');
              box.value = 'wrong-password';
              box.dispatchEvent(new Event('input', {bubbles: true}));
              document.querySelector('#x-verify').click();
              box.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
              box.dispatchEvent(new KeyboardEvent('keydown', {key: 'Enter', bubbles: true}));
              return true;
            })()""")
            self.wait_for("window.__inspectPending.length === 1"
                          " && document.querySelector('#x-verify').disabled"
                          " && document.querySelector('#x-verify').textContent === '校验中'")
            time.sleep(0.35)
            self.assertEqual(self.ui.js("window.__inspectPending.length"), 1)
        finally:
            self.release_inspect()
            self.restore_inspect()
        self.wait_for("!document.querySelector('#x-error').classList.contains('hidden')"
                      " && !document.querySelector('#x-verify').disabled"
                      " && document.querySelector('#x-error-text').textContent"
                      " === '密码不正确，请重新输入'", timeout=30)
        self.assertEqual(self.ui.js("document.querySelector('#x-verify').textContent"), "验证")
        self.assertEqual(self.packed_state()["pressed"], "false")
        print("REAL HTTP/DOM: in-flight password verification coalesces duplicate Enter/click "
              "into a single /api/inspect request")

    def test_password_error_text_and_status_survive_retyping(self):
        """错误密码：空横幅要有文本；重输/开关 remember 时错误状态不被冲掉。"""
        self.load("locked.7z", "目录已加密")
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        self.ui.js("""(() => {
          const box = document.querySelector('#x-pw');
          box.value = 'wrong-password';
          box.dispatchEvent(new Event('input', {bubbles: true}));
          document.querySelector('#x-verify').click();
          return true;
        })()""")
        self.wait_for("!document.querySelector('#x-error').classList.contains('hidden')"
                      " && !document.querySelector('#x-verify').disabled"
                      " && document.querySelector('#x-error-text').textContent"
                      " === '密码不正确，请重新输入'", timeout=30)
        self.assertTrue(self.ui.js("document.querySelector('#x-error-text').offsetParent !== null"))
        self.assertEqual(self.ui.js("document.querySelector('#x-pw-status').textContent"),
                         "")
        # 用户开始改密码：旧错误横幅/状态行保持，不被 input 事件洗成“保存密码”提示。
        self.ui.js("""(() => {
          const box = document.querySelector('#x-pw');
          box.value = 'fixture-password';
          box.dispatchEvent(new Event('input', {bubbles: true}));
          return true;
        })()""")
        self.assertFalse(self.ui.js("document.querySelector('#x-error').classList.contains('hidden')"))
        self.assertEqual(self.ui.js("document.querySelector('#x-error-text').textContent"),
                         "密码不正确，请重新输入")
        self.assertEqual(self.ui.js("document.querySelector('#x-pw-status').textContent"),
                         "")
        # 切换“记住此密码”也不应把失败状态行改写成保存提示。
        self.ui.js("document.querySelector('#x-remember').click(); true")
        self.assertEqual(self.ui.js("document.querySelector('#x-pw-status').textContent"),
                         "")
        print("REAL HTTP/DOM: error banner carries text; password error status survives retyping")

    def test_start_and_test_preverify_password_before_queueing(self):
        """开始解压/仅校验先验证密码：错密码留在解压页内联报错、不建任务、不残留 packed。"""
        for fixture, placeholder in (("locked.7z", "目录已加密"),
                                     ("dataonly.7z", "输入正确密码后查看目录")):
            for button in ("#x-test", "#x-start"):
                # ingest() 800ms 内会忽略同一路径的重复 drop；同一测试内重载同一归档需稍等。
                time.sleep(0.95)
                info = self.load(fixture, placeholder if fixture == "locked.7z" else "secret.txt")
                self.assertTrue(info.get("encrypted"), (fixture, button))
                # 上一次失败留下的错误横幅要等新归档 inspect 完成才清掉；等它真正复位。
                self.wait_for("document.querySelector('#x-error').classList.contains('hidden')",
                              timeout=20)
                jobs_before = len(api(self.service.port, self.ctx.token, "/jobs").get("jobs", []))
                self.toggle_packed()
                self.wait_for("document.querySelector('#x-packed-toggle')"
                              ".getAttribute('aria-pressed') === 'true'")
                self.ui.js(f"""(() => {{
                  document.querySelector('#toasts').innerHTML = '';
                  const box = document.querySelector('#x-pw');
                  box.value = 'wrong-password';
                  box.dispatchEvent(new Event('input', {{bubbles: true}}));
                  document.querySelector('{button}').click();
                  return true;
                }})()""")
                self.wait_for(
                    "document.querySelector('#view-extract').classList.contains('is-active')"
                    " && !document.querySelector('#x-error').classList.contains('hidden')"
                    " && document.querySelector('#x-error-text').textContent"
                    " === '密码不正确，请重新输入'", timeout=30)
                state = self.packed_state()
                self.assertEqual(state["pressed"], "false", (fixture, button))
                self.assertFalse(state["headVisible"], (fixture, button))
                self.assertNotIn("压缩后大小", state["headers"], (fixture, button))
                self.assertEqual(self.placeholder_colspan(), 4, (fixture, button))
                self.assertIn(placeholder, self.snapshot()["text"], (fixture, button))
                jobs_after = len(api(self.service.port, self.ctx.token, "/jobs").get("jobs", []))
                self.assertEqual(jobs_after, jobs_before, (fixture, button))
                toasts = self.ui.js("[...document.querySelectorAll('#toasts .toast')]"
                                    ".map(e => e.textContent).join('|')")
                self.assertNotIn("开始解压到", toasts, (fixture, button))
                self.assertNotIn("密码正确", toasts, (fixture, button))
                self.assertEqual(self.ui.js("document.activeElement.id"), "x-pw", (fixture, button))
        print("REAL HTTP/DOM: start/test pre-verify wrong passwords inline without enqueuing jobs")

    def test_packed_column_spans_spacers_and_placeholders(self):
        self.load("1200.zip", "file-0000")
        self.expand()
        self.ui.js("(() => { const w = document.querySelector('#x-table-wrap');"
                   " w.scrollTop = w.scrollHeight / 2; return true; })()")
        time.sleep(0.3)
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        state = self.packed_state()
        self.assertLessEqual(self.snapshot()["rows"], 80)
        self.assertEqual(state["visibleColumns"], 5)
        self.assertEqual(state["spacerColspans"], [5, 5])
        total = self.ui.js("""(() => {
          const rows = [...document.querySelectorAll('#x-table tr[data-entry]')];
          const spacers = [...document.querySelectorAll('#x-table tr.virtual-spacer')];
          return rows.reduce((s, r) => s + r.getBoundingClientRect().height, 0)
            + spacers.reduce((s, r) => s + r.getBoundingClientRect().height, 0);
        })()""")
        self.assertAlmostEqual(total, 1200 * 32, delta=60)
        self.assertEqual(self.snapshot()["rowcount"], "1201")

        self.load("empty.zip", "空归档")
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        self.assertEqual(self.placeholder_colspan(), 5)

        self.load("broken.zip", "无法读取目录")
        state = self.packed_state()
        self.assertTrue(state["toggleVisible"])
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        self.assertEqual(self.placeholder_colspan(), 5)

        self.load("1200.zip", "file-0000")
        self.expand()
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")
        self.search_open()
        self.search_type("zzz-no-such-entry")
        self.wait_for("document.querySelector('#x-filter-count')"
                      ".textContent.includes('匹配 0 项')")
        self.assertIn("没有匹配项",
                      self.ui.js("document.querySelector('#x-table').textContent"))
        self.assertEqual(self.placeholder_colspan(), 5)
        print("REAL HTTP/DOM: one column-count source drives data rows, both spacers, "
              "empty/error/search-empty placeholders")

    def test_packed_column_spans_loading_row(self):
        self.load("800.zip", "dir-0059")
        path = self.root / f"{self._testMethodName}-1200.zip"
        shutil.copyfile(self.root / "1200.zip", path)
        self.install_inspect_gate()
        try:
            self.ui.js(f"window.__arcaDrop([{json.dumps(str(path))}]); true")
            self.wait_for("document.querySelector('#x-name').textContent === "
                          + json.dumps(path.name)
                          + " && document.querySelector('#x-table')"
                            ".textContent.includes('正在读取目录')")
            # 新归档先回到默认隐藏；loading 占位行此时是 4 列。
            self.assertEqual(self.packed_state()["pressed"], "false")
            self.assertEqual(self.placeholder_colspan(), 4)
            # loading 期间也能开启；同一列数函数必须改写占位行。
            self.toggle_packed()
            self.wait_for("document.querySelector('#x-packed-toggle')"
                          ".getAttribute('aria-pressed') === 'true'")
            self.assertEqual(self.placeholder_colspan(), 5)
            self.assertTrue(self.packed_state()["headVisible"])
        finally:
            self.release_inspect()
            self.restore_inspect()
        self.wait_for("document.querySelector('#x-name').textContent === "
                      + json.dumps(path.name)
                      + " && document.querySelectorAll('#x-table tr[data-entry]').length > 0",
                      timeout=30)
        self.wait_for("document.querySelector('#x-table').textContent.includes('file-0000')")
        state = self.packed_state()
        self.assertEqual(state["pressed"], "true")
        self.assertTrue(state["toggleVisible"])
        self.assertEqual(state["visibleColumns"], 5)
        print("REAL HTTP/DOM: loading placeholder uses the shared column count (4 -> 5 after toggle)")

    def test_packed_column_through_full_directory_materialize(self):
        """C-07：开启 packed 后走完 805 条 ZIP 的“截断→完整物化→滚动窗口”全序列。

        真实 DOM/HTTP 断言，不读取内部 state、不调用 packedValue()：
        首屏 200 行是既定例外；完整物化后窗口 ≤80；每一步表头/数据行/
        spacer/占位行必须共用同一个列数，且不得出现重复 data-entry。
        """
        # 1) 初次载入：后端仍处于 800 条截断状态，首屏仍是合同规定的 200 行。
        info = self.load("805.zip", "file-0000")
        self.assertEqual(len(info["entries"]), 800)
        self.assertEqual(info["entriesTruncated"], 5)
        initial = self.snapshot()
        self.assertEqual(len(initial["paths"]), 200)
        self.assertEqual(initial["label"], "加载完整目录")
        self.assertIn("另有 5 条未返回（后端列表上限）", initial["hint"])
        self.assertEqual(self.packed_state()["pressed"], "false")
        self.assertEqual(self.packed_state()["visibleColumns"], 4)

        # 2) 在点击“加载完整目录”之前开启 packed。
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle')"
                      ".getAttribute('aria-pressed') === 'true'")

        # 3) 首屏：可见表头 5 列，每个数据行 5 列。
        first = self.packed_state()
        self.assertTrue(first["headVisible"])
        self.assertEqual(first["headers"], ["", "名称", "大小", "压缩后大小", "修改时间"])
        self.assertEqual(first["visibleColumns"], 5)
        self.assertEqual(self.snapshot()["rows"], 200)
        self.assertEqual(len(self.entry_rows()), 200)
        self.assertTrue(self.snapshot()["columns"], "首屏每个数据行必须 5 列")
        self.assertIsNone(self.placeholder_colspan(), "首屏没有占位行")

        # 4) 点击“加载完整目录”：加载阶段仍保留 200 行 + 行内进度；
        #    如果出现 loading 占位行，其 colspan 必须跟随统一列数。
        path = self.fixture_path("805.zip")
        self.install_entries_gate()
        try:
            self.ui.js("document.querySelector('#x-show-all').click(); true")
            self.wait_for("!document.querySelector('#x-entries-cancel')"
                          ".classList.contains('hidden')")
            loading = self.snapshot()
            self.assertIn("正在读取完整目录", loading["hint"])
            self.assertEqual(loading["rows"], 200, "物化期间保留首屏 200 行")
            self.assertEqual(len(self.entry_rows()), 200)
            self.assertTrue(loading["columns"], "物化期间每个数据行必须 5 列")
            loading_state = self.packed_state()
            self.assertEqual(loading_state["visibleColumns"], 5)
            self.assertTrue(loading_state["headVisible"])
            self.assertEqual(loading_state["headText"], "压缩后大小")
            for colspan in loading_state["spacerColspans"]:
                self.assertEqual(colspan, 5, "loading 阶段 spacer colspan 必须为 5")
            colspan = self.placeholder_colspan()
            if colspan is not None:
                self.assertEqual(colspan, 5, "loading 占位行必须跟随统一列数")
        finally:
            self.release_entries(path)
            self.restore_fetch()
        self.wait_for("document.querySelector('#x-more')"
                      ".textContent.includes('共 805 条')", timeout=30)
        self.wait_for("(() => { const n = document.querySelectorAll('#x-table tr[data-entry]').length;"
                      " return n > 0 && n <= 80; })()", timeout=20)

        # 5) 完整物化结束：表头、数据行、spacer、占位行都是 5 列，窗口 ≤80。
        done = self.snapshot()
        self.assertEqual(done["rowcount"], "806")
        self.assertLessEqual(done["rows"], 80)
        self.assertGreater(done["rows"], 0)
        self.assertTrue(done["columns"], "物化后每个数据行必须 5 列")
        self.assertIn("共 805 条", done["hint"])
        state = self.packed_state()
        self.assertEqual(state["visibleColumns"], 5)
        self.assertEqual(state["spacerColspans"], [5, 5])
        self.assertIsNone(self.placeholder_colspan(), "物化后没有占位行")
        paths = self.entry_rows()
        self.assertEqual(len(paths), len(set(paths)), "不得重复 data-entry")
        self.assertEqual(paths[0], "dir-0000")
        self.assertEqual(self.ui.js("document.querySelector('#x-table tr[data-entry]')"
                                    ".getAttribute('aria-rowindex')"), "2")

        def assert_window(where):
            snap = self.snapshot()
            packed = self.packed_state()
            self.assertLessEqual(snap["rows"], 80, f"{where}：数据行窗口不得超过 80")
            self.assertGreater(snap["rows"], 0, f"{where}：必须有数据行")
            self.assertTrue(snap["columns"], f"{where}：每行必须与表头同为 5 列")
            self.assertTrue(packed["headVisible"], f"{where}：表头 packed 列必须可见")
            self.assertEqual(packed["visibleColumns"], 5, f"{where}：数据行必须 5 列")
            self.assertEqual(packed["spacerColspans"], [5, 5], f"{where}：两个 spacer 必须 colspan=5")
            self.assertIsNone(self.placeholder_colspan(), f"{where}：不应出现占位行错位")
            visible = self.entry_rows()
            self.assertEqual(len(visible), len(set(visible)), f"{where}：不得重复 data-entry")
            return visible

        # 6) 顶部 → 底部 → 中部 → 顶部，至少一次跨窗口移动；每一步都读真实 DOM。
        self.install_entries_gate()
        try:
            top_paths = assert_window("顶部")
            self.assertEqual(top_paths[0], "dir-0000")

            self.ui.js("(() => { const w = document.querySelector('#x-table-wrap');"
                       " w.scrollTop = w.scrollHeight; return true; })()")
            self.wait_for("(() => { const rows = document.querySelectorAll('#x-table tr[data-entry]');"
                          " return rows.length && rows[0].dataset.entry !== "
                          + json.dumps(top_paths[0]) + "; })()", timeout=10)
            bottom_paths = assert_window("底部")
            self.assertEqual(bottom_paths[-1], "file-0744.txt")
            self.assertEqual(self.ui.js("(() => { const rows ="
                                        " [...document.querySelectorAll('#x-table tr[data-entry]')];"
                                        " return rows[rows.length - 1].getAttribute('aria-rowindex');"
                                        " })()"), "806")

            self.ui.js("(() => { const w = document.querySelector('#x-table-wrap');"
                       " w.scrollTop = (w.scrollHeight - w.clientHeight) / 2; return true; })()")
            self.wait_for("(() => { const rows = document.querySelectorAll('#x-table tr[data-entry]');"
                          " return rows.length && rows[0].dataset.entry !== "
                          + json.dumps(bottom_paths[0]) + "; })()", timeout=10)
            mid_paths = assert_window("中部")
            self.assertNotEqual(mid_paths[0], top_paths[0], "滚动必须真实换窗")

            self.ui.js("(() => { const w = document.querySelector('#x-table-wrap');"
                       " w.scrollTop = 0; return true; })()")
            self.wait_for("(() => { const rows = document.querySelectorAll('#x-table tr[data-entry]');"
                          " return rows.length && rows[0].dataset.entry === "
                          + json.dumps(top_paths[0]) + "; })()", timeout=10)
            returned = assert_window("回到顶部")
            self.assertEqual(returned[0], top_paths[0])
            self.assertEqual(self.entries_calls(), [], "滚动窗口不得重新请求目录")
        finally:
            self.restore_fetch()
        print("REAL HTTP/DOM: C-07 packed column stays 5 columns across 805-entry full load — "
              "initial 200 rows, inline progress keeps 5-column rows (no loading placeholder), "
              "materialized 806-row aria model with ≤80-row windows and [5,5] spacers at top/mid/bottom")

    def test_error_hides_old_button(self):
        self.load("800.zip", "dir-0059")
        self.expand()
        self.load("broken.zip", "无法读取目录")
        result = self.snapshot()
        self.assertEqual(result["paths"], [])
        self.assertFalse(result["visible"])
        self.assertTrue(result["disabled"])
        self.assertEqual(result["hint"], "目录读取失败")
        print("REAL HTTP/DOM: corrupt ZIP error clears old rows and hides expansion button")

    def test_row_focus_ring_is_complete_on_every_row(self):
        """T-01/U-02：行焦点环必须完整可见（含首行/末行/已选中行）。

        真实 Tab 进入表格行（键盘模态才会匹配 :focus-visible），逐行检查：
        - 不再依赖被 WebKit 裁剪成单边的 tr outline（outline 必须为 none）；
        - 每个 td 都带 inset 2px accent 环：首列含左线、末列含右线；
        - 未聚焦行不出现环（选中行的首列左条除外）；
        - packed 开/关切换不重建行、不丢焦点环。
        """
        self.load("deflate-empty.zip", "normal.txt")
        self.ui.js("(() => { const el = document.activeElement;"
                   " if (el && el.blur) el.blur(); return true; })()")
        deadline = time.monotonic() + 10
        while not self.ui.js("document.activeElement && document.activeElement.matches"
                             "('#x-table tr[data-entry]')"):
            if time.monotonic() >= deadline:
                diag = self.ui.js("({tag: document.activeElement && document.activeElement.tagName,"
                                  " id: document.activeElement && document.activeElement.id,"
                                  " cls: document.activeElement && document.activeElement.className})")
                self.fail(f"real Tab never reached a table row: {diag}")
            self.ui.key("Tab", "Tab", 9)
        expected = ["empty.txt", "normal.txt"]
        accent = "rgb(91, 91, 246)"
        for index, path in enumerate(expected):
            state = self.ui.js("""(() => {
              const tr = document.activeElement;
              if (!tr || !tr.matches('#x-table tr[data-entry]')) return {ok: false, why: 'not a row'};
              const tds = [...tr.children];
              const css = tds.map(td => getComputedStyle(td).boxShadow);
              const other = [...document.querySelectorAll('#x-table tr[data-entry]')]
                .find(r => r !== tr);
              return {ok: true, path: tr.dataset.entry,
                focusVisible: tr.matches(':focus-visible'),
                trOutline: getComputedStyle(tr).outlineStyle,
                shadow: css,
                visibleIdx: tds.map((td, i) => getComputedStyle(td).display !== 'none' ? i : -1)
                  .filter(i => i >= 0),
                otherShadow: other ? getComputedStyle(other.children[1]).boxShadow : null};
            })()""")
            self.assertTrue(state["ok"], f"row {index} lost focus: {state}")
            self.assertEqual(state["path"], path)
            self.assertTrue(state["focusVisible"], "row should match :focus-visible after real Tab")
            self.assertEqual(state["trOutline"], "none",
                             "tr outline must stay off; WebKit clips it to one edge")
            for slot, shadow in enumerate(state["shadow"]):
                self.assertIn("inset", shadow, f"{path} cell {slot} missing inset ring: {shadow}")
                self.assertIn(accent, shadow, f"{path} cell {slot} ring color: {shadow}")
            self.assertIn("2px 0px 0px 0px inset", state["shadow"][0],
                          "first cell must draw the left edge of the ring")
            self.assertIn("-2px 0px 0px 0px inset", state["shadow"][-1],
                          "last cell must draw the right edge of the ring")
            if state["otherShadow"] is not None:
                self.assertNotIn(accent, state["otherShadow"],
                                 "unfocused row must not show a focus ring")
            if index < len(expected) - 1:
                self.ui.key("Tab", "Tab", 9)
        before = self.ui.js("""(() => {
          const tr = document.activeElement;
          return {path: tr.dataset.entry, focused: tr.matches(':focus-visible')};
        })()""")
        self.assertEqual(before["path"], "normal.txt")
        self.toggle_packed()
        self.wait_for("document.querySelector('#x-packed-toggle').getAttribute('aria-pressed') === 'true'", timeout=10)
        after = self.ui.js("""(() => {
          const tr = document.activeElement;
          if (!tr || !tr.matches('#x-table tr[data-entry]')) return {ok: false, why: 'focus moved'};
          const tds = [...tr.children];
          const visible = tds.map((td, i) => getComputedStyle(td).display !== 'none' ? i : -1)
            .filter(i => i >= 0);
          return {ok: true, path: tr.dataset.entry, focusVisible: tr.matches(':focus-visible'),
            visible: visible.length,
            shadows: visible.map(i => getComputedStyle(tds[i]).boxShadow),
            lastShadow: getComputedStyle(tds[tds.length - 1]).boxShadow};
        })()""")
        self.assertTrue(after["ok"], f"packed toggle must not move row focus: {after}")
        self.assertEqual(after["path"], "normal.txt")
        self.assertEqual(after["visible"], 5, "packed on should expose 5 cells")
        self.assertTrue(after["focusVisible"], "focus-visible must survive packed toggle")
        for shadow in after["shadows"]:
            self.assertIn(accent, shadow, f"visible cell ring missing after packed toggle: {shadow}")
        self.assertIn("-2px 0px 0px 0px inset", after["lastShadow"],
                      "packed toggle must keep the ring's right edge on the last cell")
        print("REAL HTTP/DOM: every row (first/middle/last, selected) renders a complete inset "
              "focus ring after real Tab and keeps it across the packed toggle")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="arca-extract-list-home-") as home:
        with patch.dict(os.environ, {"HOME": home}):
            result = unittest.main(verbosity=2, exit=False).result
    print(f"{result.testsRun - len(result.failures) - len(result.errors)} passed, {len(result.failures) + len(result.errors)} failed")
    raise SystemExit(not result.wasSuccessful())
