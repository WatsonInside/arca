"""T5: 内存不可变索引快照的回归测试。

覆盖决策记录的四个设计答案：

* 归档身份 —— realpath + 设备号 + inode + 大小 + 纳秒时间戳 + 首尾内容摘要；
  列举前后各校验一次，期间变化则不发布；同大小改写也能被摘要发现（ExFAT
  把 mtime 截断到 10ms，不能只靠 mtime）。
* 失效条件 —— 身份变化、密码上下文变化、显式失效、TTL 到期、容量淘汰。
* 密码上下文 —— 缓存键只含加盐摘要，原始密码不进键；保存来源（自带/钥匙串）
  也是上下文的一部分。
* 复用范围 —— inspect / list_entries / precheck_extract 共用一次 7zz 列举，
  且预检拿到的是带 Attributes 的原始条目。

所有夹具都建在 build_dir() 下的私有临时目录里。
"""
from __future__ import annotations

from pathlib import Path
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "scripts"))
from arca import engine, indexsnap, server
from acceptance_probe import make_zip
from _paths import build_dir


class SnapshotStoreTests(unittest.TestCase):
    """纯存储层：不需要 7zz。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=build_dir())
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)

    def test_context_key_never_contains_the_password(self):
        key = indexsnap.context_key("hunter2", False)
        self.assertNotIn("hunter2", key)
        self.assertNotEqual(key, indexsnap.context_key("hunter3", False))
        self.assertEqual(key, indexsnap.context_key("hunter2", False))

    def test_saved_source_is_part_of_the_context(self):
        self.assertNotEqual(indexsnap.context_key("pw", False),
                            indexsnap.context_key("pw", True))

    def test_same_size_rewrite_changes_identity(self):
        # ExFAT 把 mtime 截断到 10ms：只靠 mtime 会把改写误判成未变。
        path = self.root / "blob.bin"
        path.write_bytes(b"x" * 4096)
        before = indexsnap.identity(str(path))
        path.write_bytes(b"y" * 4096)
        self.assertNotEqual(before, indexsnap.identity(str(path)))

    def test_identity_of_missing_file_is_none(self):
        self.assertIsNone(indexsnap.identity(str(self.root / "nope.bin")))

    def test_ttl_expiry_drops_the_snapshot(self):
        path = self.root / "a.bin"
        path.write_bytes(b"a")
        store = indexsnap.SnapshotStore()
        store.put(str(path), "ctx", indexsnap.identity(str(path)),
                 {"entries": [{"path": "x"}]})
        self.assertIsNotNone(store.get(str(path), "ctx"))
        with patch.object(indexsnap, "SNAPSHOT_TTL_SECONDS", -1.0):
            self.assertIsNone(store.get(str(path), "ctx"))
        self.assertEqual(store.stats()["snapshots"], 0)

    def test_snapshot_count_cap_evicts_least_recently_used(self):
        store = indexsnap.SnapshotStore()
        paths = []
        for n in range(3):
            p = self.root / f"f{n}.bin"
            p.write_bytes(bytes([n]))
            paths.append(p)
        with patch.object(indexsnap, "MAX_SNAPSHOTS", 2):
            for p in paths:
                store.put(str(p), "ctx", indexsnap.identity(str(p)),
                          {"entries": [{"path": p.name}]})
            self.assertEqual(store.stats()["snapshots"], 2)
            self.assertIsNone(store.get(str(paths[0]), "ctx"))

    def test_budget_eviction_uses_estimated_bytes(self):
        # 淘汰只看估算字节：条目数当不了内存量，条数上限已被移除。
        path = self.root / "b.bin"
        path.write_bytes(b"b")
        store = indexsnap.SnapshotStore()
        ident = indexsnap.identity(str(path))
        entries = [{"path": f"dir/file-{n:05}.txt", "size": n, "packed": n,
                    "modified": "2026-01-01 00:00:00", "isDir": False,
                    "encrypted": False, "crc": "00000000", "method": "Deflate",
                    "attributes": "A_ -rw-r--r--"} for n in range(200)]
        one = indexsnap.estimate_bytes(entries)
        self.assertGreater(one, 0)
        with patch.object(indexsnap, "MAX_SNAPSHOT_BYTES", int(one * 1.5)):
            store.put(str(path), "c1", ident, {"entries": entries})
            store.put(str(path), "c2", ident, {"entries": entries})
            stats = store.stats()
        self.assertEqual(stats["snapshots"], 1)
        self.assertEqual(stats["entries"], 200)
        self.assertIsNone(store.get(str(path), "c1"))
        self.assertNotIn("max_entries", stats)

    def test_byte_budget_evicts_but_never_the_last_snapshot(self):
        path = self.root / "d.bin"
        path.write_bytes(b"d")
        ident = indexsnap.identity(str(path))
        store = indexsnap.SnapshotStore()
        with patch.object(indexsnap, "MAX_SNAPSHOT_BYTES", 1):
            store.put(str(path), "c1", ident, {"entries": [{"path": "a"}]})
            store.put(str(path), "c2", ident, {"entries": [{"path": "b"}]})
            self.assertEqual(store.stats()["snapshots"], 1)
            # 超预算的唯一快照必须留下，否则 T5 对最大归档直接失效。
            lonely = indexsnap.SnapshotStore()
            lonely.put(str(path), "c1", ident, {"entries": [{"path": "a"}]})
            self.assertEqual(lonely.stats()["snapshots"], 1)

    def test_estimate_bytes_scales_with_entry_count(self):
        one = indexsnap.estimate_bytes([{"path": "a"}])
        many = indexsnap.estimate_bytes([{"path": "a"} for _ in range(1000)])
        self.assertGreater(many, one * 100)

    def test_rss_factor_adapts_to_pooled_field_cardinality(self):
        # 三种池化字段共享程度：全共享→0.8，某一字段全唯一→抬升，全唯一→1.0。
        shared = [{"method": "Deflate", "attributes": "A_ -rw-r--r--",
                   "modified": "2026-01-01 00:00:00"} for _ in range(256)]
        # attributes 全唯一，其余两项仍共享；系数应被 attrs 单独抬升。
        mixed = [{"method": "Deflate", "attributes": f"A_{n:08x}",
                  "modified": "2026-01-01 00:00:00"} for n in range(256)]
        all_unique = [{"method": f"m{n}", "attributes": f"A_{n:08x}",
                       "modified": f"2026-01-01 00:00:{n % 60:02d}"}
                      for n in range(256)]
        # 全共享时仍有 1 个对象（比例 1/256），系数微高于 0.8 属预期。
        self.assertAlmostEqual(indexsnap._rss_factor(shared), 0.8, delta=0.01)
        self.assertGreater(indexsnap._rss_factor(mixed), 0.9)
        self.assertAlmostEqual(indexsnap._rss_factor(all_unique), 1.0, places=3)

    def test_estimate_bytes_does_not_underestimate_unique_attributes(self):
        # 全唯一属性归档：估算不应显著低于按 getsizeof 记账的实际占用。
        entries = [{"path": f"dir/file-{n:06d}.txt", "size": n, "packed": n,
                    "modified": f"2026-01-01 00:00:{n % 60:02d}", "isDir": False,
                    "encrypted": False, "crc": f"{n:08X}", "method": f"m{n}",
                    "attributes": f"A_{n:08x} -rw-r--r--"} for n in range(2000)]
        est = indexsnap.estimate_bytes(entries)
        step = max(1, len(entries) // 256)
        sample = entries[::step][:256]
        raw = (sys.getsizeof(entries)
               + sum(indexsnap._entry_bytes(e) for e in sample)
               / len(sample) * len(entries))
        self.assertGreaterEqual(est, raw * 0.98)
        self.assertLessEqual(est, raw * 1.02)

    def test_invalidate_drops_every_context_of_one_path(self):
        path = self.root / "c.bin"
        path.write_bytes(b"c")
        store = indexsnap.SnapshotStore()
        ident = indexsnap.identity(str(path))
        store.put(str(path), "c1", ident, {"entries": [1]})
        store.put(str(path), "c2", ident, {"entries": [1]})
        store.invalidate(str(path))
        self.assertEqual(store.stats()["snapshots"], 0)


class EngineSnapshotTests(unittest.TestCase):
    """引擎层：一次列举、多次复用。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(dir=build_dir())
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.engine = engine.Engine()
        if not self.engine.zz:
            self.skipTest("7zz 不可用")

    # ------------------------------------------------------------- fixtures
    def _sevenz(self, count=5, password=""):
        src = self.root / "src7"
        src.mkdir(exist_ok=True)
        for n in range(count):
            (src / f"f{n}.txt").write_text("x" * (n + 1))
        archive = self.root / ("locked.7z" if password else "plain.7z")
        cmd = [self.engine.zz, "a", "-t7z"]
        if password:
            cmd += ["-p" + password, "-mhe=on"]
        cmd += [str(archive), str(src)]
        subprocess.run(cmd, stdin=subprocess.DEVNULL, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return archive

    def _zip(self, count=5):
        archive = self.root / "plain.zip"
        with zipfile.ZipFile(archive, "w") as zf:
            for n in range(count):
                zf.writestr(f"file-{n:04}.txt", b"abc")
        return archive

    def _symlink_zip(self):
        src = self.root / "linksrc"
        src.mkdir(exist_ok=True)
        (src / "ok.txt").write_text("ok")
        (src / "link").symlink_to("/etc/passwd")
        archive = self.root / "link.zip"
        subprocess.run([self.engine.zz, "a", "-snl", "-tzip", str(archive),
                        str(src / "link"), str(src / "ok.txt")],
                       stdin=subprocess.DEVNULL, check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return archive

    def _gbk_zip(self):
        archive = self.root / "gbk.zip"
        make_zip(archive, [(name.encode("gbk"), data) for name, data in
                           [("中文目录/", b""), ("中文目录/中文.txt", b"abc")]])
        return archive

    def _spy(self):
        return patch.object(self.engine, "_slt_listing",
                            wraps=self.engine._slt_listing)

    # ---------------------------------------------------------------- tests
    def test_inspect_entries_and_precheck_share_one_listing(self):
        archive = self._sevenz()
        with self._spy() as spy:
            info = self.engine.inspect(str(archive))
            entries = self.engine.list_entries(str(archive))
            self.engine.precheck_extract(str(archive))
        self.assertEqual(spy.call_count, 1, "四次消费必须只列举一次")
        self.assertEqual(len(entries), 6, "5 个文件 + 1 个目录条目")
        self.assertEqual(info["counts"]["files"], 5)

    def test_plain_zip_keeps_the_fast_path_and_shares_the_rest(self):
        archive = self._zip()
        with patch.object(self.engine, "_inspect_7zz",
                          wraps=self.engine._inspect_7zz) as slow:
            self.engine.inspect(str(archive))
        slow.assert_not_called()          # 普通 ZIP 仍走 zipfile 快速路径
        with self._spy() as spy:
            self.engine.list_entries(str(archive))
            self.engine.precheck_extract(str(archive))
        self.assertEqual(spy.call_count, 1)

    def test_password_contexts_do_not_share_a_snapshot(self):
        archive = self._sevenz(password="secret")
        with self._spy() as spy:
            self.engine.list_entries(str(archive), "secret")
            self.engine.list_entries(str(archive), "wrong")
        self.assertEqual(spy.call_count, 2, "不同密码必须是两份快照")
        with self._spy() as spy:
            self.engine.list_entries(str(archive), "secret")
        self.assertEqual(spy.call_count, 0, "旧上下文里的快照仍然可读")

    def test_saved_source_change_builds_a_new_snapshot(self):
        archive = self._sevenz()
        with self._spy() as spy:
            self.engine.list_entries(str(archive), "", saved=False)
            self.engine.list_entries(str(archive), "", saved=True)
        self.assertEqual(spy.call_count, 2)

    def test_rewritten_archive_invalidates_the_snapshot(self):
        archive = self._sevenz()
        self.engine.list_entries(str(archive))
        stat = os.stat(archive)
        os.utime(archive, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10 ** 9))
        with self._spy() as spy:
            self.engine.list_entries(str(archive))
        self.assertEqual(spy.call_count, 1, "身份变了必须重新列举")

    def test_change_during_listing_is_never_published(self):
        archive = self._sevenz()
        real = self.engine._slt_listing

        def mutating(entry, password=""):
            result = real(entry, password)
            stat = os.stat(entry)
            os.utime(entry, ns=(stat.st_atime_ns, stat.st_mtime_ns + 10 ** 9))
            return result

        with patch.object(self.engine, "_slt_listing", side_effect=mutating):
            entries = self.engine.list_entries(str(archive))
        self.assertEqual(len(entries), 6, "本次请求照常返回")
        self.assertEqual(self.engine.snapshots.stats()["snapshots"], 0,
                         "构建期间变化不得发布半成品")

    def test_precheck_still_sees_attributes_from_the_snapshot(self):
        archive = self._symlink_zip()
        self.engine.list_entries(str(archive))     # 发布带 Attributes 的快照
        with self._spy() as spy:
            with self.assertRaises(engine.EngineError) as ctx:
                self.engine.precheck_extract(str(archive))
        self.assertIn("符号链接", str(ctx.exception))
        self.assertEqual(spy.call_count, 0, "预检必须复用快照，而不是重新列举")

    def test_zipfix_listing_is_never_published(self):
        # zipfix 解码出来的条目没有 Attributes，拿它做链接预检等于悄悄关掉检查。
        archive = self._gbk_zip()
        entries = self.engine.list_entries(str(archive))
        self.assertTrue(any("中文" in e["path"] for e in entries))
        self.assertEqual(self.engine.snapshots.stats()["snapshots"], 0)
        with self._spy() as spy:
            self.engine.precheck_extract(str(archive))
        self.assertEqual(spy.call_count, 1, "预检必须自己列举一次")

    def test_invalidate_index_drops_snapshots(self):
        archive = self._sevenz()
        self.engine.list_entries(str(archive))
        self.assertEqual(self.engine.snapshots.stats()["snapshots"], 1)
        self.engine.invalidate_index(str(archive))
        self.assertEqual(self.engine.snapshots.stats()["snapshots"], 0)

    def test_entries_endpoint_returns_the_uncapped_list(self):
        archive = self._zip(count=805)
        handler = object.__new__(server.Handler)
        handler.ctx = SimpleNamespace(
            engine=self.engine,
            settings=SimpleNamespace(get=lambda key, default=None: default))
        handler._err = lambda message, code=400: {"ok": False, "error": message}
        handler._send = lambda code, body, ctype="": json.loads(body)
        with patch.object(server.keyring, "lookup", return_value=None):
            payload = handler._entries({"path": str(archive)})
        self.assertTrue(payload["ok"])
        self.assertEqual(len(payload["entries"]), 805)
        self.assertFalse(payload["savedPasswordUsed"])
        self.assertEqual(set(payload["entries"][0]),
                         {"path", "size", "packed", "modified", "isDir",
                          "encrypted", "crc", "method"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
