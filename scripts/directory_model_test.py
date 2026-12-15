#!/usr/bin/env python3
"""Task 1：纯目录模型契约测试。

每个用例通过 Node 加载真实的 src/arca/web/directory.js，避免在 Python 里
复制一份实现。模块缺失时 Node 直接报错，测试必须以失败开始（TDD）。
"""
from __future__ import annotations

import pathlib
import subprocess
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
MODULE = ROOT / "src" / "arca" / "web" / "directory.js"


class DirectoryModelTests(unittest.TestCase):
    def node(self, source: str) -> None:
        script = (
            "const assert = require('node:assert/strict');"
            f"const d = require({str(MODULE)!r});"
            + source
        )
        proc = subprocess.run(["node", "-e", script], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)

    def test_zip_requires_complete_snapshot(self):
        self.node("assert.equal(d.supportsSearch({type:'zip'}, false), false);"
                  "assert.equal(d.supportsSearch({type:'zip'}, true), true);")

    def test_zstd_variants_never_open_search(self):
        self.node("for (const info of [{type:'zst'}, {type:'tar.zst'},"
                  "{type:'zip',single:true}])"
                  "assert.equal(d.supportsSearch(info, true), false);")

    def test_filter_matches_deep_full_path_case_insensitively(self):
        self.node("const rows=[{path:'Root/Readme.txt',isDir:false},"
                  "{path:'root/深层/目标.TXT',isDir:false}];"
                  "assert.deepEqual(d.filterEntries(rows,'深层/目标').map(e=>e.path),"
                  "['root/深层/目标.TXT']);")

    def test_empty_and_whitespace_query_return_all_flat(self):
        self.node("const rows=[{path:'b.txt',isDir:false},{path:'A',isDir:true},"
                  "{path:'a.txt',isDir:false}];"
                  "assert.deepEqual(d.filterEntries(rows,'').map(e=>e.path),"
                  "['A','a.txt','b.txt']);"
                  "assert.deepEqual(d.filterEntries(rows,'   ').map(e=>e.path),"
                  "['A','a.txt','b.txt']);")

    def test_filter_no_match_returns_empty(self):
        self.node("const rows=[{path:'a/1.txt',isDir:false}];"
                  "assert.deepEqual(d.filterEntries(rows,'nope'), []);")

    def test_filter_chinese_path(self):
        self.node("const rows=[{path:'素材/交付/清单.txt',isDir:false},"
                  "{path:'素材/草稿.psd',isDir:false}];"
                  "assert.deepEqual(d.filterEntries(rows,'交付').map(e=>e.path),"
                  "['素材/交付/清单.txt']);")

    def test_ordered_entries_does_not_mutate_input(self):
        self.node("const rows=[{path:'b.txt',isDir:false},{path:'A',isDir:true},"
                  "{path:'a.txt',isDir:false}];const before=JSON.stringify(rows);"
                  "d.orderedEntries(rows);d.orderedEntries(rows,true);"
                  "assert.equal(JSON.stringify(rows),before);")

    def test_browse_mode_puts_directories_first_stably(self):
        self.node("const rows=[{path:'d2',isDir:true},{path:'f1',isDir:false},"
                  "{path:'d1',isDir:true},{path:'f2',isDir:false}];"
                  "assert.deepEqual(d.orderedEntries(rows).map(e=>e.path),"
                  "['d2','d1','f1','f2']);")

    def test_flat_mode_sorts_by_full_path_codepoints(self):
        self.node("const rows=[{path:'z/2.txt',isDir:false},{path:'a.txt',isDir:false},"
                  "{path:'z/1.txt',isDir:false}];"
                  "assert.deepEqual(d.orderedEntries(rows,true).map(e=>e.path),"
                  "['a.txt','z/1.txt','z/2.txt']);")

    def test_window_first_page(self):
        self.node("const r=d.windowRange({total:1000,scrollTop:0,"
                  "viewportHeight:320,rowHeight:32,overscan:8,maxRows:80});"
                  "assert.deepEqual(r,{start:0,end:18,topPad:0,bottomPad:982*32});")

    def test_window_middle_page(self):
        self.node("const r=d.windowRange({total:1000,scrollTop:3200,"
                  "viewportHeight:320,rowHeight:32,overscan:8,maxRows:80});"
                  "assert.deepEqual(r,{start:92,end:118,topPad:92*32,bottomPad:882*32});")

    def test_window_last_page(self):
        self.node("const r=d.windowRange({total:1000,scrollTop:31680,"
                  "viewportHeight:320,rowHeight:32,overscan:8,maxRows:80});"
                  "assert.deepEqual(r,{start:982,end:1000,topPad:982*32,bottomPad:0});")

    def test_window_empty_list(self):
        self.node("assert.deepEqual(d.windowRange({total:0,scrollTop:0,"
                  "viewportHeight:320}),{start:0,end:0,topPad:0,bottomPad:0});")

    def test_window_huge_viewport_is_capped_at_max_rows(self):
        self.node("const r=d.windowRange({total:1000,scrollTop:0,"
                  "viewportHeight:100000});"
                  "assert.equal(r.end-r.start,80);")

    def test_window_negative_scroll_is_normalized(self):
        self.node("const r=d.windowRange({total:100,scrollTop:-50,"
                  "viewportHeight:64});"
                  "assert.equal(r.start,0);assert.equal(r.topPad,0);")

    def test_window_invalid_dimensions_throw_range_error(self):
        self.node("assert.throws(()=>d.windowRange({total:10,scrollTop:0,"
                  "viewportHeight:100,rowHeight:0}), RangeError);"
                  "assert.throws(()=>d.windowRange({total:10,scrollTop:0,"
                  "viewportHeight:-1}), RangeError);"
                  "assert.throws(()=>d.windowRange({total:10,scrollTop:0}),"
                  "RangeError);")

    # ---- Task 5：默认隐藏的“压缩后大小”列，packed 值必须按格式上下文解释 ----

    def test_packed_directory_always_missing(self):
        self.node("assert.equal(d.packedValue({path:'dir/',isDir:true,packed:123},"
                  "{type:'zip'}), null);"
                  "assert.equal(d.packedValue({path:'dir/',isDir:true},"
                  "{type:'7z',solid:false}), null);")

    def test_packed_invalid_values_are_missing(self):
        # 缺失/非法/负数都必须是 null；调用方据此显示“—”，而不是伪造 0 B。
        self.node("const e=(packed)=>({path:'a.txt',isDir:false,packed});"
                  "for (const v of [undefined,null,'','12','abc',NaN,Infinity,-Infinity,-1,true])"
                  "assert.equal(d.packedValue(e(v),{type:'zip'}), null, String(v));"
                  "assert.equal(d.packedValue(null,{type:'zip'}), null);")

    def test_packed_valid_zero_and_positive_are_kept(self):
        self.node("const e=(packed)=>({path:'a.txt',isDir:false,packed});"
                  "assert.equal(d.packedValue(e(0),{type:'zip'}), 0);"
                  "assert.equal(d.packedValue(e(2),{type:'zip'}), 2);"
                  "assert.equal(d.packedValue(e(123456),{type:'zip'}), 123456);")

    def test_packed_zip_deflate_empty_file_keeps_two_bytes(self):
        # deflate 的 0 字节文件仍带元数据，compress_size=2，不能与缺失混为一谈。
        self.node("assert.equal(d.packedValue({path:'empty.txt',isDir:false,packed:2},"
                  "{type:'zip'}), 2);")

    def test_packed_zip_stored_empty_file_keeps_zero_bytes(self):
        # STORED 的 0 字节文件 compress_size=0 是真实值，必须保留合法 0。
        self.node("assert.equal(d.packedValue({path:'empty.txt',isDir:false,packed:0},"
                  "{type:'zip'}), 0);")

    def test_packed_tar_zst_is_always_missing(self):
        # tar.zst 条目的 packed 是后端硬编码占位 0，任何数值都不能展示。
        self.node("for (const packed of [0,123,5200])"
                  "assert.equal(d.packedValue({path:'a.txt',isDir:false,packed},"
                  "{type:'tar.zst'}), null);")

    def test_packed_solid_7z_is_always_missing(self):
        # solid 7Z 非首条的 Packed Size 为空串被后端折叠成假 0，只能整表显示—。
        self.node("for (const packed of [0,4251,5200])"
                  "assert.equal(d.packedValue({path:'a.txt',isDir:false,packed},"
                  "{type:'7z',solid:true}), null);")

    def test_packed_non_solid_7z_keeps_real_value(self):
        self.node("assert.equal(d.packedValue({path:'empty.txt',isDir:false,packed:0},"
                  "{type:'7z',solid:false}), 0);"
                  "assert.equal(d.packedValue({path:'text.txt',isDir:false,packed:78},"
                  "{type:'7z',solid:false}), 78);")

    def test_packed_solid_rar_keeps_real_value(self):
        # RAR 即使 solid，每条也有真实压缩大小。
        self.node("assert.equal(d.packedValue({path:'a.txt',isDir:false,packed:28},"
                  "{type:'rar5',solid:true}), 28);")

    def test_packed_bare_zst_keeps_stream_size(self):
        # 裸 zst 的 packed 是整流物理大小，可以展示。
        self.node("assert.equal(d.packedValue({path:'inside',isDir:false,packed:40},"
                  "{type:'zst',single:true}), 40);")

    def test_packed_type_is_case_insensitive_and_info_is_optional(self):
        self.node("assert.equal(d.packedValue({path:'a.txt',isDir:false,packed:2},"
                  "{type:'TAR.ZST'}), null);"
                  "assert.equal(d.packedValue({path:'a.txt',isDir:false,packed:2},"
                  "{type:'7Z',solid:true}), null);"
                  "assert.equal(d.packedValue({path:'a.txt',isDir:false,packed:2}), 2);")


if __name__ == "__main__":
    unittest.main(verbosity=2)
