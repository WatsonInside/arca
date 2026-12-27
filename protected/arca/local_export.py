"""Explicit user-selected read-only export of completed station results.

Pure stdlib and AppKit-free so policy, custody checks, race fences and capacity
rules can be unit-tested with synthetic data. ``arca.app`` supplies only the
NSOpenPanel callback (``open_panel``) and NSAlert callback (``confirm``), both
invoked on the main thread before the background streaming worker starts.

Invariants:
- Destination directory comes ONLY from the injected ``open_panel()`` callback.
  Callers passing any path/destDir parameter are rejected with ``code='params'``.
- Destination must be a real directory outside the entire station directory
  (not inside sessionOutput, the isolated run home, Fixtures, Data, Control, or
  the application resource/code tree). Only a visible foreground session
  (``visible=True``) with a verifiable ``session`` authority may export.
- Sources are limited to direct, non-dot children of ``scope.current_output()``
  (sessionOutput) for explicitly selected ``jobIds``:
    * compress: ``status == 'handed'`` (explicitly taken over) or committed
      ``status == 'done'`` NOT present in ``state.deliveries`` and not claimed by
      ``custody.reservations(state)``. Single-volume archives export as one file
      (e.g. ``a.zip``); split volumes export as the whole ``<name>.parts/``
      directory (``entryType='archive-set'``).
    * extract: ``status == 'done'`` and ``mode == 'fresh'`` (a standalone folder
      or file created by that extraction, never ``sessionOutput`` itself and
      never ``mode == 'merge'`` which can mix unrelated/pending files).
    * ``generated`` / pending-delivery / handoff-unconfirmed items are NEVER
      exported (``code='pending_handoff'`` / ``not_exportable``).
- No hidden/internal/preservation material is exported: any ``.``-prefixed
  name (``.arca-new-*``, ``.arca-preserved-*``, ``.arca-reviewed-*``,
  ``.preserved-*``, ``.install.json``, ``.DS_Store``), symlink, hardlinked file
  (``nlink != 1``), non-regular/non-directory file (FIFO/socket/device), foreign
  owner, dataless cloud placeholder, control-char name, casefold-colliding
  sibling, or object/name claimed by custody is REFUSED for the whole batch
  before any destination write (never silently skipped or partially mixed).
- Read-only source access: sources are opened ``O_RDONLY | O_NOFOLLOW | O_NONBLOCK``
  only and are NEVER modified, chmodded, moved, renamed, truncated or unlinked.
- No-overwrite destination: top-level names are checked against destination
  entries under NFD+casefold equivalence; any conflict refuses the batch with
  ``code='exists'`` (no overwrite, no auto-rename, no silent skip, no merging
  into pre-existing directories). Directories are created with ``os.mkdir``
  (``EEXIST`` fails), files with ``O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW``
  mode ``0o600``. Every directory component is walked via ``dir_fd`` with
  ``O_NOFOLLOW`` and pinned identity checks.
- Cross-volume streaming: copies stream bytes in bounded chunks (never link or
  rename source inodes) and work across filesystems with different ``st_dev``.
  Source stamps (inode, size, mtime, ctime, nlink, flags) are verified at open
  and again after reading; any change aborts and rolls back our copies.
- Capacity: prechecks ``capacity.available(dest_fd, external=True)`` (lazy or
  injected; keyword-only ``external=True``) AND raw ``fstatvfs`` free space so
  that ``available - payload >= 64 MiB`` and ``fstatvfs_free - payload >= 64 MiB``.
  OSError/import failure/non-int -> fail shut ``code='disk'`` (never a blind raw
  fallback that could breach workspace floors). Re-checked before confirm,
  after confirm, and periodically during copy (remaining bytes + 64 MiB floor).
- Cancellation and failure preservation: ``cancelExport``/``close`` only set a
  ``threading.Event`` checked per chunk. On cancel or error, ONLY inodes created
  by this run are unlinked (after verifying ``(st_dev, st_ino)`` through pinned
  ``dir_fd`` chains) and ONLY our own verified empty directories are removed via
  ``os.rmdir``. Pre-existing target entries and source files are never touched.
  If any created item cannot be accounted for or removed cleanly, status becomes
  ``failed`` with ``code='review'``, ``rolledBack=False`` and ``remainingPaths``
  for manual review (never force-deleted).
"""
from __future__ import annotations

from contextlib import contextmanager
import errno
import importlib
import json
import os
from pathlib import Path
import stat
import sys
import threading
import time
import types
import unicodedata
import uuid

MAX_ITEMS = 32
MIN_FREE_BYTES = 64 * 1024 * 1024          # >= 64 MiB reserve left on destination volume
CHUNK_BYTES = 256 * 1024                   # 256 KiB streaming chunk (cross-volume safe)
MAX_NAME_UTF8 = 255                        # APFS max UTF-8 component bytes
MAX_PATH_UTF8 = 1024
MAX_TREE_DEPTH = 64
MAX_TREE_FILES = 100000
MAX_EXCLUDED = 64
CAPACITY_RECHECK_BYTES = 32 * 1024 * 1024  # re-verify remaining capacity every 32 MiB
CAPACITY_RECHECK_SECONDS = 2.0

DATA_LESS_FLAG = getattr(stat, 'SF_DATALESS', 0x40000000)

_DIR_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
_SRC_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
_DST_OPEN_FLAGS = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                   | getattr(os, 'O_CLOEXEC', 0))

_METHODS = ('exportInfo', 'exportLocal', 'exportStatus', 'exportResult', 'cancelExport')


class ExportRejected(Exception):
    """Expected refusal; ``code`` is a stable machine code for bridge/UI/tests."""

    def __init__(self, code, message, extra=None):
        super().__init__(message)
        self.code = code
        self.extra = dict(extra or {})


class _Cancelled(Exception):
    """Internal control flow for cooperative cancellation of the worker."""


def _fold(name):
    """NFD + casefold key (matches APFS case-insensitive normalization)."""
    return unicodedata.normalize('NFD', name).casefold()


def _stamp(st):
    """Change-detection stamp excluding atime (reading updates atime)."""
    return (st.st_dev, st.st_ino, st.st_mode, st.st_nlink, st.st_size,
            st.st_mtime_ns, st.st_ctime_ns, getattr(st, 'st_flags', 0))


def _ident(st):
    return (st.st_dev, st.st_ino)


def _size_text(n):
    value = float(max(0, int(n)))
    for unit in ('B', 'KB', 'MB', 'GB', 'TB'):
        if value < 1024.0 or unit == 'TB':
            if unit == 'B':
                return '%d B' % int(value)
            return '%.1f %s' % (value, unit)
        value /= 1024.0
    return '%d B' % int(n)


def _load_arca_module(short_name):
    """Import a sibling arca module without importing layout or touching sys.path.

    Supports normal package import (``arca.local_export``) and standalone
    ``spec_from_file_location`` loading via an in-memory package namespace.
    """
    pkg = __package__
    if not pkg:
        name = '_arca_export_pkg'
        namespace = sys.modules.get(name)
        if namespace is None:
            namespace = types.ModuleType(name)
            namespace.__path__ = [os.path.dirname(os.path.abspath(__file__))]
            sys.modules[name] = namespace
        pkg = name
    return importlib.import_module('.' + short_name, pkg)


def _clean_abs_path(value):
    if type(value) is not str or not value or not value.startswith('/'):
        raise ExportRejected('path', '路径不是绝对路径')
    if '\0' in value or len(value.encode('utf-8')) > MAX_PATH_UTF8:
        raise ExportRejected('path', '路径包含 NUL 或长度超出限制')
    if value != '/':
        parts = value.split('/')
        if '..' in parts or '.' in parts[1:] or '' in parts[1:] or value.endswith('/'):
            raise ExportRejected('path', '路径包含未规范化或越界片段')
        if os.path.normpath(value) != value:
            raise ExportRejected('path', '路径未规范化')
    return value


def validate_export_name(name):
    """Validate a non-hidden exportable basename (no dotfiles/internal markers)."""
    if type(name) is not str or not name or name in ('.', '..'):
        raise ExportRejected('not_exportable', '无效的导出名称')
    if name.startswith('.'):
        raise ExportRejected('not_exportable', '包含隐藏或内部名称（以 . 开头），为保护保全件/待接管文件已拒绝')
    if '/' in name or '\\' in name or '\0' in name:
        raise ExportRejected('not_exportable', '名称包含路径分隔符或 NUL 字符')
    if not name.isprintable() or any(unicodedata.category(ch).startswith('C') for ch in name):
        raise ExportRejected('not_exportable', '名称包含不可打印或控制字符')
    if len(name.encode('utf-8')) > MAX_NAME_UTF8:
        raise ExportRejected('not_exportable', '名称超过 UTF-8 长度限制')
    return name


def _safe_title(value, fallback):
    if type(value) is str and value and value.isprintable() and len(value) <= 300:
        return value
    return fallback


def _is_under(child, parent):
    """True if canonical path ``child`` equals or lies inside ``parent``."""
    child = os.fspath(child)
    parent = os.fspath(parent)
    if parent == '/':
        return True
    return child == parent or child.startswith(parent.rstrip('/') + '/')


class LocalExportSession:
    """Per-window export controller. Callbacks run on main thread; copy on worker."""

    def __init__(self, scope, *, visible=False, open_panel=None, confirm=None, is_busy=None,
                 session=None, output_path=None, capacity_available=None,
                 available_fn=None, station_path=None, fsync=True,
                 chunk_bytes=CHUNK_BYTES):
        self.scope = scope
        self.visible = visible
        self._open_panel = open_panel or (lambda: [])
        self._confirm = confirm or (lambda summary: False)
        self._is_busy = is_busy
        self._session = session
        self._output_path = str(output_path) if output_path is not None else None
        self._capacity_available = capacity_available if capacity_available is not None else available_fn
        self._station_path = Path(station_path).resolve() if station_path is not None else None
        self._fsync = bool(fsync)
        if type(chunk_bytes) is not int or chunk_bytes < 1024 or chunk_bytes > 16 * 1024 * 1024:
            raise ValueError('invalid chunk_bytes')
        self._chunk_bytes = chunk_bytes

        self._cv = threading.Condition()
        self._admit_lock = threading.Lock()
        self._closed = False
        self._exporting = False
        self._export_id = None
        self._cancel_event = None
        self._thread = None
        self._state = 'idle'
        self._result = None
        self._progress = {
            'doneBytes': 0, 'totalBytes': 0, 'doneFiles': 0, 'totalFiles': 0,
            'currentName': '', 'names': [], 'targetDir': None,
        }

    # ---------------------------------------------------------------- lifecycle

    def close(self, timeout=2.0):
        """Signal cancellation and wait up to ``timeout`` seconds for rollback."""
        with self._cv:
            self._closed = True
            event = self._cancel_event
            thread = self._thread
            active = self._exporting and thread is not None and thread.is_alive()
            if active:
                if self._state == 'running':
                    self._state = 'cancelling'
                if event is not None:
                    event.set()
            self._cv.notify_all()
        if thread is not None and active and thread is not threading.current_thread():
            thread.join(max(0.0, float(timeout)))
        with self._cv:
            draining = bool(self._thread is not None and self._thread.is_alive())
            return {'closed': True, 'exportState': self._state, 'draining': draining}

    def _is_visible(self):
        v = self.visible
        try:
            return bool(v() if callable(v) else v)
        except Exception:
            return False

    def _busy_now(self):
        if self._is_busy is None:
            return False
        try:
            return bool(self._is_busy())
        except Exception:
            return True  # fail shut when busy state cannot be established

    # ---------------------------------------------------------------- dispatch

    def request(self, method, params=None):
        """Thread-safe bridge entry point. Never raises; always returns a dict."""
        try:
            if method not in _METHODS:
                return {'ok': False, 'code': 'method', 'error': '未知导出方法'}
            if params is None:
                params = {}
            if type(params) is not dict:
                return {'ok': False, 'code': 'params', 'error': '导出参数必须是对象'}
            if method == 'exportInfo':
                if params:
                    return {'ok': False, 'code': 'params', 'error': 'exportInfo 不接受参数'}
                return self._export_info()
            if method == 'exportLocal':
                return self._export_local(params)
            if method in ('exportStatus', 'exportResult'):
                if not set(params).issubset({'exportId'}) or (
                        'exportId' in params and type(params['exportId']) is not str):
                    return {'ok': False, 'code': 'params', 'error': '参数仅支持可选的 exportId 字符串'}
                if method == 'exportStatus':
                    return self._export_status(params.get('exportId'))
                return self._export_result(params.get('exportId'))
            # cancelExport
            if not set(params).issubset({'exportId'}) or (
                    'exportId' in params and type(params['exportId']) is not str):
                return {'ok': False, 'code': 'params', 'error': '参数仅支持可选的 exportId 字符串'}
            return self._cancel_export(params.get('exportId'))
        except ExportRejected as exc:
            out = {'ok': False, 'code': exc.code, 'error': str(exc)}
            for k, v in exc.extra.items():
                if k not in ('ok', 'error', 'code'):
                    out[k] = v
            return out
        except Exception:
            return {'ok': False, 'code': 'internal',
                    'error': '导出请求异常终止，源文件未被改动；如后台已有写入请查看导出结果核对'}

    # ---------------------------------------------------------------- snapshots

    def _current_output(self):
        raw = self._output_path
        if raw is None and self.scope is not None:
            try:
                out = self.scope.current_output()
            except Exception:
                return None
            raw = str(out) if out is not None else None
        if not raw:
            return None
        try:
            raw = _clean_abs_path(raw)
            if os.path.realpath(raw) != raw:
                return None
            st = os.lstat(raw)
        except Exception:
            return None
        if (not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode)
                or st.st_uid != os.getuid()):
            return None
        return raw

    def _take_snapshot(self):
        """Read an immutable custody/history/card snapshot on the calling thread.

        Never called from the background copy worker (avoids holding session
        operation slots open across shutdown/drain). Returns None when custody
        or ownership state cannot be confirmed.
        """
        if self._session is None:
            return None
        root = self._current_output()
        if root is None:
            return None
        try:
            with self._session.operation():
                view = self._session.current()
                # JobSnapshot is a filtered dict subclass; preserve those filtered values.
                jobs_list = [dict(card) for card in view.list()]
                with view.locked():
                    manager = view._checked()
                    state = manager._life.state
        except Exception:
            return None
        try:
            custody_mod = _load_arca_module('custody')
            guard = custody_mod.Guard(custody_mod.reservations(state))
        except Exception:
            # Never guess custody claims: refuse if the reservation index cannot
            # be built from validated delivery tickets.
            return None
        delivery_ids = {t.job_id for t in state.deliveries}
        # Same release-guard suppression as JobManager.history (jobs.py:705-708):
        # an item under an active release guard is not listed as free history.
        release_hidden = {t.job_id.removeprefix('release-') for t in getattr(state, 'releases', ())}
        history_items = []
        for row in state.history:
            if getattr(row, 'status', None) != 'done':
                continue
            if row.ticket.job_id in release_hidden:
                continue
            try:
                doc = json.loads(row.ticket.payload)
                item = doc.get('item')
                if type(item) is dict and type(item.get('id')) is str:
                    rec = dict(item)
                    rec.setdefault('kind', row.ticket.kind)
                    rec.setdefault('status', 'done')
                    history_items.append(rec)
            except Exception:
                continue
        return {
            'root': root, 'jobs': list(jobs_list or ()), 'state': state,
            'guard': guard, 'delivery_ids': delivery_ids,
            'history': history_items,
        }

    def _guard_blocked(self, guard, path, parent_ident, identity=None):
        try:
            found = guard.matches(Path(path), tuple(parent_ident), tuple(identity) if identity else None)
            if found:
                return True
            if identity is not None:
                key = tuple(identity)[:2]
                if guard.objects.get(key) or guard.folders.get(key):
                    return True
            return False
        except Exception:
            return True  # fail shut on any reservation check error

    # ------------------------------------------------------------ candidate plan

    def _evaluate_snapshot(self, snap, include_details=True):
        """Return (candidates, excluded) from one consistent custody snapshot.

        Only items passing custody, location, name and (when ``include_details``)
        full tree integrity scans appear in ``candidates``. The selected-by-id
        plan for copying is built separately by ``_build_selected_plan`` which
        re-checks every invariant.
        """
        root = snap['root']
        root_path = Path(root)
        guard = snap['guard']
        delivery_ids = snap['delivery_ids']
        uid = os.getuid()

        try:
            root_fd = os.open(root, _DIR_OPEN_FLAGS)
        except OSError:
            return [], []
        try:
            root_st = os.fstat(root_fd)
            root_ident = _ident(root_st)
            return self._list_results(snap, include_details, root_fd, root_ident)
        finally:
            os.close(root_fd)

    def _list_results(self, snap, include_details, root_fd, root_ident):
        root, guard, delivery_ids = snap['root'], snap['guard'], snap['delivery_ids']
        root_path, uid = Path(root), os.getuid()
        entries = []  # (id, kind, status_hint, rec, in_jobs)
        seen_ids = set()
        for rec in snap['jobs']:
            if type(rec) is not dict:
                continue
            jid = rec.get('id')
            kind = rec.get('kind')
            if type(jid) is not str or not jid or jid in seen_ids or kind not in ('compress', 'extract'):
                continue
            seen_ids.add(jid)
            entries.append((jid, kind, rec.get('status'), rec, True))
        for rec in snap['history']:
            jid = rec.get('id')
            kind = rec.get('kind')
            if type(jid) is not str or not jid or jid in seen_ids or kind not in ('compress', 'extract'):
                continue
            seen_ids.add(jid)
            entries.append((jid, kind, 'done', rec, False))

        candidates = []
        excluded = []

        def add_excluded(jid, kind, status, title, code, reason):
            if len(excluded) < MAX_EXCLUDED:
                excluded.append({
                    'id': jid, 'kind': kind, 'title': title, 'status': status,
                    'code': code, 'reason': reason,
                })

        # Also surface pending delivery tickets that no longer have a job card.
        card_ids = {rec.get('id') for rec in snap['jobs'] if type(rec) is dict}
        for t in snap['state'].deliveries:
            jid = t.job_id
            if jid in card_ids or jid in seen_ids:
                continue
            seen_ids.add(jid)
            label = '待接管归档'
            try:
                outs = json.loads(t.payload)['item']['outputs']
                if outs and isinstance(outs[0], str):
                    leaf = os.path.basename(outs[0].rstrip('/'))
                    if leaf and not leaf.startswith('.'):
                        label = leaf
            except Exception:
                pass
            add_excluded(jid, 'compress', 'generated', _safe_title(label, '待接管归档'),
                         'pending_handoff', '该压缩结果尚未手动接管，为避免导出未确认件而拒绝导出')

        for jid, kind, status, rec, in_jobs in entries:
            title = _safe_title(rec.get('title'), os.path.basename(str(rec.get('destPath') or '')) or kind)
            if jid in delivery_ids or status == 'generated':
                add_excluded(jid, kind, status or 'generated', title, 'pending_handoff',
                             '该归档仍在待接管列表中（未确认接管），不能导出')
                continue
            if kind == 'compress':
                if status not in ('handed', 'done'):
                    continue
                top, code, reason = self._compress_top(rec, root)
            else:
                if status != 'done':
                    continue
                mode = rec.get('mode')
                if mode != 'fresh':
                    if mode == 'merge':
                        add_excluded(jid, kind, status, title, 'merged_folder',
                                     '该解压结果合并进了既有目录（可能混有其他文件），不支持整目录导出')
                    else:
                        add_excluded(jid, kind, status, title, 'mode_unverified',
                                     '缺少独立目录（fresh）标记，无法确认未混入其他文件，拒绝导出')
                    continue
                top, code, reason = self._extract_top(rec, root, allow_mode_checked=True)
            if top is None:
                add_excluded(jid, kind, status, title, code or 'not_exportable', reason or '不符合导出条件')
                continue
            entry_path = root_path / top
            try:
                lst = os.lstat(entry_path)
            except OSError:
                add_excluded(jid, kind, status, title, 'source_changed',
                             '目标文件已不存在或暂时无法访问，请刷新列表')
                continue
            if (stat.S_ISLNK(lst.st_mode) or not (stat.S_ISDIR(lst.st_mode) or stat.S_ISREG(lst.st_mode))
                    or lst.st_uid != uid or (stat.S_ISREG(lst.st_mode) and lst.st_nlink != 1)):
                add_excluded(jid, kind, status, title, 'not_exportable',
                             '源不是当前用户拥有的普通文件或目录，或链接计数不为 1，或含符号链接')
                continue
            if self._guard_blocked(guard, entry_path, root_ident, _ident(lst)):
                add_excluded(jid, kind, status, title, 'not_exportable',
                             '源受未接管票据或归档保全声明保护，拒绝导出')
                continue

            entry_type = None
            if kind == 'compress':
                if stat.S_ISDIR(lst.st_mode):
                    if not top.endswith('.parts'):
                        add_excluded(jid, kind, status, title, 'not_exportable',
                                     '压缩目录产物不是标准 .parts 分卷目录')
                        continue
                    entry_type = 'archive-set'
                else:
                    entry_type = 'archive'
            else:
                entry_type = 'folder' if stat.S_ISDIR(lst.st_mode) else 'file'

            if include_details:
                try:
                    item_plan = self._scan_one(root_fd, root, top, root_ident, guard, entry_type)
                except ExportRejected as exc:
                    add_excluded(jid, kind, status, title, exc.code, str(exc))
                    continue
                except OSError:
                    add_excluded(jid, kind, status, title, 'source_changed',
                                 '扫描源文件时发生变化或不可读')
                    continue
                nbytes = item_plan['bytes']
                nfiles = item_plan['files']
            else:
                nbytes = lst.st_size if stat.S_ISREG(lst.st_mode) else 0
                nfiles = 0

            candidates.append({
                'id': jid, 'kind': kind, 'entryType': entry_type, 'title': title,
                'status': status, 'name': top, 'bytes': nbytes, 'files': nfiles,
                'sizeText': _size_text(nbytes),
                'finished': rec.get('finished') if type(rec.get('finished')) in (int, float) else None,
            })
        counts = {}
        for candidate in candidates:
            key = _fold(candidate['name'])
            counts[key] = counts.get(key, 0) + 1
        distinct = []
        for c in candidates:
            if counts[_fold(c['name'])] == 1:
                distinct.append(c)
            else:
                add_excluded(c['id'], c['kind'], c['status'], c['title'], 'ambiguous',
                             '多个任务指向同名结果，无法核实归属，请重新生成到新名称')
        return distinct, excluded

    @staticmethod
    def _rel_top(path, root):
        if type(path) is not str or '[REDACTED]' in path:
            return None
        try:
            path = _clean_abs_path(path)
        except ExportRejected:
            return None
        prefix = root.rstrip('/') + '/'
        if not path.startswith(prefix):
            return None
        parts = path[len(prefix):].split('/')
        top = parts[0]
        try:
            validate_export_name(top)
        except ExportRejected:
            return None
        return top, len(parts)

    def _compress_top(self, rec, root):
        outputs = rec.get('outputs')
        if type(outputs) not in (list, tuple) or not outputs:
            return None, 'not_exportable', '压缩任务没有可导出的产物路径（可能受保护隐藏）'
        tops = set()
        for p in outputs:
            parsed = self._rel_top(p, root)
            if parsed is None:
                return None, 'not_exportable', '产物不在本次输出目录内或名称含内部/非法标记'
            top, depth = parsed
            if depth > 1 and not top.endswith('.parts'):
                return None, 'not_exportable', '非分卷压缩产物出现非预期嵌套位置'
            tops.add(top)
        if len(tops) != 1:
            return None, 'not_exportable', '压缩任务产物分散在多个顶层位置，不支持合并导出'
        top = next(iter(tops))
        dest = rec.get('destPath')
        if dest:
            parsed_d = self._rel_top(dest, root)
            if parsed_d is not None and parsed_d[0] != top:
                return None, 'not_exportable', '任务输出目录与产物位置不一致'
        return top, None, None

    def _extract_top(self, rec, root, allow_mode_checked=False):
        dest = rec.get('destPath')
        outputs = rec.get('outputs') if type(rec.get('outputs')) in (list, tuple) else []
        if not dest and outputs:
            dest = outputs[0]
        parsed = self._rel_top(dest, root)
        if parsed is None:
            return None, 'not_exportable', '解压目标不在本次输出目录直属位置或路径无效'
        top, depth = parsed
        if depth != 1:
            return None, 'not_exportable', '解压目标不是本次输出目录的直属子项，不支持整目录导出'
        for p in outputs:
            pp = self._rel_top(p, root)
            if pp is None or pp[0] != top:
                return None, 'not_exportable', '解压产物分散在多个顶层位置'
        return top, None, None

    def _scan_one(self, root_fd, root, top, root_ident, guard, entry_type):
        """Build a parent-before-child node plan for one top-level source entry.

        Pure ``dir_fd`` + ``O_NOFOLLOW`` traversal. Refuses ANY dot entry,
        symlink, hardlinked file, non-regular special file, dataless placeholder,
        foreign ownership, custody claim, or casefold-colliding sibling.
        """
        uid = os.getuid()
        root_path = Path(root)

        def scan_dir(dfd, rel):
            depth = len(rel)
            if depth > MAX_TREE_DEPTH:
                raise ExportRejected('not_exportable', '目录层级超过导出支持深度（%d 层）' % MAX_TREE_DEPTH)
            try:
                dst = os.fstat(dfd)
            except OSError:
                raise ExportRejected('source_changed', '源目录在扫描时不可访问') from None
            dir_ident = _ident(dst)
            nodes = [{'kind': 'dir', 'rel': rel, 'name': rel[-1], 'dir_id': dir_ident}]
            try:
                names = sorted(os.listdir(dfd))
            except OSError:
                raise ExportRejected('source_changed', '源目录在扫描时发生变化，请重试') from None
            seen_fold = set()
            files = 0
            total_bytes = 0
            parent_ident_for_children = dir_ident
            for name in names:
                try:
                    validate_export_name(name)
                except ExportRejected as exc:
                    raise ExportRejected('not_exportable',
                                         '目录中包含隐藏、内部或非法名称的条目（如 . 开头文件），为保护未接管/保全文件已拒绝整批导出') from exc
                folded = _fold(name)
                if folded in seen_fold:
                    raise ExportRejected('not_exportable',
                                         '源目录内存在大小写或 Unicode 等价同名项，无法保证目标不覆盖')
                seen_fold.add(folded)
                try:
                    st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
                except OSError:
                    raise ExportRejected('source_changed', '源文件在扫描期间消失或不可读') from None
                if st.st_uid != uid:
                    raise ExportRejected('not_exportable', '目录中包含非当前用户拥有的文件，拒绝导出')
                if getattr(st, 'st_flags', 0) & DATA_LESS_FLAG:
                    raise ExportRejected('not_exportable', '目录中包含尚未下载到本机的云端占位文件，已拒绝（避免触发网络下载）')
                child_rel = rel + (name,)
                child_path = root_path.joinpath(*child_rel)
                if self._guard_blocked(guard, child_path, parent_ident_for_children, _ident(st)):
                    raise ExportRejected('not_exportable', '目录内包含受未接管票据或保全声明保护的对象，拒绝导出')
                if stat.S_ISLNK(st.st_mode):
                    raise ExportRejected('not_exportable', '导出目录中包含符号链接；不跟随链接，整批拒绝')
                if stat.S_ISREG(st.st_mode):
                    if st.st_nlink != 1:
                        raise ExportRejected('not_exportable', '导出目录中包含硬链接文件（链接数不为 1），已拒绝')
                    nodes.append({'kind': 'file', 'rel': child_rel, 'name': name,
                                  'size': st.st_size, 'stamp': _stamp(st)})
                    files += 1
                    total_bytes += st.st_size
                    if files > MAX_TREE_FILES:
                        raise ExportRejected('not_exportable', '目录内文件数量超过导出上限')
                elif stat.S_ISDIR(st.st_mode):
                    try:
                        sub_fd = os.open(name, _DIR_OPEN_FLAGS, dir_fd=dfd)
                    except OSError:
                        raise ExportRejected('source_changed', '无法安全打开源子目录') from None
                    try:
                        if not os.path.samestat(os.fstat(sub_fd), st):
                            raise ExportRejected('source_changed', '源子目录在打开时发生变化') from None
                        sub_nodes, sub_files, sub_bytes = scan_dir(sub_fd, child_rel)
                    finally:
                        os.close(sub_fd)
                    files += sub_files
                    total_bytes += sub_bytes
                    if files > MAX_TREE_FILES:
                        raise ExportRejected('not_exportable', '目录内文件数量超过导出上限')
                    nodes.extend(sub_nodes)
                else:
                    raise ExportRejected('not_exportable', '目录中包含特殊文件（管道、套接字或设备），已拒绝')
            return nodes, files, total_bytes

        try:
            lst = os.stat(top, dir_fd=root_fd, follow_symlinks=False)
        except OSError:
            raise ExportRejected('source_changed', '源项目不存在或已变化') from None
        validate_export_name(top)
        if stat.S_ISLNK(lst.st_mode):
            raise ExportRejected('not_exportable', '源项目是符号链接，拒绝导出')
        if lst.st_uid != uid or (getattr(lst, 'st_flags', 0) & DATA_LESS_FLAG):
            raise ExportRejected('not_exportable', '源项目所有者不符或是未下载的云端占位文件')

        if entry_type in ('archive', 'file'):
            if not stat.S_ISREG(lst.st_mode) or lst.st_nlink != 1:
                raise ExportRejected('not_exportable', '源文件不是链接数为 1 的普通文件')
            if self._guard_blocked(guard, root_path / top, root_ident, _ident(lst)):
                raise ExportRejected('not_exportable', '源文件受未接管票据或保全声明保护')
            return {
                'top': top, 'entryType': entry_type,
                'nodes': [{'kind': 'file', 'rel': (top,), 'name': top, 'size': lst.st_size, 'stamp': _stamp(lst)}],
                'files': 1, 'bytes': lst.st_size, 'top_is_dir': False,
            }
        if not stat.S_ISDIR(lst.st_mode):
            raise ExportRejected('not_exportable', '源目录类型不正确')
        if self._guard_blocked(guard, root_path / top, root_ident, _ident(lst)):
            raise ExportRejected('not_exportable', '源目录受未接管票据或保全声明保护')
        try:
            dfd = os.open(top, _DIR_OPEN_FLAGS, dir_fd=root_fd)
        except OSError:
            raise ExportRejected('source_changed', '无法安全打开源目录') from None
        try:
            if not os.path.samestat(os.fstat(dfd), lst):
                raise ExportRejected('source_changed', '源目录在打开时发生变化')
            nodes, files, total_bytes = scan_dir(dfd, (top,))
        finally:
            os.close(dfd)
        return {
            'top': top, 'entryType': entry_type, 'nodes': nodes,
            'files': files, 'bytes': total_bytes, 'top_is_dir': True,
        }

    # ----------------------------------------------------------------- exportInfo

    def _export_info(self):
        visible = self._is_visible()
        with self._cv:
            busy = self._exporting
            active_id = self._export_id if self._state in ('running', 'cancelling') else None
            closed = self._closed
        out = {
            'ok': True, 'supported': True, 'visible': visible, 'busy': busy,
            'closed': closed, 'activeExportId': active_id,
            'maxItems': MAX_ITEMS, 'minFreeBytes': MIN_FREE_BYTES,
            'noOverwrite': True, 'preservesHierarchy': True,
            'sourceRootName': '', 'candidates': [], 'excluded': [],
        }
        root = self._current_output()
        if root is not None:
            out['sourceRootName'] = os.path.basename(root.rstrip('/')) or root
        if not visible or closed:
            out['note'] = '窗口不可见或导出已关闭时不能导出'
            return out
        if root is None or self._session is None:
            out['unavailable'] = True
            out['note'] = '本次输出目录或会话保管状态不可用，暂不能核实接管与保全状态'
            return out
        snap = self._take_snapshot()
        if snap is None:
            out['unavailable'] = True
            out['note'] = '无法确认会话保管与接管状态，为保护未接管结果暂不列出可导选项'
            return out
        candidates, excluded = self._evaluate_snapshot(snap, include_details=True)
        out['candidates'] = candidates
        out['excluded'] = excluded
        return out

    # ------------------------------------------------------------ capacity & dest

    def _call_available(self, dest_fd):
        try:
            if self._capacity_available is not None:
                fn = self._capacity_available
                try:
                    return fn(dest_fd, external=True)
                except TypeError:
                    return fn(dest_fd)
            mod = _load_arca_module('capacity')
            return mod.available(dest_fd, external=True)
        except ExportRejected:
            raise
        except Exception:
            raise ExportRejected('disk', '无法核实目标真实可用空间（含容量底线检查），已停止导出') from None

    def _check_capacity(self, dest_fd, remaining_payload_bytes, *, label='目标磁盘可用余量不足'):
        if type(remaining_payload_bytes) is not int or remaining_payload_bytes < 0:
            raise ExportRejected('disk', '负载大小无效')
        raw = self._call_available(dest_fd)
        if isinstance(raw, bool) or type(raw) is not int or raw < 0:
            raise ExportRejected('disk', '目标可用空间数值无效，已停止导出')
        try:
            fs = os.fstatvfs(dest_fd)
            if fs.f_frsize <= 0 or fs.f_bavail < 0:
                raise OSError(errno.EIO, 'bad fstatvfs')
            raw_free = int(fs.f_bavail) * int(fs.f_frsize)
        except OSError:
            raise ExportRejected('disk', '无法读取目标磁盘剩余空间') from None
        if raw - remaining_payload_bytes < MIN_FREE_BYTES or raw_free - remaining_payload_bytes < MIN_FREE_BYTES:
            raise ExportRejected(
                'disk',
                '%s：保留至少 64 MiB 底线后空间不够（当前可分配余量 %s，本次还需 %s）'
                % (label, _size_text(raw), _size_text(remaining_payload_bytes)),
            )
        return min(raw, raw_free)

    def _station_roots(self, root):
        """Canonical station-internal roots that destinations must never enter."""
        candidates = []
        root_path = Path(root)
        candidates.append(root_path)
        candidates.append(root_path.parent)  # isolated run home (holds output-*, Fixtures, Library)
        if self.scope is not None:
            try:
                if getattr(self.scope, 'files', None):
                    candidates.append(Path(self.scope.files))
            except Exception:
                pass
            try:
                output = getattr(self.scope, 'output', None)
                binding = getattr(output, 'binding', None) if output is not None else None
                bhome = getattr(binding, 'home', None) if binding is not None else None
                if bhome is not None:
                    candidates.append(Path(bhome))          # legacy-<hex> profile dir
                    candidates.append(Path(bhome).parent)   # station Data root
                bfolder = getattr(binding, 'folder', None) if binding is not None else None
                if bfolder is not None:
                    candidates.append(Path(bfolder))
                    candidates.append(Path(bfolder).parent)
            except Exception:
                pass
        try:
            here = Path(os.path.realpath(__file__))
            app_src = here.parents[1]                       # .../Contents/Resources/protected
            candidates.append(app_src)
            resources = app_src.parent
            if resources.name == 'Resources' and resources.parent.name == 'Contents':
                candidates.append(resources.parents[1])     # the application, not all /Applications
        except Exception:
            pass
        if self._station_path is not None:
            candidates.append(self._station_path)
        # In a packaged host layout is already verified and resident in sys.modules;
        # read it via sys.modules so importing local_export NEVER triggers layout import.
        layout_mod = sys.modules.get('arca.layout') or sys.modules.get(__package__ + '.layout' if __package__ else '')
        if layout_mod is not None and getattr(layout_mod, 'PACKAGED', False):
            try:
                candidates.append(Path(layout_mod.DATA))
                candidates.append(Path(layout_mod.DATA).parent)
            except Exception:
                pass
        roots = set()
        for c in candidates:
            try:
                s = str(c)
                if s.startswith('/'):
                    roots.add(os.path.realpath(s))
            except Exception:
                continue
        return sorted(roots)

    def _open_selected_dest(self, raw_paths, session_root):
        """Validate panel-returned destination path and pin an open dir fd."""
        if raw_paths is None or raw_paths == [] or raw_paths == ():
            return None
        if isinstance(raw_paths, (str, bytes)) or not isinstance(raw_paths, (list, tuple)):
            raise ExportRejected('path', '目录选择返回了无效结果')
        if len(raw_paths) != 1:
            raise ExportRejected('path', '每次导出只能选择一个目标目录')
        raw = _clean_abs_path(raw_paths[0])
        try:
            st0 = os.lstat(raw)
        except OSError:
            raise ExportRejected('path', '所选目标目录不存在或不可访问') from None
        if stat.S_ISLNK(st0.st_mode) or not stat.S_ISDIR(st0.st_mode):
            raise ExportRejected('path', '所选目标必须是真实目录而非符号链接')
        if st0.st_uid != os.getuid():
            raise ExportRejected('path', '所选目标目录所有者必须是当前用户')
        canonical = os.path.realpath(raw)
        forbidden = self._station_roots(session_root)
        for base in forbidden:
            if _is_under(canonical, base):
                raise ExportRejected('scope', '目标位置位于应用站点目录内部，请选择应用站点目录以外的位置导出')
        fd = os.open(canonical, _DIR_OPEN_FLAGS)
        try:
            fst = os.fstat(fd)
            if not os.path.samestat(fst, st0) or not stat.S_ISDIR(fst.st_mode) or fst.st_uid != os.getuid():
                raise ExportRejected('path', '目标目录在打开时发生变化')
            return fd, canonical, fst
        except Exception:
            os.close(fd)
            raise

    def _dest_conflicts(self, dest_fd, names):
        try:
            existing = os.listdir(dest_fd)
        except OSError:
            raise ExportRejected('io', '无法读取目标目录列表') from None
        folded_existing = {}
        for name in existing:
            folded_existing.setdefault(_fold(name), name)
        conflicts = []
        for name in names:
            if _fold(name) in folded_existing:
                conflicts.append(name)
        return conflicts

    # ---------------------------------------------------------------- exportLocal

    def _cancelled_reply(self):
        return {
            'ok': True, 'started': False, 'cancelled': True, 'state': 'cancelled',
            'exportId': None, 'count': 0, 'bytes': 0, 'totalFiles': 0, 'totalBytes': 0,
            'names': [], 'paths': [],
        }

    def _build_selected_plan(self, snap, job_ids):
        """Resolve explicit ``jobIds`` into verified source plans (zero writes)."""
        root = snap['root']
        candidates, _excluded = self._evaluate_snapshot(snap, include_details=False)
        by_id = {c['id']: c for c in candidates}
        missing = [j for j in job_ids if j not in by_id]
        if missing:
            raise ExportRejected('stale_selection',
                                 '所选项目已不在可导出列表（可能未接管、已变化或状态不符），请刷新后重选',
                                 extra={'jobIds': list(job_ids), 'unavailableIds': missing})

        job_recs = {}
        for rec in snap['jobs']:
            if type(rec) is dict and type(rec.get('id')) is str and rec['id'] not in job_recs:
                job_recs[rec['id']] = rec
        for rec in snap['history']:
            if rec.get('id') not in job_recs:
                job_recs[rec['id']] = rec

        root_fd = os.open(root, _DIR_OPEN_FLAGS)
        try:
            root_ident = _ident(os.fstat(root_fd))
            if root_ident != _ident(os.lstat(root)) or os.path.realpath(root) != root:
                raise ExportRejected('source_changed', '本次输出目录在扫描前发生变化')
            items = []
            seen_top_fold = set()
            total_files = 0
            total_bytes = 0
            for jid in job_ids:
                rec = job_recs.get(jid) or {}
                kind = by_id[jid]['kind']
                entry_type = by_id[jid]['entryType']
                if kind == 'compress':
                    top, code, reason = self._compress_top(rec, root)
                else:
                    top, code, reason = self._extract_top(rec, root, allow_mode_checked=True)
                if top is None:
                    raise ExportRejected(code or 'not_exportable', reason or '所选项目不符合导出条件')
                if _fold(top) in seen_top_fold:
                    raise ExportRejected('exists', '所选项目的顶层名称存在大小写/Unicode 等价冲突，拒绝导出')
                seen_top_fold.add(_fold(top))
                item_plan = self._scan_one(root_fd, root, top, root_ident, snap['guard'], entry_type)
                item_plan['jobId'] = jid
                items.append(item_plan)
                total_files += item_plan['files']
                total_bytes += item_plan['bytes']
        finally:
            os.close(root_fd)
        names = [it['top'] for it in items]
        return {
            'root': root, 'items': items, 'names': names,
            'files': total_files, 'bytes': total_bytes,
            'root_ident': root_ident,
        }

    def _export_local(self, params):
        # Strictly reject caller-supplied paths/destDir: only jobIds are allowed.
        if set(params) != {'jobIds'}:
            return {'ok': False, 'code': 'params', 'error': '导出参数仅接受 {jobIds}，不接受任何路径参数'}
        job_ids = params['jobIds']
        if (type(job_ids) is not list or not 1 <= len(job_ids) <= MAX_ITEMS
                or any(type(j) is not str or not j for j in job_ids)
                or len(set(job_ids)) != len(job_ids)):
            return {'ok': False, 'code': 'params',
                    'error': 'jobIds 必须是 1 至 %d 个互不相同的非空字符串' % MAX_ITEMS}

        if not self._is_visible():
            return {'ok': False, 'code': 'hidden', 'error': '仅前台可见模式支持导出到本机目录'}
        if not self._admit_lock.acquire(blocking=False):
            return {'ok': False, 'code': 'busy', 'error': '已有导出正在进行，请完成或取消后再试'}

        handed_to_worker = False
        root_fd = None
        dest_fd = None
        try:
            with self._cv:
                if self._closed:
                    return {'ok': False, 'code': 'closed', 'error': '导出功能已关闭'}
                self._exporting = True
                pre_event = threading.Event()
                self._cancel_event = pre_event
            if self._session is None:
                raise ExportRejected('unavailable', '缺少会话保管状态来源，无法核实接管与保全信息，拒绝导出')
            if self._busy_now():
                raise ExportRejected('busy', '当前有任务或其他窗口操作正在进行，请完成后再导出')
            root = self._current_output()
            if root is None:
                raise ExportRejected('scope', '本次输出目录不可用或已变化')

            # Do not open a native panel for stale, unclaimed or ambiguous jobs.
            initial = self._take_snapshot()
            if initial is None or initial['root'] != root:
                raise ExportRejected('unavailable', '无法确认会话保管状态，未导出任何文件')
            selected_plan = self._build_selected_plan(initial, job_ids)

            # Main-thread native panel selection (never takes a path from params).
            try:
                raw_paths = self._open_panel()
            except Exception:
                raise ExportRejected('path', '打开目录选择面板失败') from None
            if pre_event.is_set():
                return self._cancelled_reply()
            selected = self._open_selected_dest(raw_paths, root)
            if selected is None:
                return self._cancelled_reply()
            dest_fd, dest_dir, dest_st = selected
            dest_ident = _ident(dest_st)

            root_fd = os.open(root, _DIR_OPEN_FLAGS)
            root_lstat = os.lstat(root)
            if not os.path.samestat(os.fstat(root_fd), root_lstat):
                raise ExportRejected('source_changed', '本次输出目录在打开时发生变化')

            # Phase 1: fresh snapshot + plan + conflict/capacity precheck BEFORE confirm.
            snap1 = self._take_snapshot()
            if snap1 is None or snap1['root'] != root:
                raise ExportRejected('unavailable', '无法确认会话保管状态，未导出任何文件')
            plan = self._build_selected_plan(snap1, job_ids)
            if plan != selected_plan:
                raise ExportRejected('source_changed', '选择目录期间所选结果已变化，请重新选择')
            conflicts = self._dest_conflicts(dest_fd, plan['names'])
            if conflicts:
                raise ExportRejected('exists',
                                     '目标位置已存在同名或等价名称项目（不覆盖、不自动改名、不跳过）：%s'
                                     % '、'.join(conflicts[:5]),
                                     extra={'conflicts': conflicts})
            self._check_capacity(dest_fd, plan['bytes'], label='目标可用空间不足以安全导出')

            # Build the custody guard for worker-time object claim checks from snap1.
            worker_guard = snap1['guard']

            summary = {
                'count': len(plan['items']),
                'totalFiles': plan['files'],
                'totalBytes': plan['bytes'],
                'bytes': plan['bytes'],
                'sizeText': _size_text(plan['bytes']),
                'names': list(plan['names']),
                'targetDir': dest_dir,
                'minFreeBytes': MIN_FREE_BYTES,
                'noOverwrite': True,
                'preservesHierarchy': True,
                'deletesSource': False,
                'items': [
                    {'name': it['top'], 'entryType': it['entryType'], 'files': it['files'], 'bytes': it['bytes']}
                    for it in plan['items']
                ],
            }
            try:
                approved = bool(self._confirm(summary))
            except Exception:
                raise ExportRejected('internal', '确认对话框执行失败，未写入任何文件') from None
            if not approved:
                return self._cancelled_reply()

            # Modal panel/alert ran a nested event loop: re-verify EVERYTHING.
            if pre_event.is_set():
                return self._cancelled_reply()
            with self._cv:
                if self._closed:
                    raise ExportRejected('closed', '确认期间导出窗口已关闭，未写入任何文件')
            if self._busy_now():
                raise ExportRejected('busy', '确认期间窗口进入忙碌状态，未写入任何文件')

            # Destination directory identity + station-exclusion recheck.
            dst_now = os.lstat(dest_dir)
            if (not stat.S_ISDIR(dst_now.st_mode) or not os.path.samestat(os.fstat(dest_fd), dst_now)
                    or _ident(dst_now) != dest_ident):
                raise ExportRejected('source_changed', '确认期间所选目标目录发生变化，未写入任何文件')
            for base in self._station_roots(root):
                if _is_under(dest_dir, base):
                    raise ExportRejected('scope', '目标位置不在允许范围内，已停止导出')

            # Fresh custody snapshot after modal closes: catches take-over/claim changes.
            snap2 = self._take_snapshot()
            if snap2 is None or snap2['root'] != root:
                raise ExportRejected('unavailable', '确认后无法确认会话保管状态，未写入任何文件')
            plan2 = self._build_selected_plan(snap2, job_ids)
            if plan2 != plan:
                raise ExportRejected('source_changed', '确认期间所选源项目发生变化，未写入任何文件')
            worker_guard = snap2['guard']

            if os.path.realpath(root) != root:
                # Never open a symlinked root path.
                raise ExportRejected('source_changed', '本次输出目录路径已变化')
            root_lstat_now = os.lstat(root)
            if (not os.path.samestat(os.fstat(root_fd), root_lstat_now)
                    or _ident(root_lstat_now) != plan2['root_ident']):
                raise ExportRejected('source_changed', '本次输出目录身份已变化，未写入任何文件')

            conflicts2 = self._dest_conflicts(dest_fd, plan2['names'])
            if conflicts2:
                raise ExportRejected('exists', '确认期间目标位置出现了同名项目，未写入任何文件',
                                     extra={'conflicts': conflicts2})
            self._check_capacity(dest_fd, plan2['bytes'], label='确认后目标可用余量不足')

            # All checks passed: close main-thread fds before worker opens its own.
            os.close(root_fd)
            root_fd = None
            os.close(dest_fd)
            dest_fd = None

            export_id = uuid.uuid4().hex
            event = threading.Event()
            with self._cv:
                if self._closed or pre_event.is_set() or event.is_set():
                    raise _Cancelled()
                self._export_id = export_id
                self._cancel_event = event
                self._state = 'running'
                self._result = None
                self._progress = {
                    'doneBytes': 0, 'totalBytes': plan2['bytes'],
                    'doneFiles': 0, 'totalFiles': plan2['files'],
                    'currentName': plan2['names'][0] if plan2['names'] else '',
                    'names': list(plan2['names']), 'targetDir': dest_dir,
                }
                self._thread = threading.Thread(
                    target=self._worker_main,
                    args=(export_id, plan2, dest_dir, dest_ident, event, worker_guard),
                    name='arca-local-export', daemon=True,
                )
                thread = self._thread
                thread.start()
                handed_to_worker = True  # worker finally releases _admit_lock
                self._cv.notify_all()

            return {
                'ok': True, 'started': True, 'cancelled': False, 'state': 'running',
                'exportId': export_id, 'count': len(plan2['names']),
                'totalFiles': plan2['files'], 'totalBytes': plan2['bytes'],
                'names': list(plan2['names']), 'targetDir': dest_dir, 'paths': [],
            }
        except _Cancelled:
            return self._cancelled_reply()
        except ExportRejected as exc:
            return {
                'ok': False, 'started': False, 'cancelled': False, 'code': exc.code,
                'error': str(exc), 'count': 0, 'bytes': 0, 'names': [], 'paths': [],
                **{k: v for k, v in exc.extra.items() if k not in ('ok', 'code', 'error')},
            }
        except OSError as exc:
            label = os.strerror(exc.errno) if exc.errno else 'I/O'
            code = 'disk' if exc.errno in (errno.ENOSPC, errno.EDQUOT) else 'io'
            return {'ok': False, 'started': False, 'cancelled': False, 'code': code,
                    'error': '导出准备失败（%s），未写入任何文件' % label, 'count': 0, 'bytes': 0,
                    'names': [], 'paths': []}
        except Exception:
            return {'ok': False, 'started': False, 'cancelled': False, 'code': 'internal',
                    'error': '导出准备异常终止，未写入任何文件，源文件未改动', 'count': 0,
                    'bytes': 0, 'names': [], 'paths': []}
        finally:
            if root_fd is not None:
                try:
                    os.close(root_fd)
                except OSError:
                    pass
            if dest_fd is not None:
                try:
                    os.close(dest_fd)
                except OSError:
                    pass
            with self._cv:
                if not handed_to_worker:
                    self._exporting = False
                    self._cv.notify_all()
            if not handed_to_worker:
                self._admit_lock.release()

    # ----------------------------------------------------------------- worker

    def _set_progress(self, *, add_bytes=0, add_files=0, current=None):
        with self._cv:
            if add_bytes:
                self._progress['doneBytes'] += add_bytes
            if add_files:
                self._progress['doneFiles'] += add_files
            if current is not None:
                self._progress['currentName'] = current

    def _open_dest_parent(self, dest_fd, rel, dir_idents):
        """Open ``dest_fd/rel`` via pinned dir_fd chain verifying created dir ids.

        Returns a fresh fd owned by caller (or raises OSError/ExportRejected).
        """
        fd = os.dup(dest_fd)
        try:
            for i, comp in enumerate(rel):
                validate_export_name(comp)
                nfd = os.open(comp, _DIR_OPEN_FLAGS, dir_fd=fd)
                try:
                    st = os.fstat(nfd)
                    expected = dir_idents.get(rel[:i + 1])
                    if expected is not None and _ident(st) != expected:
                        raise ExportRejected('source_changed', '目标目录身份在导出过程中发生变化')
                    if not stat.S_ISDIR(st.st_mode):
                        raise ExportRejected('source_changed', '目标路径中出现非目录组件')
                except Exception:
                    os.close(nfd)
                    raise
                os.close(fd)
                fd = nfd
            return fd
        except Exception:
            os.close(fd)
            raise

    @staticmethod
    def _open_source_parent(root_fd, rel):
        """Open source parent directory for ``rel[:-1]`` under root_fd (O_NOFOLLOW)."""
        fd = os.dup(root_fd)
        try:
            for comp in rel[:-1]:
                validate_export_name(comp)
                nfd = os.open(comp, _DIR_OPEN_FLAGS, dir_fd=fd)
                os.close(fd)
                fd = nfd
            return fd
        except Exception:
            os.close(fd)
            raise

    def _copy_file(self, sfd, node, dfd, event, dest_fd, remaining_after_bytes):
        """Stream one already-open verified source fd to already-created dest fd."""
        sst = os.fstat(sfd)
        if _stamp(sst) != node['stamp']:
            raise ExportRejected('source_changed', '源文件在复制开始前发生变化，已中止')
        size = node['size']
        if size == 0:
            if self._fsync:
                os.fsync(dfd)
            self._set_progress(add_files=1)
            return
        copied = 0
        last_check_time = time.monotonic()
        last_check_bytes = 0
        while copied < size:
            if event.is_set():
                raise _Cancelled()
            to_read = min(self._chunk_bytes, size - copied)
            try:
                data = os.read(sfd, to_read)
            except OSError:
                raise ExportRejected('io', '读取源文件失败，已中止导出') from None
            if not data:
                raise ExportRejected('source_changed', '源文件在读取期间缩短，已中止导出')
            mv = memoryview(data)
            pos = 0
            while pos < len(mv):
                if event.is_set():
                    raise _Cancelled()
                n = os.write(dfd, mv[pos:])
                if n is None or n <= 0:
                    raise OSError(errno.EIO, 'short write')
                pos += n
                copied += n
                self._set_progress(add_bytes=n)
            now = time.monotonic()
            if (copied - last_check_bytes >= CAPACITY_RECHECK_BYTES
                    or now - last_check_time >= CAPACITY_RECHECK_SECONDS):
                last_check_bytes = copied
                last_check_time = now
                still_needed = max(0, remaining_after_bytes - copied)
                self._check_capacity(dest_fd, still_needed,
                                     label='导出过程中目标可用空间低于 64 MiB 安全底线')
        sst_end = os.fstat(sfd)
        if _stamp(sst_end) != node['stamp']:
            raise ExportRejected('source_changed', '源文件在复制过程中被修改，已中止')
        try:
            os.fchmod(dfd, 0o600)
        except OSError:
            pass
        if self._fsync:
            try:
                os.fsync(dfd)
            except OSError as exc:
                code = 'disk' if exc.errno in (errno.ENOSPC, errno.EDQUOT) else 'io'
                raise ExportRejected(code, '同步导出文件到磁盘失败') from None
        self._set_progress(add_files=1)

    def _worker_main(self, export_id, plan, dest_dir, dest_ident, event, guard):
        root_fd = None
        dest_fd = None
        created = []           # list of (rel_tuple, 'file'|'dir', dev, ino)
        dir_idents = {}        # rel_tuple -> (dev, ino) for dirs we create
        remaining_after = plan['bytes']
        outcome_exc = None

        try:
            # Pin source and destination roots by the identities verified pre-start.
            root_fd = os.open(plan['root'], _DIR_OPEN_FLAGS)
            root_st = os.fstat(root_fd)
            if _ident(root_st) != plan['root_ident'] or os.path.realpath(plan['root']) != plan['root']:
                raise ExportRejected('source_changed', '启动复制前本次输出目录已变化')
            dest_fd = os.open(dest_dir, _DIR_OPEN_FLAGS)
            dest_st = os.fstat(dest_fd)
            if _ident(dest_st) != dest_ident or os.path.realpath(dest_dir) != dest_dir:
                raise ExportRejected('source_changed', '启动复制前目标目录已变化')

            # Map all planned directory ids only AFTER we create them (filled below).
            for item in plan['items']:
                for node in item['nodes']:
                    if event.is_set():
                        raise _Cancelled()
                    rel = node['rel']
                    if node['kind'] == 'dir':
                        parent_rel = rel[:-1]
                        pfd = self._open_dest_parent(dest_fd, parent_rel, dir_idents)
                        try:
                            try:
                                os.mkdir(rel[-1], 0o700, dir_fd=pfd)
                            except FileExistsError:
                                raise ExportRejected('exists', '目标位置出现同名项目（不覆盖），已中止并撤回副本') from None
                            except OSError as exc:
                                code = 'disk' if exc.errno in (errno.ENOSPC, errno.EDQUOT) else 'io'
                                raise ExportRejected(code, '创建目标子目录失败') from exc
                            dfd = os.open(rel[-1], _DIR_OPEN_FLAGS, dir_fd=pfd)
                            try:
                                os.fchmod(dfd, 0o700)
                            except OSError:
                                pass
                            st = os.fstat(dfd)
                            ident = _ident(st)
                            created.append((rel, 'dir', ident[0], ident[1]))
                            dir_idents[rel] = ident
                            os.close(dfd)
                        finally:
                            os.close(pfd)
                    else:
                        # Re-check object claims by inode right before reading.
                        s_parent = self._open_source_parent(root_fd, rel)
                        sfd = None
                        try:
                            try:
                                sfd = os.open(rel[-1], _SRC_OPEN_FLAGS, dir_fd=s_parent)
                            except OSError:
                                raise ExportRejected('source_changed', '源文件在复制时已不可安全打开') from None
                            st = os.fstat(sfd)
                            if (not stat.S_ISREG(st.st_mode) or st.st_nlink != 1
                                    or st.st_uid != os.getuid()
                                    or (getattr(st, 'st_flags', 0) & DATA_LESS_FLAG)
                                    or _ident(st) in (guard.objects if guard is not None else {})
                                    or _ident(st) in (guard.folders if guard is not None else {})):
                                raise ExportRejected('source_changed', '源文件状态或保全声明发生变化，已中止')
                            # Create destination exclusively (never overwrite).
                            d_parent = self._open_dest_parent(dest_fd, rel[:-1], dir_idents)
                            dfd = None
                            try:
                                try:
                                    dfd = os.open(rel[-1], _DST_OPEN_FLAGS, 0o600, dir_fd=d_parent)
                                except FileExistsError:
                                    raise ExportRejected('exists', '目标位置出现同名文件（不覆盖），已中止并撤回副本') from None
                                except OSError as exc:
                                    code = 'disk' if exc.errno in (errno.ENOSPC, errno.EDQUOT) else 'io'
                                    raise ExportRejected(code, '在目标位置创建文件失败') from exc
                                dst = os.fstat(dfd)
                                dident = _ident(dst)
                                created.append((rel, 'file', dident[0], dident[1]))
                                self._set_progress(current='/'.join(rel))
                                self._copy_file(sfd, node, dfd, event, dest_fd,
                                                remaining_after)
                            finally:
                                if dfd is not None:
                                    os.close(dfd)
                                os.close(d_parent)
                            remaining_after -= node['size']
                        finally:
                            if sfd is not None:
                                os.close(sfd)
                            os.close(s_parent)

            if event.is_set():
                raise _Cancelled()
            if self._fsync:
                for it in plan['items']:
                    if it['top_is_dir']:
                        dfd = self._open_dest_parent(dest_fd, (it['top'],), dir_idents)
                        try:
                            os.fsync(dfd)
                        finally:
                            os.close(dfd)
                os.fsync(dest_fd)

            paths = [os.path.join(dest_dir, n) for n in plan['names']]
            result = {
                'ok': True, 'cancelled': False, 'state': 'done', 'exportId': export_id,
                'count': len(plan['names']), 'bytes': plan['bytes'], 'files': plan['files'],
                'names': list(plan['names']), 'paths': paths, 'targetDir': dest_dir,
                'rolledBack': False,
            }
            with self._cv:
                self._result = result
                self._state = 'done'
                self._cv.notify_all()
        except BaseException as exc:
            outcome_exc = exc
        finally:
            if root_fd is not None:
                try:
                    os.close(root_fd)
                except OSError:
                    pass
            if dest_fd is not None:
                try:
                    os.close(dest_fd)
                except OSError:
                    pass

            if outcome_exc is not None:
                is_cancel = isinstance(outcome_exc, _Cancelled)
                clean, remaining_paths = self._rollback(
                    created, dir_idents, dest_dir, dest_ident, plan['names'])
                if not clean:
                    result = {
                        'ok': False, 'cancelled': False, 'state': 'failed', 'code': 'review',
                        'exportId': export_id, 'rolledBack': False,
                        'remainingPaths': remaining_paths,
                        'error': ('导出中止后部分本次新建副本无法安全撤回，已停止操作。'
                                  '请人工核对并保留/检查目标位置中的剩余项目，勿直接重试（站内源文件未改动）'),
                        'count': 0, 'bytes': 0, 'files': 0, 'names': list(plan['names']),
                        'paths': [], 'targetDir': dest_dir,
                    }
                elif is_cancel:
                    result = {
                        'ok': False, 'cancelled': True, 'state': 'cancelled', 'code': 'cancelled',
                        'exportId': export_id, 'rolledBack': True,
                        'error': '已取消导出；本次创建的部分副本已撤回，站内源文件未改动',
                        'count': 0, 'bytes': 0, 'files': 0, 'names': [],
                        'paths': [], 'targetDir': dest_dir,
                    }
                elif isinstance(outcome_exc, ExportRejected):
                    result = {
                        'ok': False, 'cancelled': False, 'state': 'failed', 'code': outcome_exc.code,
                        'exportId': export_id, 'rolledBack': True,
                        'error': str(outcome_exc) + '（已撤回本次新建的部分副本，站内源文件未改动）',
                        'count': 0, 'bytes': 0, 'files': 0, 'names': [],
                        'paths': [], 'targetDir': dest_dir,
                    }
                else:
                    err_no = getattr(outcome_exc, 'errno', None)
                    code = 'disk' if err_no in (errno.ENOSPC, errno.EDQUOT) else 'io'
                    label = os.strerror(err_no) if err_no else 'I/O'
                    result = {
                        'ok': False, 'cancelled': False, 'state': 'failed', 'code': code,
                        'exportId': export_id, 'rolledBack': True,
                        'error': '导出失败（%s）；已撤回本次新建的部分副本，站内源文件未改动' % label,
                        'count': 0, 'bytes': 0, 'files': 0, 'names': [],
                        'paths': [], 'targetDir': dest_dir,
                    }
                with self._cv:
                    self._result = result
                    self._state = result['state']
                    self._progress['currentName'] = ''
                    self._cv.notify_all()

            with self._cv:
                self._exporting = False
                self._cv.notify_all()
            self._admit_lock.release()

    def _rollback(self, created, dir_idents, dest_dir, dest_ident, names):
        """Remove ONLY this run's verified created files and empty dirs.

        Never touches pre-existing entries, never follows links, never recurses
        over unknown files. Returns ``(clean, remaining_top_level_paths)``.
        """
        remaining_tops = set()
        root_fd = None
        try:
            try:
                root_fd = os.open(dest_dir, _DIR_OPEN_FLAGS)
            except OSError:
                # Cannot pin destination root: do not guess or force-delete.
                return False, [os.path.join(dest_dir, n) for n in names if self._top_created(created, n)]
            st = os.fstat(root_fd)
            if _ident(st) != dest_ident or not stat.S_ISDIR(st.st_mode):
                return False, [os.path.join(dest_dir, n) for n in names if self._top_created(created, n)]

            def open_verified_parent(parent_rel):
                fd = os.dup(root_fd)
                try:
                    for i, comp in enumerate(parent_rel):
                        nfd = os.open(comp, _DIR_OPEN_FLAGS, dir_fd=fd)
                        nst = os.fstat(nfd)
                        expected = dir_idents.get(parent_rel[:i + 1])
                        if expected is None or _ident(nst) != expected or not stat.S_ISDIR(nst.st_mode):
                            os.close(nfd)
                            os.close(fd)
                            return None
                        os.close(fd)
                        fd = nfd
                    return fd
                except Exception:
                    try:
                        os.close(fd)
                    except Exception:
                        pass
                    return None

            for rel, kind, dev, ino in reversed(created):
                top = rel[0]
                pfd = open_verified_parent(rel[:-1])
                if pfd is None:
                    remaining_tops.add(top)
                    continue
                try:
                    try:
                        st = os.stat(rel[-1], dir_fd=pfd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        remaining_tops.add(top)
                        continue
                    if _ident(st) != (dev, ino):
                        # Entry was replaced by someone/something else: leave it alone.
                        remaining_tops.add(top)
                        continue
                    if kind == 'file':
                        if not stat.S_ISREG(st.st_mode):
                            remaining_tops.add(top)
                            continue
                        try:
                            os.unlink(rel[-1], dir_fd=pfd)
                        except OSError:
                            remaining_tops.add(top)
                    else:
                        if not stat.S_ISDIR(st.st_mode):
                            remaining_tops.add(top)
                            continue
                        try:
                            os.rmdir(rel[-1], dir_fd=pfd)
                        except OSError:
                            # ENOTEMPTY (unexpected/foreign content) or failure: never force.
                            remaining_tops.add(top)
                finally:
                    try:
                        os.close(pfd)
                    except OSError:
                        pass
            if self._fsync:
                try:
                    os.fsync(root_fd)
                except OSError:
                    pass
        finally:
            if root_fd is not None:
                try:
                    os.close(root_fd)
                except OSError:
                    pass
        remaining = [os.path.join(dest_dir, n) for n in names if n in remaining_tops]
        return len(remaining_tops) == 0, remaining

    @staticmethod
    def _top_created(created, top):
        return any(rel and rel[0] == top for rel, _k, _d, _i in created)

    # --------------------------------------------------------- status & result

    def _export_status(self, export_id=None):
        with self._cv:
            if export_id is not None and export_id != self._export_id:
                return {'ok': False, 'code': 'no_export', 'error': '导出编号不匹配或已被新导出替代',
                        'exportId': export_id}
            if self._export_id is None:
                return {
                    'ok': True, 'exportId': None, 'state': 'idle',
                    'doneBytes': 0, 'totalBytes': 0, 'percent': 0.0,
                    'doneFiles': 0, 'totalFiles': 0, 'currentName': '',
                    'count': 0, 'names': [], 'targetDir': None,
                    'closed': self._closed, 'result': None,
                }
            total = self._progress['totalBytes']
            done = self._progress['doneBytes']
            percent = 100.0 if total <= 0 and self._state == 'done' else (
                min(100.0, max(0.0, done * 100.0 / total)) if total > 0 else 0.0)
            return {
                'ok': True, 'exportId': self._export_id, 'state': self._state,
                'doneBytes': done, 'totalBytes': total, 'percent': round(percent, 2),
                'doneFiles': self._progress['doneFiles'],
                'totalFiles': self._progress['totalFiles'],
                'currentName': self._progress['currentName'],
                'count': len(self._progress['names']),
                'names': list(self._progress['names']),
                'targetDir': self._progress['targetDir'],
                'closed': self._closed,
                'result': dict(self._result) if self._result is not None else None,
            }

    def _export_result(self, export_id=None):
        with self._cv:
            if self._export_id is None or (export_id is not None and export_id != self._export_id):
                return {'ok': False, 'code': 'no_export', 'error': '没有对应的导出记录'}
            if self._result is not None and self._state in ('done', 'cancelled', 'failed'):
                return dict(self._result)
            total = self._progress['totalBytes']
            done = self._progress['doneBytes']
            percent = min(100.0, max(0.0, done * 100.0 / total)) if total > 0 else 0.0
            return {
                'ok': True, 'pending': True, 'state': self._state,
                'exportId': self._export_id, 'doneBytes': done,
                'totalBytes': total, 'percent': round(percent, 2),
            }

    def _cancel_export(self, export_id=None):
        with self._cv:
            current_id = self._export_id
            if self._exporting and (export_id is None or export_id == current_id):
                event = self._cancel_event
                if event is not None:
                    event.set()
                if self._state == 'running':
                    self._state = 'cancelling'
                self._cv.notify_all()
                return {
                    'ok': True, 'exportId': current_id,
                    'cancelRequested': True, 'state': self._state,
                }
            if current_id is None or (export_id is not None and export_id != current_id):
                return {'ok': True, 'exportId': export_id, 'cancelRequested': False, 'state': self._state}
            self._cv.notify_all()
            return {
                'ok': True, 'exportId': current_id,
                'cancelRequested': False, 'state': self._state,
            }
