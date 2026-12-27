"""Shared helpers for Arca."""
from __future__ import annotations

import atexit
import fcntl
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import unicodedata

APP_NAME = "Arca"
APP_VERSION = "1.4.0"
BUNDLE_ID = "com.arca.archive"

UNITS = ("B", "KB", "MB", "GB", "TB")


def friendly_error(exc) -> str:
    """Turn an OS-level failure into something a person can act on.

    Returns "" for anything unrecognised: callers keep their own message then,
    so we never replace a precise engine error with a vague one.
    """
    import errno
    if isinstance(exc, (PermissionError,)):
        return "没有写入权限：换个保存位置，或在「显示简介」里放开这个文件夹的权限"
    if isinstance(exc, (FileNotFoundError,)):
        return "找不到文件：可能已被移动、重命名或删除"
    if isinstance(exc, OSError):
        code = exc.errno
        table = {
            errno.ENOSPC: "磁盘空间不足：清理一些空间，或换一个磁盘",
            errno.EROFS: "目标磁盘是只读的，不能写入",
            errno.ENAMETOOLONG: "文件名或路径太长，超出了系统限制",
            errno.EDQUOT: "磁盘配额已满，无法继续写入",
            errno.EMFILE: "打开的文件太多，请稍后再试",
            errno.ENOTDIR: "目标路径里有一段不是文件夹",
            errno.EISDIR: "目标是一个文件夹，不能当作文件写入",
            errno.EEXIST: "目标位置已有同名文件：请更换位置或使用新的文件夹名称",
        }
        if code in table:
            return table[code]
    return ""


# Stable, UI-facing error codes.  The web page maps these to a Chinese cause
# and a recovery action without having to pattern-match on the wording, while
# the human-readable message stays useful on its own for logs and older
# clients.  ``EngineError``, job results and HTTP error bodies all reuse them.
DEST_TYPE_MESSAGE = (
    "无法创建解压目录。目标位置已有同名文件，请选择其他位置，"
    "或使用新的文件夹名称。"
)

ERROR_RECOVERY = {
    "permission": "请选择有写入权限的位置，或在「显示简介」里放开这个文件夹的权限。",
    "read_only": "目标磁盘是只读的，请换一个可写入的位置。",
    "no_space": "请释放磁盘空间，或换一个磁盘后再试。",
    "quota": "请清理磁盘配额，或换一个位置后再试。",
    "path_missing": "请确认来源和目标位置仍然存在；如使用外置磁盘，请重新连接后再试。",
    "not_dir": "请更换保存位置，或先手动处理挡住路径的同名文件。",
    "is_dir": "请更换保存位置，或先手动处理同名文件夹。",
    "exists": "请选择合并、新建副本，或取消。",
    "name_too_long": "请缩短文件或文件夹名称后重试。",
    "too_many_files": "请关闭部分文件后重试。",
    "dest_type": "请更换解压位置、另建文件夹，或先手动处理同名文件。",
    "dest_changed": "请确认目标位置后重试；不会删除或覆盖你新放入的内容。",
    "dest_uncreatable": "请更换保存位置，或先在 Finder 中手动创建目标文件夹后重试。",
    "type_conflict": "请更换解压位置、另建文件夹，或先手动处理冲突文件后重试。",
    "task_failed": "请查看技术详情；如仍失败，可更换保存位置或重新选择压缩包后重试。",
    "engine_error": "请查看技术详情；可尝试更换解压位置或重新选择压缩包后重试。",
    "cancelled": "",
}


def recovery_for(code: str) -> str:
    return ERROR_RECOVERY.get(code or "", "")


def path_kind(path: str) -> str:
    """Classify a destination path without mistaking a file for a folder.

    Returns "dir" for an existing directory (including a symlink to one),
    "file" for any other existing entry (regular file, symlink to a file, or a
    broken link), and "missing" when nothing is there.
    """
    if not path:
        return "missing"
    if os.path.isdir(path):
        return "dir"
    if os.path.lexists(path):
        return "file"
    return "missing"


def directory_identity(path):
    import stat
    st = os.stat(path)
    if not stat.S_ISDIR(st.st_mode):
        raise NotADirectoryError(path)
    return st.st_dev, st.st_ino


def error_code(exc) -> str:
    """Map an OSError (or a plain exception) to a stable error code."""
    import errno
    if isinstance(exc, PermissionError):
        return "permission"
    if isinstance(exc, FileNotFoundError):
        return "path_missing"
    if isinstance(exc, NotADirectoryError):
        return "not_dir"
    if isinstance(exc, IsADirectoryError):
        return "is_dir"
    if isinstance(exc, FileExistsError):
        return "exists"
    if isinstance(exc, OSError):
        return {
            errno.EACCES: "permission",
            errno.EPERM: "permission",
            errno.EROFS: "read_only",
            errno.ENOSPC: "no_space",
            errno.EDQUOT: "quota",
            errno.ENOENT: "path_missing",
            errno.ENOTDIR: "not_dir",
            errno.EISDIR: "is_dir",
            errno.EEXIST: "exists",
            errno.ENAMETOOLONG: "name_too_long",
            errno.EMFILE: "too_many_files",
        }.get(exc.errno, "")
    return ""


def dest_type_error(target: str, role: str = "target") -> dict:
    """Structured error for a regular file occupying a folder destination."""
    name = os.path.basename(target.rstrip(os.sep)) or target
    if role == "root":
        message = DEST_TYPE_MESSAGE
        recovery = "请选择其他位置，或使用新的文件夹名称。"
    else:
        message = (
            f"无法创建文件夹「{name}」：目标位置已有同名文件，"
            "解压需要在这里创建文件夹。"
        )
        recovery = "请更换解压位置、另建文件夹，或先手动处理同名文件。"
    return {
        "code": "dest_type",
        "message": message,
        "recovery": recovery,
        "target": target,
        "detail": "",
    }


def dest_changed_error(target: str, reason: str = "target_missing") -> dict:
    """Structured error for a destination that moved between check and run."""
    if reason == "replaced":
        message = "目标目录已发生变化：原位置的文件夹已被替换。"
        recovery = "请重新确认解压位置后再试。"
    elif reason == "root_missing":
        message = "目标目录已发生变化：原保存位置已不存在。"
        recovery = (
            "请确认目标位置仍然存在（如使用外置磁盘，请重新连接），"
            "或更换保存位置后重试。"
        )
    elif reason == "target_appeared":
        message = "目标目录已发生变化：开始解压前，目标位置出现了同名文件夹。"
        recovery = "请确认目标位置后重试；不会删除或覆盖你新放入的内容。"
    else:
        message = "目标目录已发生变化：原目标文件夹已不存在。"
        recovery = "请确认目标位置后重试；不会删除或覆盖你新放入的内容。"
    return {
        "code": "dest_changed",
        "message": message,
        "recovery": recovery,
        "target": target,
        "detail": "",
    }


def os_error_info(exc, *, target: str = "", creating: bool = False) -> dict:
    """Turn an OS-level failure into a Chinese cause plus recovery step."""
    code = error_code(exc)
    if code == "permission":
        message = ("没有写入权限：无法创建解压目录。" if creating
                   else "没有写入权限：无法写入目标位置。")
    elif code == "read_only":
        message = ("目标磁盘是只读的，无法创建解压目录。" if creating
                   else "目标磁盘是只读的，无法写入文件。")
    elif code == "no_space":
        message = "磁盘空间不足：无法继续写入。"
    elif code == "quota":
        message = "磁盘配额已满，无法继续写入。"
    elif code == "path_missing":
        message = ("目标位置已不存在：找不到需要的文件夹。" if creating
                   else "目标路径已不存在：文件可能已被移动或删除。")
    elif code == "not_dir":
        # A path component that is not a directory is usually a regular file
        # sitting where the archive needs a folder.
        code = "dest_type"
        message = "无法创建解压目录：目标路径里有一段不是文件夹。"
    elif code == "is_dir":
        message = "目标是一个文件夹，不能当作文件写入。"
    elif code == "exists":
        code = "dest_type" if creating else "exists"
        message = (DEST_TYPE_MESSAGE if creating else "目标位置已有同名文件。")
    elif code == "name_too_long":
        message = "文件名或路径太长，超出了系统限制。"
    elif code == "too_many_files":
        message = "打开的文件太多，请稍后再试。"
    else:
        code = "dest_uncreatable" if creating else "task_failed"
        message = "无法创建输出目录。" if creating else "任务失败，未能确定具体原因。"
    recovery = recovery_for(code) or recovery_for("dest_uncreatable")
    return {
        "code": code,
        "message": message,
        "recovery": recovery,
        "target": target,
        "detail": f"{type(exc).__name__}: {exc}"[:400],
    }


def human_size(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "—"
    neg = n < 0
    n = abs(n)
    i = 0
    while n >= 1024 and i < len(UNITS) - 1:
        n /= 1024.0
        i += 1
    if i == 0:
        out = f"{int(n)} {UNITS[i]}"
    elif n >= 100:
        out = f"{n:.0f} {UNITS[i]}"
    else:
        out = f"{n:.1f} {UNITS[i]}"
    return ("-" if neg else "") + out


class InputScan(tuple):
    """Keep the (count, bytes) API; bind the complete traversal to the task."""
    def __new__(cls, count, total, manifest):
        value = super().__new__(cls, (count, total))
        value.manifest = manifest
        return value


def scan_inputs(inputs, *, on_progress=None, cancel=None):
    # Include every name (even a second link), but charge each inode once.
    # This detects ordinary changes, not an atomic snapshot of a live tree.
    manifest = hashlib.sha256()

    def record(path, st):
        manifest.update(os.fsencode(path) + b'\0')
        manifest.update(repr((st.st_dev, st.st_ino, st.st_mode, st.st_size,
                              st.st_mtime_ns, st.st_ctime_ns)).encode('ascii') + b'\0')

    seen = set()
    count = total = 0

    def check_cancel():
        if cancel is not None and cancel.is_set():
            raise RuntimeError("已取消")

    def count_file(path):
        nonlocal count, total
        check_cancel()
        info = os.stat(path, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            raise OSError("Unknown input size")
        record(path, info)
        key = (info.st_dev, info.st_ino)
        if key not in seen:
            seen.add(key)
            count += 1
            total += info.st_size
            if on_progress is not None:
                on_progress(count, total)
        check_cancel()

    def walk_error(error):
        raise error

    for path in inputs:
        check_cancel()
        info = os.stat(path, follow_symlinks=False)
        if stat.S_ISDIR(info.st_mode):
            for root, dirs, files in os.walk(path, onerror=walk_error):
                check_cancel()
                current = os.stat(root, follow_symlinks=False)
                if not stat.S_ISDIR(current.st_mode):
                    raise OSError("Input directory changed")
                record(root, current)
                dirs.sort()
                files.sort()
                for directory in dirs:
                    check_cancel()
                    if os.path.islink(os.path.join(root, directory)):
                        raise OSError("Unknown input size")
                for filename in files:
                    count_file(os.path.join(root, filename))
        else:
            count_file(path)
    check_cancel()
    return InputScan(count, total, manifest.digest())


def parse_size(value, default=None):
    """Accept 10485760, '10m', '700 MB', '1.5g'. Returns bytes or default."""
    if value is None or value == "" or value is False:
        return default
    if isinstance(value, (int, float)):
        return int(value)
    s = str(value).strip().lower().replace(",", "")
    m = re.fullmatch(r"([0-9]*\.?[0-9]+)\s*([kmgt]?)b?", s)
    if not m:
        return default
    num = float(m.group(1))
    mult = {"": 1, "k": 1024, "m": 1024 ** 2, "g": 1024 ** 3, "t": 1024 ** 4}[m.group(2)]
    return int(num * mult)


def app_support_dir() -> str:
    # ARCA_HOME 只替换"用户主目录"，便于测试/多配置目录隔离运行；
    # 缺省仍是 ~/Library/Application Support/Arca。
    home = os.environ.get("ARCA_HOME") or os.path.expanduser("~")
    path = os.path.join(home, "Library", "Application Support", APP_NAME)
    os.makedirs(path, exist_ok=True)
    return path


def state_path(name: str) -> str:
    return os.path.join(app_support_dir(), name)


def read_json(path: str, default):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            return json.load(fh)
    except Exception:
        return default


def _fsync_directory(directory: str) -> None:
    """Propagate failures: the rename is visible but durability is unknown."""
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def write_json(path: str, data, *, strict: bool = False) -> bool:
    """Atomically write *data* as UTF-8 JSON.

    The temporary file is created in the destination directory with a unique
    name, flushed and fsynced, then renamed over the destination. After rename
    a directory sync error means uncertain durability. Return False or raise
    in strict mode. Never assume a failure implies the old file remains.
    """
    directory = os.path.dirname(os.path.abspath(path)) or "."
    tmp = None
    replaced = False
    try:
        fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=directory)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
        replaced = True
        tmp = None
        _fsync_directory(directory)
        return True
    except Exception as exc:
        if tmp is not None:
            try:
                os.unlink(tmp)
            except OSError:
                pass
        if strict:
            raise
        state = '已替换，持久性未确认' if replaced else '写入未确认'
        print(f"[arca] 状态写入失败（{state}）: {path}: {exc}", file=sys.stderr)
        return False


def sanitize_name(name: str) -> str:
    name = unicodedata.normalize("NFC", (name or "").strip())
    name = name.replace("/", "-").replace(":", "-").replace("\0", "")
    name = name.strip(". ")
    return name or "归档"


def reviewable_archive_name(name: str) -> bool:
    """A public leaf that the read-only installation inventory can represent."""
    return (type(name) is str and bool(name) and name.isprintable()
            and not name.startswith('.') and '/' not in name)


def unique_path(path: str) -> str:
    """Return a non-existing sibling path ('name 2.ext')."""
    if not os.path.exists(path):
        return path
    root, ext = os.path.splitext(path)
    if root.lower().endswith((".tar",)):
        pass
    i = 2
    while True:
        cand = f"{root} {i}{ext}"
        if not os.path.exists(cand):
            return cand
        i += 1


def reveal_in_finder(paths) -> None:
    if isinstance(paths, str):
        paths = [paths]
    paths = [p for p in paths if p]
    if not paths:
        return
    try:
        from AppKit import NSWorkspace, NSURL
        urls = [NSURL.fileURLWithPath_(p) for p in paths if os.path.exists(p)]
        if urls:
            NSWorkspace.sharedWorkspace().activateFileViewerSelectingURLs_(urls)
    except Exception:
        pass


def open_with_default(path: str) -> None:
    if path and os.path.exists(path):
        subprocess.Popen(["/usr/bin/open", path])


def open_url(url: str) -> bool:
    """Open an http(s) link in the user's browser.  Anything else is refused."""
    if not re.match(r"^https?://[\w.-]+", url or ""):
        return False
    try:
        from AppKit import NSWorkspace, NSURL
        return bool(NSWorkspace.sharedWorkspace().openURL_(NSURL.URLWithString_(url)))
    except Exception:
        try:
            subprocess.Popen(["/usr/bin/open", url])
            return True
        except Exception:
            return False


def beep() -> None:
    try:
        subprocess.Popen(["/usr/bin/afplay", "/System/Library/Sounds/Glass.aiff"])
    except Exception:
        pass


def tail(text: str, limit: int = 4000) -> str:
    text = (text or "").strip()
    return text[-limit:]


def which_all(names):
    found = []
    for n in names:
        p = shutil.which(n)
        if p:
            found.append(p)
    return found


# ---------------------------------------------------------------- 写入边界
# T04a: 归档解压的路径与链接契约。字符串层面的检查只负责「明显危险」的
# 名字；目录内既有符号链接/被替换的中间目录由 path_within() 在每级写入前
# 再看一次。外部进程在检查之后替换目录的 TOCTOU 竞争无法仅靠 wrapper 消除。
_SYMLINK_MODE = 0o120000


def name_escape(name: str) -> bool:
    """条目名是否试图逃出解压目录（绝对路径、盘符、``..`` 段、NUL）。"""
    if not isinstance(name, str) or not name:
        return False
    raw = name.replace("\\", "/")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw):
        return True
    if "\x00" in raw:
        return True
    return any(seg == ".." for seg in raw.split("/") if seg)


def safe_join(root: str, name: str) -> str | None:
    """把归档条目名安全地拼到 root 下；不安全的名字返回 None。"""
    if not isinstance(name, str) or not name:
        return None
    raw = name.replace("\\", "/")
    if raw.startswith("/") or re.match(r"^[A-Za-z]:", raw) or "\x00" in raw:
        return None
    parts = []
    for seg in raw.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            return None
        parts.append(seg)
    if not parts:
        return None
    return os.path.join(root, *parts)


def path_within(root: str, path: str) -> bool:
    """root 以内已存在的每一段都不得是符号链接；target 必须词法上位于 root 内。

    目标目录本身可以还没创建（任务会先 makedirs）；一旦某一段已存在且是
    symlink，就拒绝继续写入——这是「目录内预先放好的链接把文件引到外面」
    的防线。检查之后被外部进程替换的竞争无法用纯 Python 消除。
    """
    root_abs = os.path.abspath(root)
    target_abs = os.path.abspath(path)
    if target_abs != root_abs and not target_abs.startswith(root_abs + os.sep):
        return False
    rel = os.path.relpath(target_abs, root_abs)
    probe = root_abs
    for part in ([] if rel == "." else rel.split(os.sep)):
        if part in ("", "."):
            continue
        probe = os.path.join(probe, part)
        try:
            st = os.lstat(probe)
        except FileNotFoundError:
            return True          # 更深的部分尚未创建；已检查的父级都是真实目录
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            return False
    return True


def symlink_mode(mode: int) -> bool:
    """ZIP external_attr 高位里的 Unix 模式是否为符号链接。"""
    return (mode & 0o170000) == _SYMLINK_MODE


_INSTANCE_LOCK_FD = None


def _release_instance_lock() -> None:
    global _INSTANCE_LOCK_FD
    fd, _INSTANCE_LOCK_FD = _INSTANCE_LOCK_FD, None
    if fd is None:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    except OSError:
        pass
    try:
        os.close(fd)
    except OSError:
        pass


def acquire_instance_lock():
    """同一 App Support 目录只允许一个 Arca 实例。

    返回 (True, "") 表示当前进程拿到锁；返回 (False, holder) 表示另一个
    实例正持有（holder 是对方写入的 pid/home 行，可能为空）。锁在进程退出时
    由 atexit 释放；不阻塞、不做请求转交。
    """
    global _INSTANCE_LOCK_FD
    if _INSTANCE_LOCK_FD is not None:
        return True, ""
    path = state_path("instance.lock")
    try:
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        # 连锁文件都建不出来时不额外阻塞启动：后续状态写入会各自降级。
        return True, ""
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        try:
            holder = os.pread(fd, 512, 0).decode("utf-8", "replace").strip()
        except OSError:
            holder = ""
        try:
            os.close(fd)
        except OSError:
            pass
        return False, holder
    try:
        os.ftruncate(fd, 0)
        os.pwrite(fd, ("pid=%d home=%s\n" % (os.getpid(), app_support_dir())).encode(),
                  0)
    except OSError:
        pass
    _INSTANCE_LOCK_FD = fd
    atexit.register(_release_instance_lock)
    return True, ""
