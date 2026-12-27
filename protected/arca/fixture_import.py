"""Confirmed, read-only local file & folder import into isolated Fixtures.

Pure stdlib + ``arca.capacity`` (stdlib-only) and AppKit-free so policy, race
checks and capacity rules can be unit-tested with synthetic files. ``arca.app``
supplies only NSOpenPanel and NSAlert.

Invariants:
- Only a visible foreground host (``visible=True``) may open the panel.
- Callers never pass paths: only paths returned by the injected ``open_panel``
  (which wraps NSOpenPanel) can be imported. Hidden mode never opens a panel.
  ``importLocal`` only accepts optional ``{'kind': 'files'|'folder'|'both'}``.
- Panel cancel or confirm decline performs ZERO filesystem writes.
- Hierarchy is preserved: top-level ``a.txt`` -> ``Fixtures/a.txt``; top-level
  folder ``A`` -> ``Fixtures/A/...``. Hidden dot-prefixed items inside folders
  (``.DS_Store`` etc.) are skipped and counted (dot-prefixed symlinks still refuse
  the batch). Explicit top-level dot-prefixed names are refused.
- Sources are opened read-only ``O_NOFOLLOW`` only, never written, chmodded,
  renamed or unlinked. Symlinks (including symlink path components and symlinks
  anywhere inside folders), hardlinks (file ``nlink != 1``), special files
  (FIFOs, sockets, devices), dataless cloud placeholders, non-current-owner
  items, internal-station paths (Fixtures, app_home, Data, station root,
  sessionOutput) and sources changing during confirmation or copy are refused.
- Destination directories are mode ``0o700`` and files ``0o600`` (uid = current
  user, same ``st_dev`` as Fixtures, file ``nlink == 1``), created with
  ``O_EXCL``/``mkdir`` relative to pinned ``dir_fd`` chains with ``O_NOFOLLOW``.
  Existing names are NEVER overwritten, renamed or merged (case/Unicode-folded
  name collisions are refused too).
- Capacity uses real remaining budget from ``capacity.available(fixtures_fd)``
  (which already subtracts the 6 GiB workspace floor); callers reserve
  ``batch_bytes + MIN_FREE_BYTES`` (64 MiB on top).
  No fixed 8 MiB per-file / 16 MiB batch / 16 MiB Fixtures cap remains. Count,
  depth and name limits keep paths compatible with ``checkpoint.relative``
  (``'Fixtures/' + rel`` has ``<= 12`` parts) and ``FixtureScope.input_identity``.
- A pending marker (``.arca-import-pending``) blocks selection during writes and
  after interrupted imports. Rollback removes ONLY our own newly created files
  (verified by dev/ino) and our own newly created empty directories (verified by
  dev/ino, ``rmdir`` only, never recursive). Any uncertain rollback/sync keeps
  the pending marker and reports ``review`` (never falsely claims clean undo).

Explicitly UNSUPPORTED (by design, never silently performed):
- Unconfirmed drag-and-drop imports (drop paths still require confirm approval).
- Finder / LaunchServices "Open With" / ``application:openFile(s):`` / OS ``open`` events.
- Reading real files automatically without panel selection + explicit confirmation.
- Symlink/alias resolution, hardlinks (files with nlink > 1), dataless cloud files,
  FIFOs, Unix sockets, block/character devices, or items with non-UTF-8-safe/control names.
- Hidden mode (``--hidden``) and headless mode (``--headless``) imports.
- Overwriting, renaming or merging with existing entries in Fixtures.
- Selecting destination folders or changing Offline ``destDir`` (sessionOutput only).
"""

from contextlib import contextmanager
import errno
import inspect
import os
from pathlib import Path
import stat
import threading
import unicodedata

PENDING = '.arca-import-pending'

# Count / depth / name limits (aligned with FixtureScope.input_identity,
# checkpoint.relative (parts <= 12 including 'Fixtures') and LocalPicker headroom).
MAX_SELECTION_ITEMS = 64                    # top-level items per panel selection
MAX_FILES_PER_BATCH = MAX_SELECTION_ITEMS   # legacy alias for top-level count
MAX_BATCH_FILES = 512                       # total regular files per batch
MAX_BATCH_DIRS = 128                        # total directories created per batch (incl. top folders)
MAX_FIXTURES_ENTRIES = 200                  # max top-level entries in Fixtures
MAX_FIXTURES_ITEMS = 900                    # max total files+dirs inside Fixtures (leaves headroom < MAX_COUNT)
MAX_REL_DEPTH = 11                          # max path parts relative to Fixtures (incl. leaf name)
MIN_FREE_BYTES = 64 * 1024 * 1024           # extra reserve on top of capacity.available() and batch bytes
MAX_NAME_UTF8 = 200
MAX_SOURCE_PATH_UTF8 = 1024
CHUNK_BYTES = 64 * 1024
CAPACITY_CHECK_BYTES = 4 * 1024 * 1024      # re-check live capacity every ~4 MiB written within a file
DATA_LESS_FLAG = getattr(stat, 'SF_DATALESS', 0x40000000)

# Legacy constant names kept importable for callers that introspect them; values are
# None because fixed MiB byte caps are replaced by real remaining capacity.
MAX_FILE_BYTES = None
MAX_BATCH_BYTES = None
MAX_FIXTURES_BYTES = None

VALID_KINDS = ('files', 'folder', 'both')

UNSUPPORTED = (
    '未经确认自动导入拖放文件',
    'Finder“打开方式”/application:openFile(s):/系统 open 事件自动读取（一律拒绝）',
    '未经原生选择或拖入并显式确认读取文件内容',
    '符号链接/替身/别名、硬链接（普通文件 nlink>1）、云端占位（dataless）文件',
    'FIFO、Unix socket、块/字符设备等特殊文件，或名称含控制字符/以点开头的顶层项目',
    '未打开工作区窗口时导入',
    '覆盖、改名或合并 导入区 中已有同名（含大小写/Unicode 等价）文件或文件夹',
    '导入时指定目标子目录或修改输出目录（始终仅写入 导入区 根目录）',
)

_DIR_OPEN_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, 'O_CLOEXEC', 0)
_SRC_OPEN_FLAGS = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | getattr(os, 'O_CLOEXEC', 0)
_DST_OPEN_FLAGS = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
                   | getattr(os, 'O_CLOEXEC', 0))


class ImportRejected(Exception):
    """Expected refusal; ``code`` is a short stable machine code for UI/tests."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def review():
    return ImportRejected('review', '导入状态待核对。请暂停操作，保留导入区和源文件，勿重试。')


def ensure_clear(fd):
    try:
        os.stat(PENDING, dir_fd=fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    except OSError:
        raise review() from None
    raise review()


def _fold(name):
    """Case-insensitive, NFC-normalized comparison key (matches typical APFS)."""
    return unicodedata.normalize('NFC', name).casefold()


def _stamp(st):
    """Change-detection stamp. Excludes atime (reading updates atime)."""
    return (st.st_dev, st.st_ino, st.st_mode, st.st_nlink, st.st_size,
            st.st_mtime_ns, st.st_ctime_ns, getattr(st, 'st_flags', 0))


def validate_name(name):
    """Validate a destination basename compatible with LocalPicker & checkpoint."""
    if not isinstance(name, str) or not name or name in ('.', '..'):
        raise ImportRejected('name', '无效文件名：不能为空或点目录')
    if name.startswith('.'):
        raise ImportRejected('name', '不支持隐藏文件（以 . 开头的文件名不会出现在导入列表中）')
    if '/' in name or '\\' in name or '\0' in name:
        raise ImportRejected('name', '文件名不能包含路径分隔符或 NUL 字符')
    if name.strip() != name or name.endswith('.'):
        raise ImportRejected('name', '文件名首尾不能包含空白或以句点结尾')
    if any(unicodedata.category(ch).startswith('C') for ch in name):
        raise ImportRejected('name', '文件名不能包含换行、制表或其他控制/格式字符')
    if not name.isprintable():
        raise ImportRejected('name', '文件名包含不可打印字符')
    if len(name.encode('utf-8')) > MAX_NAME_UTF8:
        raise ImportRejected('name', f'文件名过长（UTF-8 编码不能超过 {MAX_NAME_UTF8} 字节）')
    return name


def clean_abs_path(value):
    """Strict absolute normalized path (rejects '..', '//', trailing '/', NUL, relative)."""
    if not isinstance(value, str) or not value or not value.startswith('/'):
        raise ImportRejected('path', '文件面板返回了非绝对路径')
    if '\0' in value or len(value.encode('utf-8')) > MAX_SOURCE_PATH_UTF8:
        raise ImportRejected('path', '路径包含 NUL 或长度超出限制')
    parts = value.split('/')
    if '..' in parts or '.' in parts[1:] or '' in parts[1:] or value.endswith('/'):
        raise ImportRejected('path', '路径包含未规范化或越界片段')
    if os.path.normpath(value) != value:
        raise ImportRejected('path', '路径未规范化')
    return value


def paths_from_urls(urls):
    """Convert NSOpenPanel URLs to raw path strings without resolving symlinks.

    Non-file or non-local-host URLs become '' so validation refuses the batch
    explicitly instead of silently dropping items.
    """
    out = []
    for url in urls or ():
        try:
            if not url.isFileURL() or url.host() not in (None, '', 'localhost'):
                out.append('')
                continue
            p = url.path()
            out.append(str(p) if p is not None else '')
        except Exception:
            out.append('')
    return out


def _human_size(num):
    num = max(0, int(num))
    if num >= (1 << 30):
        return f'{num / (1 << 30):.2f} GiB'
    if num >= (1 << 20):
        return f'{num / (1 << 20):.1f} MiB'
    if num >= (1 << 10):
        return f'{num / (1 << 10):.1f} KiB'
    return f'{num} B'


def _validate_source_stat(st, uid):
    if not stat.S_ISREG(st.st_mode):
        raise ImportRejected('not_regular', '仅支持普通文件（不支持链接、管道或套接字）')
    if st.st_nlink != 1:
        raise ImportRejected('hardlink', '不支持硬链接文件（链接计数必须等于 1）')
    if st.st_uid != uid:
        raise ImportRejected('owner', '文件所有者必须是当前用户')
    if getattr(st, 'st_flags', 0) & DATA_LESS_FLAG:
        raise ImportRejected('dataless', '不支持尚未下载到本机的云端占位文件（避免触发网络下载）')
    if st.st_size < 0:
        raise ImportRejected('stat', '无法确认源文件大小')


def _free_bytes(fd):
    v = os.fstatvfs(fd)
    return int(v.f_bavail) * int(v.f_frsize)


def _unlink_if_ours(fixtures_fd, name, dev, ino):
    """Unlink ONLY when the dir entry still resolves to our exact created inode.

    Never follows links, never removes a file another writer moved into ``name``.
    Returns True iff this call unlinked the matching inode.
    """
    return _unlink_at_if_ours(fixtures_fd, name, dev, ino)


def _unlink_at_if_ours(parent_fd, name, dev, ino):
    for _ in range(2):
        try:
            st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except OSError:
            return False
        if (st.st_dev != dev or st.st_ino != ino or not stat.S_ISREG(st.st_mode)
                or st.st_nlink != 1):
            return False
    try:
        os.unlink(name, dir_fd=parent_fd)
        return True
    except OSError:
        return False


def _rmdir_if_ours(parent_fd, name, dev, ino, uid):
    """Remove ONLY an empty directory we created (never recursive, never follows links)."""
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except OSError:
        return False
    if (st.st_dev != dev or st.st_ino != ino or not stat.S_ISDIR(st.st_mode)
            or st.st_uid != uid):
        return False
    try:
        os.rmdir(name, dir_fd=parent_fd)
        return True
    except OSError:
        return False


def _scan_fixtures(fixtures_fd, uid=None, max_items=None):
    """Return (top_count, total_items, set_of_top_folded_names, set_of_top_names).

    Walks subdirectories with dir_fd + follow_symlinks=False and never descends
    into symlinks. ``max_items`` bounds work on huge trees (stops early).
    """
    names = os.listdir(fixtures_fd)
    folded = set()
    top_exact = set()
    total = 0

    def walk_dir(fd, depth):
        nonlocal total
        entries = os.listdir(fd)
        total += len(entries)
        for entry in entries:
            if max_items is not None and total > max_items:
                return
            try:
                st = os.stat(entry, dir_fd=fd, follow_symlinks=False)
            except OSError:
                raise ImportRejected('dir_changed', '导入区 内容正在变化，请稍后重试')
            if stat.S_ISDIR(st.st_mode) and depth < 64:
                child = os.open(entry, _DIR_OPEN_FLAGS, dir_fd=fd)
                try:
                    walk_dir(child, depth + 1)
                finally:
                    os.close(child)

    for name in names:
        folded.add(_fold(name))
        top_exact.add(name)
    total = len(names)
    for name in names:
        if max_items is not None and total > max_items:
            break
        try:
            st = os.stat(name, dir_fd=fixtures_fd, follow_symlinks=False)
        except OSError:
            raise ImportRejected('dir_changed', '导入区 内容正在变化，请稍后重试')
        if stat.S_ISDIR(st.st_mode):
            try:
                child = os.open(name, _DIR_OPEN_FLAGS, dir_fd=fixtures_fd)
            except OSError:
                raise ImportRejected('dir_changed', '导入区 内容正在变化，请稍后重试')
            try:
                walk_dir(child, 1)
            finally:
                os.close(child)
    return len(names), total, folded, top_exact


def _scan_fixtures_basic(fixtures_fd, uid=None):
    """Legacy 3-tuple (entry_count, regular_bytes_top, folded_top_names)."""
    names = os.listdir(fixtures_fd)
    total = 0
    folded = set()
    for name in names:
        folded.add(_fold(name))
        try:
            st = os.stat(name, dir_fd=fixtures_fd, follow_symlinks=False)
        except OSError:
            raise ImportRejected('dir_changed', '导入区 内容正在变化，请稍后重试')
        if stat.S_ISREG(st.st_mode):
            total += st.st_size
    return len(names), total, folded


def _accepts_positional_arg(fn):
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return False
    for p in sig.parameters.values():
        if p.kind in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD, p.VAR_POSITIONAL):
            return True
    return False


def _is_within(path, root):
    """True iff path == root or path is inside root (both already absolute)."""
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:
        return False


class LocalImportSession:
    """One per-window import controller. All callbacks run on the main thread."""

    def __init__(self, scope, *, visible=False, open_panel, confirm, is_busy=None,
                 fixtures_path=None, fsync=True, kind='both', available_fn=None,
                 station_path=None):
        if kind not in VALID_KINDS:
            raise ValueError('invalid import kind')
        self.scope = scope
        self.visible = bool(visible)
        self.kind = kind
        self._open_panel = open_panel
        self._open_panel_takes_kind = _accepts_positional_arg(open_panel)
        self._confirm = confirm
        self._is_busy = is_busy
        self._available_fn = available_fn
        self._available_takes_arg = (
            _accepts_positional_arg(available_fn) if available_fn is not None else False)
        if fixtures_path is not None:
            self._fixtures_path = Path(fixtures_path)
        elif scope is not None and hasattr(scope, 'files'):
            self._fixtures_path = Path(scope.files)
        else:
            self._fixtures_path = None
        self._station_path = Path(station_path) if station_path is not None else None
        self._fsync = fsync
        self._lock = threading.Lock()
        self._closed = False

    def close(self):
        self._closed = True

    def _busy_now(self):
        if self._closed:
            return True
        if self._is_busy is None:
            return False
        try:
            return bool(self._is_busy())
        except Exception:
            return True  # fail shut when busy state cannot be established

    def _fixtures_identity_ok(self, fixtures_fd, fixtures_path, expected_stat):
        try:
            now_fd = os.fstat(fixtures_fd)
            now_lstat = os.lstat(fixtures_path)
        except OSError:
            return False
        if not (os.path.samestat(now_fd, expected_stat)
                and os.path.samestat(now_lstat, expected_stat)):
            return False
        if stat.S_IMODE(now_fd.st_mode) != 0o700 or now_fd.st_uid != os.getuid():
            return False
        if self.scope is not None and hasattr(self.scope, 'identity_of'):
            try:
                ident = self.scope.identity_of(str(fixtures_path), directory=True)
            except Exception:
                return False
            if not ident or ident[0] != now_fd.st_dev or ident[1] != now_fd.st_ino:
                return False
        return True

    @contextmanager
    def _open_fixtures_dir(self):
        path = self._fixtures_path
        if path is None or not path.is_absolute():
            raise ImportRejected('scope', '缺少 导入目录')
        raw = str(path)
        try:
            st0 = os.lstat(raw)
        except OSError:
            raise ImportRejected('scope', '无法访问 导入目录')
        uid = os.getuid()
        if not stat.S_ISDIR(st0.st_mode) or stat.S_ISLNK(st0.st_mode):
            raise ImportRejected('scope', '导入区 必须是真实目录而非链接')
        if st0.st_uid != uid or stat.S_IMODE(st0.st_mode) != 0o700:
            raise ImportRejected('scope', '导入目录权限或所有者不正确')
        if os.path.realpath(raw) != raw:
            raise ImportRejected('scope', '导入区 路径包含符号链接成分')
        if self.scope is not None and hasattr(self.scope, 'identity_of'):
            try:
                ident = self.scope.identity_of(raw, directory=True)
            except Exception:
                ident = None
            if not ident or ident[0] != st0.st_dev or ident[1] != st0.st_ino:
                raise ImportRejected('scope', '导入目录与当前受保护工作区身份不一致')
        fd = os.open(raw, _DIR_OPEN_FLAGS)
        try:
            st = os.fstat(fd)
            if (not os.path.samestat(st, st0) or not stat.S_ISDIR(st.st_mode)
                    or st.st_uid != uid or stat.S_IMODE(st.st_mode) != 0o700):
                raise ImportRejected('scope', '导入目录在打开时发生变化')
            yield fd, path, st
        finally:
            os.close(fd)

    # ---------------------------------------------------------------- capacity

    def _available(self, fixtures_fd):
        """Real remaining capacity budget in bytes, or raise ImportRejected('disk')."""
        try:
            if self._available_fn is not None:
                raw = (self._available_fn(fixtures_fd) if self._available_takes_arg
                       else self._available_fn())
            else:
                from .capacity import available as cap_available
                raw = cap_available(fixtures_fd)
        except ImportRejected:
            raise
        except Exception:
            raise ImportRejected('disk', '无法核对目标真实可用空间，未写入文件') from None
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            raise ImportRejected('disk', '目标可用空间数值无效，未写入文件')
        return int(raw)

    def _available_or_none(self):
        try:
            with self._open_fixtures_dir() as (fixtures_fd, _p, _st):
                avail = self._available(fixtures_fd)
                return max(0, avail - MIN_FREE_BYTES)
        except Exception:
            return None

    def _check_live_space(self, fixtures_fd, needed_bytes):
        """Ensure capacity.available still covers needed_bytes + MIN_FREE_BYTES."""
        avail = self._available(fixtures_fd)
        needed = int(needed_bytes) + MIN_FREE_BYTES
        if avail < needed:
            raise ImportRejected(
                'disk',
                '目标可用空间不足：剩余待写约 %s，当前可用预算 %s（需另保留 %s 余量）'
                % (_human_size(max(0, needed_bytes)), _human_size(avail), _human_size(MIN_FREE_BYTES)))
        try:
            raw_free = _free_bytes(fixtures_fd)
        except OSError:
            raise ImportRejected('disk', '无法核对目标磁盘余量，已取消导入') from None
        if raw_free < needed:
            raise ImportRejected('disk', '目标磁盘剩余空间不足，已取消导入')
        return avail

    # ---------------------------------------------------------- protected paths

    def _protected_roots(self, fixtures_path):
        """Absolute normalized roots that must never be imported or enveloped."""
        fx = os.path.abspath(str(fixtures_path))
        roots = {fx}
        resources = Path(__file__).resolve().parents[2]
        if resources.parts[-2:] == ('Contents', 'Resources'):
            roots.add(str(resources.parents[1]))
        parent = os.path.dirname(fx)
        parent_name = os.path.basename(parent)
        # app_home is <Data>/run-<hex>/ containing Fixtures + Library (+ output-*).
        is_run_home = parent_name.startswith('run-') and len(parent_name) > 4
        has_library = os.path.lexists(os.path.join(parent, 'Library'))
        if is_run_home or has_library:
            roots.add(parent)
        gp = os.path.dirname(parent)
        if os.path.basename(gp) == 'Data':
            roots.add(gp)                      # <station>/Data (legacy-*, started, selection)
            roots.add(os.path.dirname(gp))     # <station> root (app bundle, Control, point-*)
        if self._station_path is not None:
            roots.add(os.path.abspath(str(self._station_path)))
            roots.add(os.path.realpath(str(self._station_path)))
        current_output = getattr(self.scope, 'current_output', None) if self.scope is not None else None
        if callable(current_output):
            try:
                out = current_output()
            except Exception:
                out = None
            if out is not None:
                out_abs = os.path.abspath(str(out))
                roots.add(out_abs)
                roots.add(os.path.realpath(out_abs))
        expanded = set(roots)
        for r in list(roots):
            if r:
                expanded.add(os.path.realpath(r))
        expanded.discard('/')
        # Keep '/' only if Fixtures itself were '/' (impossible: mode 0700 user Fixtures), never allow '/' as root.
        return sorted(expanded)

    def _check_source_not_inside(self, p, protected_roots, is_dir):
        """Refuse sources inside station roots or ancestor dirs enveloping them."""
        rp = os.path.realpath(p)
        for root in protected_roots:
            # Inside (or equal to) a protected root -> inside station.
            if _is_within(p, root) or _is_within(rp, root):
                raise ImportRejected('inside', '所选路径位于受保护工作区或应用内部，不能导入')
            # Ancestor directory of a protected root would recursively swallow the station.
            if is_dir and (_is_within(root, p) or _is_within(root, rp)):
                raise ImportRejected('inside', '所选文件夹包含受保护工作区或应用，不能导入')

    # ------------------------------------------------------------ plan building

    def _build_plan(self, raw_paths, fixtures_fd, uid, fixtures_path, kind='both'):
        if not isinstance(raw_paths, (list, tuple)):
            raise ImportRejected('path', '文件面板返回值格式无效')
        if len(raw_paths) == 0:
            raise ImportRejected('empty', '未选择文件或文件夹')
        if len(raw_paths) > MAX_SELECTION_ITEMS:
            raise ImportRejected('count', f'单次最多选择 {MAX_SELECTION_ITEMS} 个顶层项目')

        protected_roots = self._protected_roots(fixtures_path)
        fixtures_dev = os.fstat(fixtures_fd).st_dev

        seen_exact = set()
        seen_folded = set()
        top_entries = []
        dirs = []         # pre-order: parent always precedes child
        files = []
        skipped = []
        skipped_count = 0
        batch_bytes = 0

        def add_dir(rel, src, stamp):
            if len(rel) > MAX_REL_DEPTH:
                raise ImportRejected(
                    'depth', f'目录层级过深：相对 导入区 路径段数不能超过 {MAX_REL_DEPTH}（含 导入区 前缀总段数不超过 12）')
            if len(dirs) >= MAX_BATCH_DIRS:
                raise ImportRejected('count', f'单批最多创建 {MAX_BATCH_DIRS} 个文件夹（含所选顶层文件夹）')
            rec = {'rel': rel, 'rel_str': '/'.join(rel), 'src': src, 'stamp': stamp, 'entries': frozenset()}
            dirs.append(rec)
            return rec

        def add_file(rel, src, st):
            nonlocal batch_bytes
            if len(rel) > MAX_REL_DEPTH:
                raise ImportRejected(
                    'depth', f'文件层级过深：相对 导入区 路径段数不能超过 {MAX_REL_DEPTH}（含 导入区 前缀总段数不超过 12）')
            _validate_source_stat(st, uid)
            if len(files) >= MAX_BATCH_FILES:
                raise ImportRejected('count', f'单批最多导入 {MAX_BATCH_FILES} 个普通文件')
            files.append({'rel': rel, 'rel_str': '/'.join(rel), 'src': src,
                          'name': rel[-1], 'size': st.st_size, 'stamp': _stamp(st)})
            batch_bytes += st.st_size

        def walk_source(src_dir_fd, src_abs, rel, dir_rec):
            nonlocal skipped_count
            try:
                names = sorted(os.listdir(src_dir_fd))
            except OSError:
                raise ImportRejected('dir_changed', '读取源文件夹内容失败，请重试') from None
            seen_sib_exact = set()
            seen_sib_folded = set()
            for child_name in names:
                child_rel = rel + (child_name,)
                try:
                    st = os.stat(child_name, dir_fd=src_dir_fd, follow_symlinks=False)
                except OSError:
                    raise ImportRejected('dir_changed', '源文件夹内容在扫描时发生变化，请重试') from None
                if child_name.startswith('.'):
                    if stat.S_ISLNK(st.st_mode):
                        raise ImportRejected('symlink', f'文件夹内包含以点开头的符号链接，已拒绝整批：{child_name}')
                    skipped_count += 1
                    if len(skipped) < 50:
                        skipped.append('/'.join(child_rel))
                    continue
                validate_name(child_name)
                if child_name in seen_sib_exact or _fold(child_name) in seen_sib_folded:
                    raise ImportRejected('duplicate', f'源文件夹内存在大小写/Unicode 等价同名项：{child_name}')
                seen_sib_exact.add(child_name)
                seen_sib_folded.add(_fold(child_name))

                child_src = os.path.join(src_abs, child_name)
                if stat.S_ISLNK(st.st_mode):
                    raise ImportRejected('symlink', '不支持符号链接或替身（文件夹内同样拒绝）：' + child_name)
                if stat.S_ISDIR(st.st_mode):
                    if st.st_uid != uid:
                        raise ImportRejected('owner', '源文件夹所有者必须是当前用户')
                    try:
                        cfd = os.open(child_name, _DIR_OPEN_FLAGS, dir_fd=src_dir_fd)
                    except OSError:
                        raise ImportRejected('dir_changed', '无法安全打开源子文件夹（可能已变为链接）') from None
                    try:
                        fst = os.fstat(cfd)
                        if _stamp(fst) != _stamp(st) or not stat.S_ISDIR(fst.st_mode):
                            raise ImportRejected('dir_changed', '源子文件夹在打开时发生变化，请重试')
                        sub_rec = add_dir(child_rel, child_src, _stamp(fst))
                        entries_set = walk_source(cfd, child_src, child_rel, sub_rec)
                        if _stamp(os.fstat(cfd)) != _stamp(fst):
                            raise ImportRejected('dir_changed', '源子文件夹在扫描过程中被修改，请重试')
                        sub_rec['entries'] = entries_set
                    finally:
                        os.close(cfd)
                elif stat.S_ISREG(st.st_mode):
                    if os.path.realpath(child_src) != child_src:
                        raise ImportRejected('symlink', '文件路径中包含符号链接成分：' + child_name)
                    add_file(child_rel, child_src, st)
                else:
                    raise ImportRejected('not_regular', f'文件夹内包含不支持的非常规文件（管道/套接字/设备等）：{child_name}')
            return frozenset(names)

        for value in raw_paths:
            p = clean_abs_path(value)
            base = os.path.basename(p)
            # Station containment/ancestry refusal takes precedence over cosmetic name rules.
            self._check_source_not_inside(p, protected_roots, True)
            try:
                st = os.lstat(p)
            except OSError as exc:
                raise ImportRejected('stat', f'无法读取所选项目信息（errno {exc.errno}）')
            if stat.S_ISLNK(st.st_mode):
                raise ImportRejected('symlink', '不支持符号链接或替身（请直接选择普通文件或文件夹）：' + base)
            if os.path.realpath(p) != p:
                raise ImportRejected('symlink', '路径中包含符号链接目录成分：' + base)
            is_dir = stat.S_ISDIR(st.st_mode)
            self._check_source_not_inside(p, protected_roots, is_dir)
            name = validate_name(base)
            if name in seen_exact or _fold(name) in seen_folded:
                raise ImportRejected('duplicate', '所选项目中包含同名（含大小写/Unicode 等价）名称：' + name)
            if is_dir:
                if kind == 'files':
                    raise ImportRejected('kind', '当前为“选择文件”入口，不支持选择文件夹')
                if st.st_uid != uid:
                    raise ImportRejected('owner', '文件夹所有者必须是当前用户')
                try:
                    dfd = os.open(p, _DIR_OPEN_FLAGS)
                except OSError:
                    raise ImportRejected('stat', '无法安全打开所选文件夹（可能已变为链接）') from None
                try:
                    fst = os.fstat(dfd)
                    if _stamp(fst) != _stamp(st) or not stat.S_ISDIR(fst.st_mode):
                        raise ImportRejected('dir_changed', '所选文件夹在打开时发生变化，请重试')
                    top_rec = add_dir((name,), p, _stamp(fst))
                    entries_set = walk_source(dfd, p, (name,), top_rec)
                    if _stamp(os.fstat(dfd)) != _stamp(fst):
                        raise ImportRejected('dir_changed', '所选文件夹在扫描过程中被修改，请重试')
                    top_rec['entries'] = entries_set
                finally:
                    os.close(dfd)
                top_entries.append({'name': name, 'src': p, 'is_dir': True, 'stamp': _stamp(st)})
            elif stat.S_ISREG(st.st_mode):
                if kind == 'folder':
                    raise ImportRejected('kind', '当前为“选择文件夹”入口，不支持普通文件')
                add_file((name,), p, st)
                top_entries.append({'name': name, 'src': p, 'is_dir': False, 'stamp': _stamp(st)})
            else:
                raise ImportRejected('not_regular', '仅支持普通文件或文件夹（不支持管道、套接字、设备）：' + name)
            seen_exact.add(name)
            seen_folded.add(_fold(name))

        self._check_capacity(fixtures_fd, items=top_entries, batch_bytes=batch_bytes,
                             dirs_count=len(dirs), files_count=len(files))
        return {
            'kind': kind,
            'top': top_entries,
            'dirs': dirs,
            'files': files,
            'batch_bytes': batch_bytes,
            'skipped': skipped,
            'skipped_count': skipped_count,
        }

    def _check_capacity(self, fixtures_fd, uid=None, items=None, batch_bytes=0,
                        dirs_count=None, files_count=None):
        """Refuse name/entry collisions and real-space shortage (never overwrites)."""
        if items is None:
            items = []
        if dirs_count is None:
            dirs_count = sum(1 for it in items if it.get('is_dir')) if items else 0
        if files_count is None:
            files_count = sum(1 for it in items if not it.get('is_dir')) if items else len(items)
        top_count, total_items, existing_folded, existing_exact = _scan_fixtures(
            fixtures_fd, max_items=MAX_FIXTURES_ITEMS)
        for it in items:
            name = it['name'] if isinstance(it, dict) else it['name']
            if name in existing_exact or _fold(name) in existing_folded:
                raise ImportRejected('duplicate', '导入区 中已存在同名文件或文件夹，不覆盖：' + name)
            try:
                os.stat(name, dir_fd=fixtures_fd, follow_symlinks=False)
            except FileNotFoundError:
                pass
            except OSError:
                raise ImportRejected('dir_changed', '无法核对 导入区 现有条目状态') from None
            else:
                raise ImportRejected('duplicate', '导入区 中已存在同名文件或文件夹，不覆盖：' + name)
        if top_count + len(items) > MAX_FIXTURES_ENTRIES:
            raise ImportRejected('entries', f'导入区 顶层条目总数将超过上限 {MAX_FIXTURES_ENTRIES}')
        # Every planned dir and file is a distinct new entry below Fixtures
        # (top-level files are in files_count, top-level folders are in dirs_count).
        planned_entries = int(dirs_count) + int(files_count)
        if total_items + planned_entries > MAX_FIXTURES_ITEMS:
            raise ImportRejected('entries', f'导入区 内文件与文件夹总数将超过上限 {MAX_FIXTURES_ITEMS}')
        return self._check_live_space(fixtures_fd, batch_bytes)

    # ---------------------------------------------------------- summary / info

    def _info_dict(self):
        avail = self._available_or_none()
        budget = max(0, avail) if avail is not None else None
        return {
            'ok': True,
            'supported': True,
            'visible': bool(self.visible and self.scope is not None and not self._closed),
            'kinds': list(VALID_KINDS),
            'defaultKind': self.kind,
            'canChooseDirectories': True,
            'dynamicCapacity': True,
            'maxFileBytes': None,
            'maxBatchBytes': None,
            'maxFiles': MAX_BATCH_FILES,
            'maxSelectionItems': MAX_SELECTION_ITEMS,
            'maxBatchFiles': MAX_BATCH_FILES,
            'maxBatchDirs': MAX_BATCH_DIRS,
            'maxFixturesEntries': MAX_FIXTURES_ENTRIES,
            'maxFixturesItems': MAX_FIXTURES_ITEMS,
            'maxRelDepth': MAX_REL_DEPTH,
            'maxNameUtf8': MAX_NAME_UTF8,
            'availableBytes': avail,
            'maxImportBytes': budget,
            'minFreeBytes': MIN_FREE_BYTES,
        }

    @staticmethod
    def _reselectable(plan, fresh):
        # A late access grant can change ctime. It invalidates consent just
        # like any change. Only offer a new preview for this narrow case;
        # never use this comparison to authorize a write.
        selected = {item['src'] for item in plan['top']}
        def visible_state(snapshot):
            state = snapshot.copy()
            for key in ('top', 'files', 'dirs'):
                state[key] = [dict(row, stamp=row['stamp'][:6] + row['stamp'][7:])
                              if row['src'] in selected else row for row in snapshot[key]]
            return state
        return plan != fresh and visible_state(fresh) == visible_state(plan)

    def _confirm_summary(self, plan, available_budget, fixtures_path):
        file_count = len(plan['files'])
        dir_count = len(plan['dirs'])
        return {
            'kind': plan['kind'],
            'count': file_count,
            'fileCount': file_count,
            'bytes': int(plan['batch_bytes']),
            'dirCount': dir_count,
            'folders': sum(1 for it in plan['top'] if it['is_dir']),
            'topCount': len(plan['top']),
            'names': [it['name'] for it in plan['top']],
            'preview': [f['rel_str'] for f in plan['files'][:20]] or [d['rel_str'] + '/' for d in plan['dirs'][:20]],
            'skipped': list(plan['skipped']),
            'skippedCount': int(plan['skipped_count']),
            'maxFileBytes': None,
            'availableBytes': available_budget,
            'maxImportBytes': available_budget,
            'fixturesPath': str(fixtures_path),
            'preservesHierarchy': True,
            'overwrite': False,
        }

    @staticmethod
    def _cancelled_result():
        return {
            'ok': True, 'cancelled': True, 'count': 0, 'fileCount': 0, 'bytes': 0,
            'names': [], 'paths': [], 'folders': 0, 'dirCount': 0,
            'topCount': 0, 'skipped': [], 'skippedCount': 0,
        }

    def request(self, method, params):
        if method == 'localImportInfo':
            if type(params) is not dict or params:
                return {'ok': False, 'code': 'params', 'error': '无效请求参数'}
            return self._info_dict()
        if method != 'importLocal':
            return {'ok': False, 'code': 'method', 'error': '未知导入方法'}
        # Strictly reject caller-supplied paths/URLs. Only NSOpenPanel supplies paths.
        if type(params) is not dict or not set(params).issubset({'kind'}):
            return {'ok': False, 'code': 'params', 'error': '导入参数无效（不接受调用方传入的路径）'}
        kind = params.get('kind', self.kind)
        if type(kind) is not str or kind not in VALID_KINDS:
            return {'ok': False, 'code': 'params', 'error': '导入类型参数无效（仅支持 files / folder / both）'}
        if not self.visible or self.scope is None:
            return {'ok': False, 'code': 'hidden', 'error': '请先打开工作区窗口，再从本机导入文件或文件夹'}
        if not self._lock.acquire(blocking=False):
            return {'ok': False, 'code': 'busy', 'error': '已有本机文件导入正在进行，请稍候'}
        try:
            if self._closed:
                return {'ok': False, 'code': 'closed', 'error': '导入入口已关闭'}
            if self._busy_now():
                return {'ok': False, 'code': 'busy', 'error': '当前有任务或其他窗口操作正在进行，请完成后再导入'}
            # Refuse an existing protective hold BEFORE opening a native panel.
            with self._open_fixtures_dir() as (pre_fd, _pre_p, _pre_st):
                ensure_clear(pre_fd)
            raw_paths = self._open_panel(kind) if self._open_panel_takes_kind else self._open_panel()
            if raw_paths is None or raw_paths == [] or raw_paths == ():
                # Cancel: never call confirm, never write anything.
                return self._cancelled_result()

            uid = os.getuid()
            with self._open_fixtures_dir() as (fixtures_fd, fixtures_path, dir_st):
                ensure_clear(fixtures_fd)
                plan = self._build_plan(raw_paths, fixtures_fd, uid, fixtures_path, kind=kind)
                self._verify_sources_unchanged(plan, uid, '预览前')
                avail_budget = self._check_live_space(fixtures_fd, plan['batch_bytes'])

                summary = self._confirm_summary(
                    plan, max(0, avail_budget - MIN_FREE_BYTES), fixtures_path)
                approved = bool(self._confirm(summary))
                if not approved:
                    # Declined confirmation: still ZERO writes.
                    return self._cancelled_result()

                # Modal panel/alert ran an event loop; re-verify everything.
                if self._closed or self._busy_now():
                    raise ImportRejected('busy', '确认期间窗口进入忙碌或关闭状态，未写入文件')
                if not self._fixtures_identity_ok(fixtures_fd, fixtures_path, dir_st):
                    raise ImportRejected('dir_race', '确认期间 导入目录发生变化，未写入文件')
                ensure_clear(fixtures_fd)

                try:
                    self._verify_sources_unchanged(plan, uid, '确认后')
                except ImportRejected as changed:
                    if changed.code not in ('source_changed', 'dir_changed'):
                        raise
                    try:
                        fresh = self._build_plan(raw_paths, fixtures_fd, uid, fixtures_path, kind=kind)
                    except (ImportRejected, OSError):
                        raise changed from None
                    if not self._reselectable(plan, fresh):
                        raise
                    budget = self._check_live_space(fixtures_fd, fresh['batch_bytes'])
                    preview = self._confirm_summary(fresh, max(0, budget - MIN_FREE_BYTES), fixtures_path)
                    preview['selectionChanged'] = True
                    if not self._confirm(preview):
                        return self._cancelled_result()
                    if self._closed or self._busy_now():
                        raise ImportRejected('busy', '重新确认时窗口繁忙或关闭，未写入文件')
                    if not self._fixtures_identity_ok(fixtures_fd, fixtures_path, dir_st):
                        raise ImportRejected('dir_race', '重新确认时目标目录发生变化，未写入文件')
                    ensure_clear(fixtures_fd)
                    plan = fresh
                result = self._commit(plan, fixtures_fd, fixtures_path, dir_st, uid)
                return result
        except ImportRejected as exc:
            return {'ok': False, 'code': exc.code, 'error': str(exc), 'count': 0, 'paths': []}
        except OSError as exc:
            # Never leak raw source paths embedded in OSError.strerror/filename.
            label = os.strerror(exc.errno) if exc.errno else 'I/O'
            return {'ok': False, 'code': 'io',
                    'error': f'读写失败，请先核对导入区，勿直接重试（{label}）',
                    'count': 0, 'paths': []}
        except Exception:
            return {'ok': False, 'code': 'internal', 'error': '导入异常终止，请先核对导入区，勿直接重试',
                    'count': 0, 'paths': []}
        finally:
            self._lock.release()

    # ------------------------------------------------------------- commit/copy

    def _open_dest_subdir(self, fixtures_fd, rel_parts, uid, fixtures_dev):
        """Open Fixtures/rel_parts by walking dir_fd chain with O_NOFOLLOW each step."""
        fd = os.dup(fixtures_fd)
        try:
            for part in rel_parts:
                validate_name(part)
                try:
                    child = os.open(part, _DIR_OPEN_FLAGS, dir_fd=fd)
                except OSError:
                    raise ImportRejected('dest_verify', '目标子目录不可访问或已变化，已停止导入') from None
                try:
                    st = os.fstat(child)
                    if (not stat.S_ISDIR(st.st_mode) or st.st_uid != uid
                            or st.st_dev != fixtures_dev or stat.S_IMODE(st.st_mode) != 0o700):
                        raise ImportRejected('dest_verify', '目标子目录属性校验失败，已停止导入')
                except BaseException:
                    os.close(child)
                    raise
                os.close(fd)
                fd = child
            return fd
        except BaseException:
            os.close(fd)
            raise

    def _verify_sources_unchanged(self, plan, uid, stage_label):
        """Full pre-write / pre-release source tree verification (files + dirs + entry sets)."""
        for d in plan['dirs']:
            try:
                st = os.lstat(d['src'])
            except OSError:
                raise ImportRejected('dir_changed', stage_label + '源文件夹已消失或不可访问') from None
            if _stamp(st) != d['stamp'] or not stat.S_ISDIR(st.st_mode):
                raise ImportRejected('dir_changed', stage_label + '源文件夹已发生变化，未提交导入')
            try:
                dfd = os.open(d['src'], _DIR_OPEN_FLAGS)
            except OSError:
                raise ImportRejected('dir_changed', stage_label + '源文件夹无法安全打开') from None
            try:
                fst = os.fstat(dfd)
                if _stamp(fst) != d['stamp']:
                    raise ImportRejected('dir_changed', stage_label + '源文件夹句柄身份不一致')
                names_now = frozenset(os.listdir(dfd))
                if names_now != d['entries']:
                    raise ImportRejected('dir_changed', stage_label + '源文件夹内条目增删变化，未提交导入')
            finally:
                os.close(dfd)
        for f in plan['files']:
            try:
                st = os.lstat(f['src'])
            except OSError:
                raise ImportRejected('source_changed', stage_label + '源文件已消失或不可访问：' + f['rel_str']) from None
            if _stamp(st) != f['stamp'] or not stat.S_ISREG(st.st_mode):
                raise ImportRejected('source_changed', stage_label + '源文件已发生变化，未提交导入：' + f['rel_str'])

    def _commit(self, plan, fixtures_fd, fixtures_path, dir_st, uid):
        fixtures_dev = os.fstat(fixtures_fd).st_dev
        # 1) Pre-write re-verification (catches any change while user confirmed).
        self._verify_sources_unchanged(plan, uid, '确认后')
        self._check_capacity(fixtures_fd, uid, items=plan['top'],
                             batch_bytes=plan['batch_bytes'],
                             dirs_count=len(plan['dirs']),
                             files_count=len(plan['files']))
        self._check_live_space(fixtures_fd, plan['batch_bytes'])
        if not self._fixtures_identity_ok(fixtures_fd, fixtures_path, dir_st):
            raise ImportRejected('dir_race', '写入前 导入目录发生变化，未写入文件')

        # Single-writer station. Durably publish the hold before creating any sample.
        ensure_clear(fixtures_fd)
        try:
            marker = os.open(PENDING, _DST_OPEN_FLAGS, 0o600, dir_fd=fixtures_fd)
            try:
                st = os.fstat(marker)
                if self._fsync:
                    os.fsync(marker)
            finally:
                os.close(marker)
        except OSError:
            raise review() from None

        def sync_fd(fd):
            if self._fsync:
                os.fsync(fd)

        def sync_directory():
            if self._fsync:
                os.fsync(fixtures_fd)

        def release():
            if not _unlink_if_ours(fixtures_fd, PENDING, st.st_dev, st.st_ino):
                raise review()
            try:
                sync_directory()
            except OSError:
                # A crash may restore the hold. Do not delete fully synced data.
                raise review() from None

        created_files = []   # [(parent_rel, leaf, dev, ino)]
        created_dirs = []    # [(parent_rel, leaf, dev, ino)] in pre-order
        try:
            sync_directory()
            # 2) Create directories in pre-order (parents always before children).
            for d in plan['dirs']:
                parent_rel = d['rel'][:-1]
                leaf = d['rel'][-1]
                pfd = self._open_dest_subdir(fixtures_fd, parent_rel, uid, fixtures_dev)
                try:
                    os.mkdir(leaf, 0o700, dir_fd=pfd)
                    dfd = os.open(leaf, _DIR_OPEN_FLAGS, dir_fd=pfd)
                    try:
                        dst = os.fstat(dfd)
                        if dst.st_dev != fixtures_dev or dst.st_uid != uid:
                            raise ImportRejected('dest_stat', '新建目标文件夹属性校验失败，已取消')
                        os.fchmod(dfd, 0o700)
                        dst = os.fstat(dfd)
                        if (not stat.S_ISDIR(dst.st_mode) or stat.S_IMODE(dst.st_mode) != 0o700
                                or dst.st_dev != fixtures_dev):
                            raise ImportRejected('dest_stat', '新建目标文件夹权限校验失败，已取消')
                        # Record before closing so rollback covers this exact inode.
                        created_dirs.append((parent_rel, leaf, dst.st_dev, dst.st_ino))
                    finally:
                        os.close(dfd)
                    sync_fd(pfd)
                finally:
                    os.close(pfd)

            # 3) Stream regular files preserving hierarchy. Track remaining unwritten bytes
            #    so live capacity checks account for what has NOT been written yet.
            remaining_after = [0] * len(plan['files'])
            running = 0
            for idx in range(len(plan['files']) - 1, -1, -1):
                running += plan['files'][idx]['size']
                remaining_after[idx] = running

            for idx, f in enumerate(plan['files']):
                other_bytes = remaining_after[idx] - f['size']
                self._check_live_space(fixtures_fd, plan['files'][idx]['size'] + other_bytes)
                self._copy_one(f, fixtures_fd, fixtures_path, uid, fixtures_dev,
                               created_files, other_bytes)
                parent_rel = f['rel'][:-1]
                if parent_rel:
                    pfd = self._open_dest_subdir(fixtures_fd, parent_rel, uid, fixtures_dev)
                    try:
                        sync_fd(pfd)
                    finally:
                        os.close(pfd)

            if not self._fixtures_identity_ok(fixtures_fd, fixtures_path, dir_st):
                raise ImportRejected('dir_race', '导入区身份已变化，已停止导入')
            # 4) Ensure no source changed while later items were being copied.
            self._verify_sources_unchanged(plan, uid, '复制后')
            self._check_live_space(fixtures_fd, 0)
            sync_directory()

            # 5) Final durable directory entries verification.
            for parent_rel, leaf, dev, ino in created_files:
                pfd = self._open_dest_subdir(fixtures_fd, parent_rel, uid, fixtures_dev)
                try:
                    check = os.stat(leaf, dir_fd=pfd, follow_symlinks=False)
                finally:
                    os.close(pfd)
                if ((check.st_dev, check.st_ino, check.st_nlink) != (dev, ino, 1)
                        or not stat.S_ISREG(check.st_mode) or stat.S_IMODE(check.st_mode) != 0o600):
                    raise review()
            for parent_rel, leaf, dev, ino in created_dirs:
                pfd = self._open_dest_subdir(fixtures_fd, parent_rel, uid, fixtures_dev)
                try:
                    check = os.stat(leaf, dir_fd=pfd, follow_symlinks=False)
                finally:
                    os.close(pfd)
                if ((check.st_dev, check.st_ino) != (dev, ino)
                        or not stat.S_ISDIR(check.st_mode) or stat.S_IMODE(check.st_mode) != 0o700):
                    raise review()
        except BaseException as exc:
            clean = True
            dirty_parent_rels = set()
            # Remove files first (deepest/last-created first), never touch pre-existing files.
            for parent_rel, leaf, dev, ino in reversed(created_files):
                dirty_parent_rels.add(parent_rel)
                try:
                    pfd = self._open_dest_subdir(fixtures_fd, parent_rel, uid, fixtures_dev)
                except Exception:
                    clean = False
                    continue
                try:
                    if ino is None or dev is None or not _unlink_at_if_ours(pfd, leaf, dev, ino):
                        clean = False
                finally:
                    os.close(pfd)
            # Remove our own directories in reverse pre-order (children before parents),
            # using rmdir ONLY (fails safely on non-empty dirs; never deletes foreign files).
            for parent_rel, leaf, dev, ino in reversed(created_dirs):
                dirty_parent_rels.add(parent_rel)
                if parent_rel:
                    dirty_parent_rels.add(parent_rel[:-1])
            dirty_parent_rels.discard(())
            for parent_rel, leaf, dev, ino in reversed(created_dirs):
                try:
                    pfd = self._open_dest_subdir(fixtures_fd, parent_rel, uid, fixtures_dev)
                except Exception:
                    clean = False
                    continue
                try:
                    if not _rmdir_if_ours(pfd, leaf, dev, ino, uid):
                        clean = False
                    else:
                        sync_fd(pfd)
                except OSError:
                    clean = False
                finally:
                    os.close(pfd)
            # Persist file deletions in every affected parent directory before root sync.
            for parent_rel in sorted(dirty_parent_rels, key=len, reverse=True):
                try:
                    pfd = self._open_dest_subdir(fixtures_fd, parent_rel, uid, fixtures_dev)
                except Exception:
                    clean = False
                    continue
                try:
                    sync_fd(pfd)
                except OSError:
                    clean = False
                finally:
                    os.close(pfd)
            if not clean:
                raise review() from None
            try:
                sync_directory()
            except OSError:
                raise review() from None
            release()
            if isinstance(exc, ImportRejected):
                raise
            if isinstance(exc, FileExistsError):
                raise ImportRejected('duplicate', '目标出现同名文件或文件夹，未覆盖任何内容，已撤销本次新增') from None
            if isinstance(exc, OSError):
                if exc.errno in (errno.ENOSPC, errno.EDQUOT):
                    raise ImportRejected('disk', f'目标磁盘空间不足，已撤销本次新增（errno {exc.errno}）') from None
                raise ImportRejected('io', f'写入导入区失败，已撤销本次新增（errno {exc.errno}）') from None
            raise
        release()

        top_paths = [str(fixtures_path / it['name']) for it in plan['top']]
        file_paths = [str(fixtures_path.joinpath(*f['rel'])) for f in plan['files']]
        file_count = len(plan['files'])
        avail_after = self._available_or_none()
        return {
            'ok': True,
            'cancelled': False,
            'count': file_count,
            'fileCount': file_count,
            'files': file_count,
            'bytes': int(plan['batch_bytes']),
            'folders': sum(1 for it in plan['top'] if it['is_dir']),
            'dirCount': len(plan['dirs']),
            'names': [it['name'] for it in plan['top']],
            'paths': top_paths,
            'filePaths': file_paths,
            'topCount': len(plan['top']),
            'skipped': list(plan['skipped']),
            'skippedCount': int(plan['skipped_count']),
            'availableBytesAfter': avail_after,
        }

    def _scope_dest_identity(self, dest_str, directory):
        if self.scope is None:
            return None
        try:
            if hasattr(self.scope, '_fixture_identity'):
                return self.scope._fixture_identity(Path(dest_str), directory)
            if hasattr(self.scope, 'identity_of'):
                return self.scope.identity_of(dest_str, directory=directory)
        except Exception:
            return None
        return None

    def _copy_one(self, f, fixtures_fd, fixtures_path, uid, fixtures_dev, created_files, other_bytes):
        rel = f['rel']
        parent_rel = rel[:-1]
        leaf = rel[-1]
        parent_fd = self._open_dest_subdir(fixtures_fd, parent_rel, uid, fixtures_dev)
        src_fd = None
        dst_fd = None
        try:
            try:
                src_fd = os.open(f['src'], _SRC_OPEN_FLAGS)
            except OSError as exc:
                if exc.errno in (errno.ENOENT, errno.ENOTDIR, errno.ELOOP):
                    raise ImportRejected('source_changed', '打开时源文件已被替换或消失：' + f['rel_str']) from None
                raise
            st = os.fstat(src_fd)
            if _stamp(st) != f['stamp'] or not stat.S_ISREG(st.st_mode):
                raise ImportRejected('source_changed', '打开时源文件身份与预检不一致，已取消：' + f['rel_str'])
            try:
                now_lstat = os.lstat(f['src'])
            except OSError:
                raise ImportRejected('source_changed', '打开时源文件已被替换，已取消：' + f['rel_str'])
            if _stamp(now_lstat) != f['stamp']:
                raise ImportRejected('source_changed', '打开时源文件路径指向已变化，已取消：' + f['rel_str'])

            dst_fd = os.open(leaf, _DST_OPEN_FLAGS, 0o600, dir_fd=parent_fd)
            created_files.append((parent_rel, leaf, None, None))
            dst_st = os.fstat(dst_fd)
            # Register exact inode BEFORE writing data so rollback covers partial files
            # yet can verify identity and never delete another writer's replacement.
            created_files[-1] = (parent_rel, leaf, dst_st.st_dev, dst_st.st_ino)
            os.fchmod(dst_fd, 0o600)
            if (not stat.S_ISREG(dst_st.st_mode) or dst_st.st_nlink != 1
                    or dst_st.st_uid != uid or stat.S_IMODE(dst_st.st_mode) != 0o600
                    or dst_st.st_dev != fixtures_dev):
                raise ImportRejected('dest_stat', '新建目标文件属性校验失败，已取消')

            remaining = f['size']
            since_check = 0
            while remaining > 0:
                chunk = os.read(src_fd, min(CHUNK_BYTES, remaining))
                if not chunk:
                    raise ImportRejected('source_changed', '源文件在复制过程中提前结束，已撤销本次新增：' + f['rel_str'])
                view = memoryview(chunk)
                while view:
                    n = os.write(dst_fd, view)
                    if n <= 0:
                        raise OSError(errno.EIO, 'short write')
                    view = view[n:]
                remaining -= len(chunk)
                since_check += len(chunk)
                if since_check >= CAPACITY_CHECK_BYTES and remaining > 0:
                    since_check = 0
                    self._check_live_space(fixtures_fd, remaining + other_bytes)
            if os.read(src_fd, 1):
                raise ImportRejected('source_changed', '源文件在复制过程中变长，已撤销本次新增：' + f['rel_str'])

            # Source must not have been written or relinked during copy.
            if _stamp(os.fstat(src_fd)) != f['stamp'] or _stamp(os.lstat(f['src'])) != f['stamp']:
                raise ImportRejected('source_changed', '源文件在复制过程中被修改，已撤销本次新增：' + f['rel_str'])

            if self._fsync:
                os.fsync(dst_fd)

            # Destination must be directly visible to Offline/LocalPicker checks.
            dst_now = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            if (not stat.S_ISREG(dst_now.st_mode) or dst_now.st_nlink != 1
                    or dst_now.st_dev != dst_st.st_dev or dst_now.st_ino != dst_st.st_ino
                    or stat.S_IMODE(dst_now.st_mode) != 0o600 or dst_now.st_size != f['size']
                    or dst_now.st_uid != uid):
                raise ImportRejected('dest_verify', '复制后目标校验失败，已撤销本次新增')
            if self.scope is not None and (hasattr(self.scope, '_fixture_identity')
                                          or hasattr(self.scope, 'identity_of')):
                dest_str = str(fixtures_path.joinpath(*rel))
                ident = self._scope_dest_identity(dest_str, False)
                if (not ident or ident[0] != dst_now.st_dev or ident[1] != dst_now.st_ino
                        or ident[3] != dst_now.st_size):
                    raise ImportRejected('dest_verify', '目标未能通过 导入文件身份校验，已撤销本次新增')
            os.close(dst_fd)
            dst_fd = None
        finally:
            if dst_fd is not None:
                os.close(dst_fd)
            if src_fd is not None:
                os.close(src_fd)
            os.close(parent_fd)
