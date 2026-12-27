/* 纯目录模型：能力边界、排序、过滤与窗口计算。
 *
 * 刻意不依赖 DOM 或状态：这样 Node 契约测试和 WKWebView 内运行的是同一份
 * 代码，滚动窗口的边界也能在无浏览器时被验证。
 */
(function (root, factory) {
  const api = factory();
  if (typeof module === 'object' && module.exports) module.exports = api;
  root.ArcaDirectory = api;
})(typeof globalThis !== 'undefined' ? globalThis : this, function () {
  'use strict';

  function supportsSearch(info, complete) {
    if (!info || complete !== true) return false;
    const type = String(info.type || '').toLowerCase();
    return type !== 'zst' && type !== 'tar.zst' && !info.single;
  }

  function orderedEntries(entries, flat = false) {
    const copy = Array.from(entries || []);
    if (flat) copy.sort((a, b) => {
      const ap = String(a.path || ''), bp = String(b.path || '');
      return ap < bp ? -1 : ap > bp ? 1 : 0;
    });
    else copy.sort((a, b) => Number(!!b.isDir) - Number(!!a.isDir));
    return copy;
  }

  function filterEntries(entries, query) {
    const needle = String(query || '').trim().toLowerCase();
    return orderedEntries(entries, true).filter((entry) =>
      !needle || String(entry.path || '').toLowerCase().includes(needle));
  }

  function windowRange(options) {
    const o = options || {};
    const total = Math.max(0, Math.floor(Number(o.total) || 0));
    const rowHeight = o.rowHeight === undefined ? 32 : Number(o.rowHeight);
    const viewportHeight = Number(o.viewportHeight);
    const maxRows = Math.max(1, Math.floor(Number(o.maxRows || 80)));
    const overscan = Math.max(0, Math.floor(Number(o.overscan ?? 8)));
    if (!Number.isFinite(rowHeight) || rowHeight <= 0 ||
        !Number.isFinite(viewportHeight) || viewportHeight < 0) {
      throw new RangeError('invalid directory viewport');
    }
    const scrollTop = Math.max(0, Number(o.scrollTop) || 0);
    const start = Math.min(total,
      Math.max(0, Math.floor(scrollTop / rowHeight) - overscan));
    const end = Math.min(total, Math.min(start + maxRows,
      Math.ceil((scrollTop + viewportHeight) / rowHeight) + overscan));
    return {start, end, topPad: start * rowHeight,
            bottomPad: (total - end) * rowHeight};
  }

  /** 可展示的逐条压缩大小；null 表示“未知/不可展示”，调用方显示—。
   *
   * 条目值本身不够：后端对不同格式的 packed 语义不同，必须结合归档 info
   * 判断。tar.zst 的条目 packed 是硬编码占位；solid 7Z 非首条被折叠成假 0。
   * 合法 0（如 STORED 空文件）必须保留，不能把所有 0 当成缺失。
   */
  function packedValue(entry, info) {
    if (!entry || entry.isDir) return null;
    const type = String((info && info.type) || '').toLowerCase();
    if (type === 'tar.zst') return null;
    if (type === '7z' && info && info.solid === true) return null;
    const packed = entry.packed;
    if (typeof packed !== 'number' || !Number.isFinite(packed) || packed < 0) return null;
    return packed;
  }

  return {supportsSearch, orderedEntries, filterEntries, windowRange, packedValue};
});
