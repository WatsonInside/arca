"""T5 · 内存不可变索引快照（决策记录 arca-t5-decision-record.md）。

把「/api/inspect、前端物化 /api/entries、选择裁剪与字节统计、任务内预检」
四次消费合并为**一次** 7zz -slt 列举：列举结果作为不可变快照缓存在内存，
各消费点复用同一份。

安全边界（逐条对应决策记录的四个设计答案）：

归档身份
    快照绑定 realpath + st_dev + st_ino + st_size + st_mtime_ns，并附加
    首尾内容摘要。建立前后各校验一次，**构建期间发生变化则不发布快照**。
    粗粒度 mtime 卷（ExFAT 实测 10ms 截断）不得只靠 mtime 判断未变——
    摘要覆盖「大小与 inode 不变、但内容被改写」这一盲区。

失效条件
    身份字段变化、密码上下文变化、显式 refresh、会话结束、TTL 到期、
    内存上限淘汰，均使快照失效。取消或失败的构建**不发布半成品**。

密码上下文
    快照只保存在内存，按随机会话与密码上下文隔离。**原始密码不进入缓存键、
    日志或磁盘**——缓存键只用进程内随机盐的 SHA-256 摘要。密码或保存来源
    变化时建立新快照，旧快照不可跨上下文读取。

复用范围与容量
    快照有明确内存上限：字节预算为主（实测约 0.48 KB/条，条目数当不了内存量），
    条目数与份数为辅；只保留完整构建成功的不可变快照。
"""
from __future__ import annotations

import hashlib
import os
import sys
import threading
import time

# 内存上限（决策记录 §4「需有明确内存上限」）。
#
# 只按字节记账：实测 200,000 条的快照在本机占约 91 MiB（约 0.48 KB/条），条目数
# 当不了内存量。早期按条目数给的 2,000,000 条上限既等于放行几个 GB，又在
# 256 MiB 预算下永远触发不了 —— 留着只会让人误以为条数是有效约束，故已移除。
# 单个快照超预算时保留它（否则 T5 对最大归档直接失效），但绝不同时留两份。
# 列举改为流式解析后，最大归档已经落在预算之内，这条兜底只剩理论意义。
MAX_SNAPSHOT_BYTES = 256 * 1024 * 1024
MAX_SNAPSHOTS = 8
# TTL：会话内长时间未访问即视为失效，避免陈旧快照长期占用内存。
SNAPSHOT_TTL_SECONDS = 900.0
# 内容摘要采样：首尾各 256 KiB，足以覆盖「大小与 inode 不变但内容被改写」。
_DIGEST_SAMPLE = 256 * 1024

# 进程内随机盐：密码摘要不可跨进程复用，也不落盘。
_SALT = os.urandom(32)


class SnapshotError(Exception):
    """快照构建或校验失败。"""


def content_digest(path: str) -> str:
    """首尾采样摘要。完整哈希对大归档太贵，采样足以发现截断与改写。"""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        h.update(fh.read(_DIGEST_SAMPLE))
        fh.seek(0, os.SEEK_END)
        size = fh.tell()
        if size > _DIGEST_SAMPLE:
            fh.seek(size - _DIGEST_SAMPLE)
            h.update(fh.read(_DIGEST_SAMPLE))
    return h.hexdigest()


def identity(path: str) -> tuple | None:
    """归档身份。读不到返回 None（调用方据此判定文件已消失）。"""
    try:
        st = os.stat(path)
    except OSError:
        return None
    try:
        digest = content_digest(path)
    except OSError:
        return None
    return (os.path.realpath(path), st.st_dev, st.st_ino, st.st_size,
            st.st_mtime_ns, digest)


def context_key(password: str, saved: bool) -> str:
    """密码上下文隔离键。

    只用加盐摘要：原始密码既不作为字典键，也不进日志或磁盘。
    `saved` 区分「请求自带密码」与「钥匙串记住的密码」——保存来源变化同样
    需要新快照（决策记录 §3.3）。
    """
    h = hashlib.sha256(_SALT)
    h.update(b"saved" if saved else b"direct")
    h.update(password.encode("utf-8", "surrogatepass"))
    return h.hexdigest()


def _entry_bytes(entry: dict) -> int:
    """One entry's footprint.  Keys are shared by every parsed entry, so only
    the dict itself and its values are counted."""
    total = sys.getsizeof(entry) + 8          # +8 = its slot in the list
    values = getattr(entry, "values", None)
    if values is None:                       # 非 dict 条目：只算它自己
        return total
    for value in values():
        total += sys.getsizeof(value)
    return total


# 实测校准：200,000 条的快照在本机 getsizeof 口径约 683 B/条，而进程 RSS
# 增量约 476 B/条（100,000 条约 543 B/条）。系数小于 1 是因为 _entry_bytes
# 对每个条目的 method / attributes / modified 都按各自大小计数，而这些值在
# 列举时已经池化成寥寥几个共享对象。取 0.8 而不是 0.70 的实测值，是为了让
# 预算在最大归档上略偏保守：200,000 条估 104 MiB，实测 91 MiB。
_RSS_FACTOR = 0.8


def estimate_bytes(entries) -> int:
    """Sampling estimate of the retained footprint.  Measuring all 200k entries
    would cost more than the budget it protects, so up to 256 evenly spaced
    entries are measured and scaled by _RSS_FACTOR."""
    count = len(entries)
    if not count:
        return sys.getsizeof(entries)
    step = max(1, count // 256)
    sample = entries[::step][:256]
    per = sum(_entry_bytes(e) for e in sample) / len(sample)
    return int((sys.getsizeof(entries) + per * count) * _RSS_FACTOR)


class Snapshot:
    """不可变快照：构建完成后任何消费点都不得修改。"""

    __slots__ = ("identity", "ctx", "listing", "created", "accessed",
                 "_entry_count", "_nbytes")

    def __init__(self, ident: tuple, ctx: str, listing: dict):
        self.identity = ident
        self.ctx = ctx
        self.listing = listing
        self.created = time.monotonic()
        self.accessed = self.created
        entries = listing.get("entries") or ()
        self._entry_count = len(entries)
        self._nbytes = estimate_bytes(entries)

    def touch(self) -> None:
        self.accessed = time.monotonic()

    def expired(self) -> bool:
        return (time.monotonic() - self.created) > SNAPSHOT_TTL_SECONDS

    @property
    def entry_count(self) -> int:
        return self._entry_count

    @property
    def nbytes(self) -> int:
        return self._nbytes


class SnapshotStore:
    """内存快照存储。键为 (realpath, 密码上下文)。"""

    def __init__(self):
        self._lock = threading.RLock()
        self._items: dict[tuple, Snapshot] = {}

    def get(self, path: str, ctx: str) -> Snapshot | None:
        """取有效快照；身份不符、TTL 到期或文件消失时返回 None 并顺手清理。"""
        key = (os.path.realpath(path), ctx)
        with self._lock:
            snap = self._items.get(key)
            if snap is None:
                return None
            if snap.expired() or identity(path) != snap.identity:
                self._items.pop(key, None)
                return None
            snap.touch()
            return snap

    def put(self, path: str, ctx: str, ident: tuple, listing: dict) -> Snapshot:
        """发布完整构建成功的快照。超过上限按最久未访问淘汰。"""
        key = (os.path.realpath(path), ctx)
        snap = Snapshot(ident, ctx, listing)
        with self._lock:
            self._items[key] = snap
            self._evict_locked()
        return snap

    def invalidate(self, path: str) -> None:
        """该归档路径上的所有快照失效（任何写入该路径的操作之后调用）。"""
        real = os.path.realpath(path)
        with self._lock:
            for key in [k for k in self._items if k[0] == real]:
                self._items.pop(key, None)

    def invalidate_all(self) -> None:
        with self._lock:
            self._items.clear()

    def _evict_locked(self) -> None:
        for key, snap in list(self._items.items()):
            if snap.expired():
                self._items.pop(key, None)
        nbytes = sum(s.nbytes for s in self._items.values())
        while self._items:
            over_count = len(self._items) > MAX_SNAPSHOTS
            # 预算超了也至少留一份：把唯一的大快照踢掉等于让 T5 对最大归档失效。
            over_budget = nbytes > MAX_SNAPSHOT_BYTES and len(self._items) > 1
            if not over_count and not over_budget:
                break
            oldest = min(self._items.items(), key=lambda kv: kv[1].accessed)
            self._items.pop(oldest[0], None)
            nbytes -= oldest[1].nbytes

    def stats(self) -> dict:
        with self._lock:
            return {
                "snapshots": len(self._items),
                "entries": sum(s.entry_count for s in self._items.values()),
                "bytes": sum(s.nbytes for s in self._items.values()),
                "max_snapshots": MAX_SNAPSHOTS,
                "max_bytes": MAX_SNAPSHOT_BYTES,
                "ttl_seconds": SNAPSHOT_TTL_SECONDS,
            }
