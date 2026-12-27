"""7-Zip engine wrapper: listing, creating and extracting archives.

The app ships a universal 7-Zip build ("7zz") so behaviour is identical on
Intel and Apple silicon and does not depend on Homebrew.  When a RAR encoder
(WinRAR's `rar`) is available on the machine it is used for .rar creation,
otherwise RAR stays read-only -- 7-Zip itself cannot create RAR archives.
"""
from __future__ import annotations

import codecs
import errno
import glob
import os
import re
import selectors
import shutil
import subprocess
import sys
import threading
import time

from . import indexsnap
from . import procs
from . import util
from . import updates
from . import zipfix
from . import zst
from . import par2

ENV = dict(os.environ)
ENV.update({
    "LC_ALL": "en_US.UTF-8",
    "LANG": "en_US.UTF-8",
    "LANGUAGE": "en_US",
})

CREATE_FORMATS = ("zip", "7z", "rar", "tar.zst")

# T04c: hard safety caps.  The UI only ever needs the first 800 rows;
# these caps exist so a hostile/fuzzed archive cannot make the app
# collect an unbounded listing in memory.  They are intentionally
# fixed (no settings toggle) and normal archives are far below them.
MAX_LIST_ENTRIES = 200_000
MAX_SYNC_BYTES = 64 << 20

LEVEL_STEPS = (0, 1, 3, 5, 7, 9)          # UI slider position -> -mx
METHOD_LABELS = {
    "auto": "自动",
    "lzma2": "LZMA2",
    "lzma": "LZMA",
    "ppmd": "PPMd",
    "bzip2": "BZip2",
    "deflate": "Deflate",
    "copy": "仅存储",
}

SPLIT_PRESETS = [
    {"id": "none", "label": "不分卷", "bytes": 0},
    {"id": "5m", "label": "5 MB", "bytes": 5 * 1024 ** 2},
    {"id": "10m", "label": "10 MB", "bytes": 10 * 1024 ** 2},
    {"id": "50m", "label": "50 MB", "bytes": 50 * 1024 ** 2},
    {"id": "100m", "label": "100 MB", "bytes": 100 * 1024 ** 2},
    {"id": "700m", "label": "700 MB · CD", "bytes": 700 * 1024 ** 2},
    {"id": "2g", "label": "2 GB · FAT32", "bytes": 2 * 1024 ** 3},
    {"id": "4g", "label": "4 GB", "bytes": 4 * 1024 ** 3},
    {"id": "custom", "label": "自定义…", "bytes": -1},
]

_META_PATTERNS = [".DS_Store", "__MACOSX", "._*", ".Spotlight-V100", ".Trashes", ".fseventsd"]
# WinRAR 的 -x 掩码不认裸名字（-x.DS_Store 匹配不到任何东西，且不报错），
# 必须带通配符才在任意层级生效。
_RAR_XMASK = {".DS_Store": "*.DS_Store", "__MACOSX": "*__MACOSX*", "._*": "*._*",
              ".Spotlight-V100": "*.Spotlight-V100", ".Trashes": "*.Trashes",
              ".fseventsd": "*.fseventsd"}
_ERROR_HINTS = {
    "Wrong password": "密码不正确",
    "Incorrect password": "密码不正确",
    "Can't open as archive": "无法识别的压缩包格式",
    "Cannot open the file as archive": "无法识别的压缩包格式",
    "Headers Error": "文件头损坏，压缩包可能不完整",
    "Data Error": "数据校验失败，文件可能已损坏",
    "Unexpected end of archive": "压缩包不完整（缺少分卷？）",
    "is not supported archive": "该格式暂不支持",
    "No space left on device": "磁盘空间不足",
    "Permission denied": "没有访问权限",
    "Cannot create a file when that file already exists": "目标文件已存在",
    "Read-only file system": "目标磁盘是只读的，不能写入",
    "Is a directory": "目标是一个文件夹，不能当作文件写入",
    "Not a directory": "目标路径里有一段不是文件夹",
    "File exists": "目标位置已存在同名项目",
    "No such file or directory": "目标路径已不存在",
}



_PROGRESS_SEP = re.compile(r"[\r\n]+|\x08+")


def split_progress(buf: str) -> tuple[list[str], str]:
    """Split a 7-Zip output stream into complete records plus the leftover tail.

    7-Zip 26.x redraws its progress line with backspaces when stdout is a pipe,
    so "\\r\\n" alone never terminates a record: the whole stream stayed in the
    buffer and no percentage was ever reported.
    """
    parts = _PROGRESS_SEP.split(buf)
    tail = parts.pop() if parts else ""
    if len(tail) > 65536:          # no separator in sight: keep it bounded
        tail = tail[-4096:]
    return parts, tail


def _reap_process(proc, timeout: float = 5.0) -> None:
    """Stop and reap a child, then close its stdout, without hiding the error
    that triggered cleanup.  Used from engine.run()'s finally path."""
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                pass
    stream = getattr(proc, "stdout", None)
    if stream is not None:
        try:
            stream.close()
        except OSError:
            pass


class EngineError(Exception):
    """A failure with a user-facing Chinese message and optional diagnostics.

    ``str(exc)`` stays the complete message, so older callers keep working.
    The extra fields let the job queue carry a stable error code, a matching
    recovery hint, the target path and raw engine output for the details
    panel.
    """

    def __init__(self, message: str = "", *, code: str = "",
                 recovery: str = "", detail: str = "", target: str = ""):
        super().__init__(message)
        self.code = code
        self.recovery = recovery
        self.detail = detail
        self.target = target


def _candidate_dirs():
    """Look for the bundled 7zz first, then dev-tree locations."""
    here = os.path.dirname(os.path.abspath(__file__))
    dirs = [
        os.path.join(here, "bin"),                  # src/arca/bin
        os.path.join(here, "..", "vendor"),         # bundle: Resources/app/vendor
        os.path.join(here, "..", "..", "vendor"),   # dev: <project>/vendor
        os.path.join(here, "..", "..", "..", "vendor"),
    ]
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
        dirs.insert(0, os.path.join(base, "vendor"))
        exe_dir = os.path.dirname(sys.executable)
        dirs.insert(1, os.path.join(exe_dir, "..", "Resources", "vendor"))
        dirs.insert(2, os.path.join(exe_dir, "..", "Resources", "app", "vendor"))
    return dirs


class Engine:
    def __init__(self, extra_rar_path: str | None = None, *, pinned=None):
        self._pinned = pinned
        self.zz, self.source = self._find_zz() if pinned is None else (pinned[0], 'bundled')
        self.rar = self._find_rar(extra_rar_path) if pinned is None else None
        self.version = self._version()
        if self.version == "?" and self.source == "user":
            # A downloaded engine that no longer runs must not take the app
            # down with it: drop the pointer and go back to the bundled build.
            updates.forget()
            self.zz, self.source = self._find_zz()
            self.version = self._version()
        # Companion binaries.  They are optional as far as the app is
        # concerned: without them the matching format simply reports why.
        self.refresh_helpers()
        self.lock = threading.Lock()
        # T5：一次列举、多次复用。快照只活在本进程内存里。
        self.snapshots = indexsnap.SnapshotStore()

    def refresh_helpers(self):
        """Re-resolve zstd/par2 after a component install."""
        pinned = self._pinned
        self.zstd, self.zstd_source = zst.find_binary() if pinned is None else (pinned[1], 'bundled')
        self.zstd_version = zst.version_of(self.zstd)
        self.par2, self.par2_source = par2.find_binary() if pinned is None else (None, '')
        self.par2_version = par2.version_of(self.par2)

    # ---------------------------------------------------------------- discovery
    def _find_zz(self):
        """Return (path, source).  A user-updated engine wins over the built-in."""
        rec = updates.installed()
        if rec:
            return rec["path"], "user"
        for d in _candidate_dirs():
            for name in ("7zz", "7z"):
                p = os.path.abspath(os.path.join(d, name))
                if os.path.isfile(p) and os.access(p, os.X_OK):
                    return p, "bundled"
        p = shutil.which("7zz") or shutil.which("7z")
        if p:
            return p, "path"
        raise EngineError("未找到 7-Zip 引擎 (7zz)")

    def _find_rar(self, extra: str | None = None) -> str | None:
        """Only trust real WinRAR CLI binaries in well-known locations."""
        cands = [extra, "/usr/local/bin/rar", "/opt/homebrew/bin/rar",
                 "/opt/local/bin/rar", "/usr/local/rar/rar", "/Applications/WinRAR.app/rar"]
        for cand in cands:
            if not cand or not os.path.isfile(cand) or not os.access(cand, os.X_OK):
                continue
            try:
                p = subprocess.run([cand], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, timeout=8)
                text = p.stdout.decode("utf-8", "replace")
                if re.search(r"RAR\s+\d", text) or "WinRAR" in text:
                    return cand
            except Exception:
                continue
        return None

    def _version(self) -> str:
        try:
            out = self._run_sync([self.zz], timeout=10)
            m = re.search(r"7-Zip \(z\) ([0-9.]+)", out)
            return m.group(1) if m else "?"
        except Exception:
            return "?"

    # ------------------------------------------------------------------- basics
    @staticmethod
    def _run_sync(cmd, timeout=60) -> str:
        """Run a short/listing command and collect its output with hard caps.

        T04c: metadata output is bounded by ``MAX_SYNC_BYTES`` and ``timeout``
        so a crafted archive cannot make the app build an unbounded log.  On
        overflow the child is terminated and a clear Chinese error is raised
        instead of silently truncating the listing.
        """
        p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, env=ENV, bufsize=0)
        chunks: list[bytes] = []
        total = 0
        deadline = time.time() + timeout
        selector = selectors.DefaultSelector()
        try:
            selector.register(p.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(cmd, timeout)
                if not selector.select(timeout=min(0.5, remaining)):
                    if p.poll() is not None:
                        continue
                    continue
                chunk = os.read(p.stdout.fileno(), 1 << 20)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_SYNC_BYTES:
                    raise EngineError(
                        f"归档元数据超过上限（{MAX_SYNC_BYTES >> 20} MiB），已停止读取")
                chunks.append(chunk)
        finally:
            try:
                selector.close()
            except Exception:  # noqa: BLE001
                pass
            if p.poll() is None:
                try:
                    p.terminate()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    p.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    try:
                        p.kill()
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        p.wait(timeout=3)
                    except Exception:  # noqa: BLE001
                        pass
            try:
                p.stdout.close()
            except Exception:  # noqa: BLE001
                pass
        return b"".join(chunks).decode("utf-8", "replace")

    def info(self) -> dict:
        local = (updates.installed() or {}) if self.source == 'user' else {}
        return {
            "engine": "7-Zip",
            "engineVersion": self.version,
            "enginePath": self.zz,
            "engineSource": self.source,
            "engineInstalledAt": local.get("installedAt") if self.source == "user" else None,
            "engineUpdatePage": updates.PAGE_URL,
            "rarEncode": bool(self.rar),
            "rarPath": self.rar,
            "zstdVersion": self.zstd_version,
            "zstdPath": self.zstd,
            "zstdSource": self.zstd_source,
            "par2Version": self.par2_version,
            "par2Path": self.par2,
            "par2Source": self.par2_source,
        }

    # ------------------------------------------------------------------ archive
    @staticmethod
    def resolve(path: str) -> str:
        """Given any member/part of a (split) archive, return the entry to open."""
        path = os.path.expanduser(path)
        if os.path.isfile(path):
            low = path.lower()
            # .z01 / .z02 ... -> sibling .zip
            m = re.search(r"\.z(\d{2})$", low)
            if m:
                base = path[: -len(m.group(0))]
                for ext in (".zip",):
                    if os.path.isfile(base + ext):
                        return base + ext
            m = re.search(r"\.r(\d{2})$", low)
            if m:
                base = path[: -len(m.group(0))]
                if os.path.isfile(base + ".rar"):
                    return base + ".rar"
            m = re.search(r"\.part(\d+)\.rar$", low)
            if m and m.group(1) != "1":
                base = re.sub(r"\.part\d+\.rar$", ".part1.rar", path, flags=re.I)
                if os.path.isfile(base):
                    return base
            return path
        if os.path.exists(path + ".001"):
            return path + ".001"
        base = path
        for ext in (".zip", ".7z", ".rar"):
            if os.path.exists(base + ext + ".001"):
                return base + ext + ".001"
        return path

    def parts(self, entry: str) -> list[str]:
        base = entry
        if re.search(r"\.\d{3}$", base):
            base = base[:-4]
        found = sorted(glob.glob(glob.escape(base) + ".[0-9][0-9][0-9]"))
        return found

    # --------------------------------------------------------- index snapshot
    def invalidate_index(self, path: str) -> None:
        """Drop every snapshot of this archive (T5 失效条件：写入该路径之后）。"""
        self.snapshots.invalidate(path)

    def _slt_listing(self, entry: str, password: str = ""):
        """One ``7zz l -slt`` pass, parsed.  T5: the only place that spawns the
        lister, so every consumer can be served from one immutable snapshot.

        Returns ``(out, meta, entries, raw, needs_password, name_encoding,
        attrs_ok)``.  ``raw`` always keeps 7-Zip's own ``Attributes``; when the
        names had to come from ``zipfix`` instead, ``entries`` is the decoded
        display listing and ``attrs_ok`` is False -- such a listing can never
        stand in for the link precheck, so it is never published as a snapshot.
        """
        cmd = [self.zz, "l", "-slt", entry]
        if password:
            cmd.insert(1, "-p" + password)
        # T5：边读边解析，不把整份 -slt 输出收进内存（见 _stream_slt）。
        meta, entries, needs_password, out = _stream_slt(cmd, timeout=120)
        ftype = (meta.get("Type") or "").strip()
        # 7-Zip's macOS build cannot map the OEM code page used by Windows ZIPs,
        # so every high byte lands in the private-use area (U+EFD6 …).  Detect it
        # and re-read the names from the central directory instead.
        garbled = any(0xE000 <= ord(ch) <= 0xF8FF
                      for e in entries[:400] for ch in e["path"])
        raw = entries
        name_encoding = "utf-8"
        attrs_ok = True
        if garbled and ftype.lower() in ("zip", "zipx"):
            plan = zipfix.plan(entry)
            if plan:
                entries = plan["entries"]
                name_encoding = plan["encoding"]
                attrs_ok = False
        return out, meta, entries, raw, needs_password, name_encoding, attrs_ok

    def _index_listing(self, entry: str, password: str = "", saved: bool = False,
                       strict: bool = True) -> dict:
        """Full listing with attributes: reuse the snapshot, else list once and
        publish it.

        ``strict`` decides whether an unreadable listing is an error:
        ``list_entries`` needs the distinction (empty archive vs. cannot read),
        ``precheck_extract`` does not -- a wrong password is reported by the real
        run(), never treated here as a safety conclusion.
        """
        ctx = indexsnap.context_key(password, saved)
        snap = self.snapshots.get(entry, ctx)
        if snap is not None:
            return snap.listing
        before = indexsnap.identity(entry)
        out, meta, entries, raw, needs_password, name_encoding, attrs_ok = \
            self._slt_listing(entry, password)
        if strict and not meta and not entries and not needs_password:
            raise EngineError(_hint(out) or "无法读取该压缩包")
        listing = {"meta": meta, "entries": entries, "raw": raw,
                   "needsPassword": needs_password, "nameEncoding": name_encoding}
        if attrs_ok and (meta or entries) and before is not None:
            after = indexsnap.identity(entry)
            # 列举期间归档变了：本次照常返回，但**不发布**（决策记录 §2）。
            if after is not None and after == before:
                self.snapshots.put(entry, ctx, after, listing)
        return listing

    def inspect(self, raw_path: str, password: str = "", saved: bool = False) -> dict:
        entry = self.resolve(raw_path)
        if not os.path.exists(entry):
            raise EngineError("文件不存在：" + raw_path)
        if zst.is_zstd(entry):
            return self._inspect_zstd(entry, raw_path)
        # T5：同一密码上下文里已经列举过就直接复用，不再跑 7zz。
        snap = self.snapshots.get(entry, indexsnap.context_key(password, saved))
        if snap is not None:
            listing = snap.listing
            return self._inspect_result(entry, raw_path, listing["meta"],
                                        listing["entries"], listing["needsPassword"],
                                        password, listing["nameEncoding"])
        if not password and not self.parts(entry):
            result = self._inspect_zip(entry, raw_path)
            if result is not None:
                return result
        return self._inspect_7zz(entry, raw_path, password, saved=saved)

    def check_password(self, raw_path: str, password: str,
                       entry_path: str | None = None,
                       timeout: int = 30) -> bool:
        """Validate a password for listing-visible encrypted archives.

        Header-encrypted archives already fail in ``inspect``; data-only
        encrypted ZIP/7z/RAR archives list fine with any password, so the only
        honest check is decrypting real data.  Test one encrypted member (the
        first safe name in archive order, which also keeps solid 7z cheap).
        Returns False on a wrong password; raises EngineError when the engine
        cannot run or times out.
        """
        if not password:
            return False
        resolved = self.resolve(raw_path)
        target = entry_path
        # 7-Zip parses member names as patterns/switches: a direct target with
        # leading "-"/"@" or wildcard characters would not address exactly one
        # member.  Drop it and fall back to the listing-based path below.
        if target is not None and (target.startswith(("-", "@"))
                                   or any(ch in target for ch in "*?[")):
            target = None
        if target is None:
            info = self.inspect(raw_path, password)
            enc = [e["path"] for e in info.get("entries", [])
                   if e.get("encrypted") and not e.get("isDir")]
            if not enc:
                return True
            # 7-Zip parses names as patterns/switches: a selected entry with
            # leading "-"/"@" or wildcard characters would not address exactly
            # one member.  Prefer a plain name; otherwise test the whole archive.
            target = next((p for p in enc if not p.startswith(("-", "@"))
                           and not any(ch in p for ch in "*?[")), None)
            if target is None:
                cmd = [self.zz, "t", "-p" + password, resolved]
                return self._run_password_probe(cmd, timeout)
        cmd = [self.zz, "t", "-p" + password, resolved, target]
        return self._run_password_probe(cmd, timeout)

    @staticmethod
    def _run_password_probe(cmd: list[str], timeout: int) -> bool:
        try:
            proc = subprocess.run(cmd, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, env=ENV,
                                  timeout=timeout)
        except subprocess.TimeoutExpired:
            raise EngineError("验证密码超时，请改用“仅校验”或稍后重试")
        except OSError:
            raise EngineError("无法启动内置 7-Zip 进行密码校验")
        return proc.returncode == 0

    def list_entries(self, raw_path: str, password: str = "",
                     saved: bool = False) -> list[dict]:
        """Every entry of the archive, without the 800-row UI cap.

        Partial extraction must reject names that are not real archive entries
        *before* a job exists, so membership is checked against this full
        listing instead of the capped payload the UI receives.  Name decoding
        follows ``inspect`` (including the zipfix/legacy-ZIP mapping).
        """
        entry = self.resolve(raw_path)
        if not os.path.exists(entry):
            raise EngineError("文件不存在：" + raw_path)
        if zst.is_zstd(entry):
            return zst.listing(entry)["entries"]
        listing = self._index_listing(entry, password, saved)
        return [{k: v for k, v in e.items() if k != "attributes"}
                for e in listing["entries"]]

    # ------------------------------------------------------- extract precheck
    def precheck_extract(self, raw_path: str, password: str = "",
                         saved: bool = False) -> None:
        """7-Zip / RAR 解压前的路径与链接预检（T04a）。

        7zz 不在沙箱里运行，wrapper 只能先拒绝「明确危险」的归档（绝对路径、
        ``..`` 段、符号链接条目），再依赖 7zz 自己的清理行为；检查之后目标目录
        被外部进程替换的 TOCTOU 竞争无法被这里完全消除（见
        docs/ENGINEERING-NOTES.md「写入边界与链接策略」）。
        """
        entry = self.resolve(raw_path)
        if not os.path.exists(entry):
            raise EngineError("文件不存在：" + raw_path)
        if zst.is_zstd(entry):
            return
        # 统一用 7zz 的完整列表：zipfile 快速路径不保留 Unix 模式，看不到
        # 符号链接条目；7zz 的 -slt 输出两种容器都能覆盖。加密归档交给真正
        # 的 run() 去报密码错误，这里不把「读不到列表」当成安全结论。
        # T5：复用快照里的 raw 条目（带 Attributes），不再自己列举一遍。
        listing = self._index_listing(entry, password, saved, strict=False)
        self._reject_unsafe_entries(listing["raw"])

    @staticmethod
    def _reject_unsafe_entries(entries: list[dict]) -> None:
        bad = [e.get("path") or "" for e in entries
               if util.name_escape(e.get("path") or "")]
        links = [e.get("path") or "" for e in entries
                 if _is_link_attributes(e.get("attributes") or "")]
        if bad:
            raise EngineError(
                "归档包含不安全路径（%d 个，如 %s），已拒绝解压" % (len(bad), bad[0]))
        if links:
            raise EngineError(
                "归档包含符号链接（%d 个，如 %s），已拒绝自动解压以避免路径逃逸；"
                "请先在隔离环境手动解压" % (len(links), links[0]))

    def _inspect_zip(self, entry: str, raw_path: str, full: bool = False):
        import struct
        import zipfile

        methods = {0: "Store", 8: "Deflate", 12: "BZip2"}
        try:
            with open(entry, "rb") as source:
                end = zipfile._EndRecData(source)
                if (not end or end[1] or end[2] or end[3] != end[4]
                        or end[9] + 22 + len(end[8]) != os.path.getsize(entry)
                        or end[6] + end[5] != end[9]):
                    return None
                source.seek(0)
                if source.read(4) not in (b"PK\x03\x04", b"PK\x05\x06"):
                    return None
            with zipfile.ZipFile(entry) as archive:
                infos = archive.infolist()
                if len(infos) > MAX_LIST_ENTRIES:
                    raise EngineError(
                        f"归档条目数超过上限（{MAX_LIST_ENTRIES:,}），暂不支持")
                decoded = []
                for zi in infos:
                    archive.fp.seek(zi.header_offset)
                    local = archive.fp.read(30)
                    if len(local) != 30 or local[:4] != b"PK\x03\x04":
                        return None
                    local_name, local_extra = struct.unpack_from("<HH", local, 26)
                    if local_extra:
                        return None
                    if zi.header_offset + 30 + local_name + zi.compress_size > end[6]:
                        return None
                    if (zi.volume or zi.flag_bits & ~0x808
                            or zi.compress_type not in methods
                            or zi.external_attr & 0x10 and not zi.is_dir()):
                        return None
                    offset = 0
                    while offset < len(zi.extra):
                        tag, size = struct.unpack_from("<HH", zi.extra, offset)
                        if tag != 1 or offset + 4 + size > len(zi.extra):
                            return None
                        offset += 4 + size
                    name, encoding = zipfix._decode_with(zi)
                    if name is None or "\\" in name or "\x00" in name:
                        return None
                    decoded.append((name, encoding))
                fixed = any(name != zi.filename for zi, (name, _) in zip(infos, decoded))
                if fixed and not any(not zi.flag_bits & 0x800 and not zi.filename.isascii()
                                     for zi in infos[:400]):
                    return None
                if not fixed and any(not 1 <= zi.date_time[1] <= 12
                                     or not 1 <= zi.date_time[2] <= 31 for zi in infos):
                    return None
                name_encoding = next((enc for zi, (name, enc) in zip(infos, decoded)
                                      if name != zi.filename), "utf-8") if fixed else "utf-8"
                entries = []
                for zi, (name, _) in zip(infos, decoded):
                    is_dir = zi.is_dir()
                    entries.append({
                        "path": name if fixed else name.rstrip("/") if is_dir else name,
                        "size": zi.file_size, "packed": zi.compress_size,
                        "modified": "%04d-%02d-%02d %02d:%02d:%02d" % zi.date_time,
                        "isDir": is_dir, "encrypted": False,
                        "crc": "" if fixed or is_dir and not zi.CRC else "%08X" % zi.CRC,
                        "method": "" if fixed else methods[zi.compress_type],
                    })
            return self._inspect_result(entry, raw_path, {"Type": "zip"}, entries,
                                        False, "", name_encoding, full=full)
        except (OSError, ValueError, UnicodeError, struct.error, zipfile.BadZipFile):
            return None

    def _inspect_7zz(self, entry: str, raw_path: str, password: str = "",
                     full: bool = False, saved: bool = False) -> dict:
        # No `-ba`: bare mode also hides the archive header block, which is the
        # only thing a *valid empty* archive prints.  Entry blocks are still
        # parsed the same way, and the header gives us Type/Solid/Method that
        # the bare listing never carried.
        before = indexsnap.identity(entry)
        out, meta, entries, raw, needs_password, name_encoding, attrs_ok = \
            self._slt_listing(entry, password)
        if not meta and not entries:
            if needs_password:
                return {
                    "path": entry, "rawPath": raw_path,
                    "type": "unknown", "label": _type_label("", entry),
                    "needsPassword": True, "encrypted": True, "entries": [],
                    "counts": {"files": 0, "dirs": 0}, "size": os.path.getsize(entry),
                    "physicalSize": os.path.getsize(entry), "uncompressed": 0,
                    "parts": [], "isSplit": bool(self.parts(entry)),
                    "ratio": 0, "solid": False, "method": "",
                    "entriesTruncated": 0,
                    "error": "目录已加密，需要密码",
                }
            raise EngineError(_hint(out) or "无法读取该压缩包")

        if attrs_ok and before is not None:
            after = indexsnap.identity(entry)
            # T5：列举前后身份一致才发布；期间被改写就只服务本次请求。
            if after is not None and after == before:
                self.snapshots.put(entry, indexsnap.context_key(password, saved),
                                   after, {"meta": meta, "entries": entries,
                                           "raw": raw,
                                           "needsPassword": needs_password,
                                           "nameEncoding": name_encoding})
        return self._inspect_result(entry, raw_path, meta, entries, needs_password,
                                    password, name_encoding, full=full)

    def _inspect_result(self, entry, raw_path, meta, entries, needs_password,
                        password, name_encoding, full: bool = False):
        # T04a: attributes are only used by precheck_extract(); keep them out of
        # the payload so fast/slow listing shapes stay comparable.  T5: totals
        # come from the untouched listing, so only the rows actually sent get
        # copied -- a 200k snapshot must not be re-copied in full per inspect.
        total_u = sum(e["size"] for e in entries if not e["isDir"])
        files = sum(1 for e in entries if not e["isDir"])
        dirs = sum(1 for e in entries if e["isDir"])
        encrypted = any(e["encrypted"] for e in entries)
        ftype = (meta.get("Type") or "").strip()
        label = _type_label(ftype, entry)
        parts = self.parts(entry)
        physical = int(meta.get("Physical Size") or 0) or os.path.getsize(entry)
        if parts:
            physical = sum(os.path.getsize(p) for p in parts)
        header_enc = False
        if entries and all(e["encrypted"] for e in entries if not e["isDir"]):
            header_enc = bool(password) and ftype.lower() == "7z"
        return {
            "path": entry,
            "rawPath": raw_path,
            "type": ftype.lower(),
            "label": label,
            "needsPassword": needs_password,
            "encrypted": encrypted,
            "headerEncrypted": header_enc,
            "solid": (meta.get("Solid") or "-") == "+",
            "method": (meta.get("Method") or "").strip(),
            "size": physical,
            "physicalSize": physical,
            "uncompressed": total_u,
            "ratio": round(total_u / physical, 2) if physical else 0,
            "counts": {"files": files, "dirs": dirs},
            "parts": [os.path.basename(p) for p in parts],
            "isSplit": bool(parts) or ftype.lower() == "split",
            "nameEncoding": name_encoding,
            "entries": [{k: v for k, v in e.items() if k != "attributes"}
                        for e in (entries if full else entries[:800])],
            "entriesTruncated": 0 if full else max(0, len(entries) - 800),
            "error": None,
        }

    # ---------------------------------------------------------------- creation
    def _inspect_zstd(self, entry: str, raw_path: str) -> dict:
        """Same shape as the 7-Zip branch so the UI needs no special case."""
        try:
            listing = zst.listing(entry)
        except zst.ZstdError as exc:
            raise EngineError(str(exc))
        entries = listing["entries"]
        files = sum(1 for e in entries if not e["isDir"])
        dirs = sum(1 for e in entries if e["isDir"])
        physical = listing["size"]
        total_u = listing["uncompressed"]
        single = listing.get("single", False)
        return {
            "path": entry,
            "rawPath": raw_path,
            # `tar.zst` keeps the reported type aligned with the format id the
            # API accepts, so a round trip through the UI cannot mis-name it.
            "type": "zst" if single else "tar.zst",
            "label": listing["label"],
            "needsPassword": False,
            "encrypted": False,
            "headerEncrypted": False,
            "solid": False,
            "method": listing["method"],
            "size": physical,
            "physicalSize": physical,
            "uncompressed": total_u,
            "ratio": round(total_u / physical, 2) if physical and total_u else 0,
            "counts": {"files": files, "dirs": dirs},
            "parts": [],
            "isSplit": False,
            "entries": entries[:800],
            "entriesTruncated": listing.get("truncated", 0),
            "single": single,
            # No password support, and no multi-entry table for a bare .zst.
            "capabilities": {"encrypt": False, "split": False, "solid": False},
            "error": None,
        }
    def build_add_cmd(self, opts: dict, base_dir: str) -> list[str]:
        fmt = opts["format"]
        engine = self.rar if fmt == "rar" else self.zz
        if fmt == "rar" and not engine:
            raise EngineError("创建 RAR 需要安装 WinRAR 命令行工具")
        cmd = [engine, "a"]
        level = _level(opts.get("level"))
        if fmt == "rar":
            # WinRAR: -m0..-m5 controls the compression level
            cmd.append("-m%d" % min(5, max(0, round(level * 5 / 9))))
        else:
            # 7-Zip: -mx=0..9 controls the compression level
            cmd.append("-mx=%d" % level)
        if fmt == "zip":
            cmd.append("-tzip")
            if opts.get("password"):
                cmd.append("-mem=AES256")
        elif fmt == "7z":
            cmd.append("-t7z")
            method = (opts.get("method") or "auto").lower()
            spec = {"lzma2": "-m0=lzma2", "lzma": "-m0=lzma", "ppmd": "-m0=ppmd",
                    "bzip2": "-m0=bzip2", "deflate": "-m0=deflate", "copy": "-m0=copy"}
            if method in spec:
                cmd.append(spec[method])
            if opts.get("solid", True):
                cmd.append("-ms=on")
            else:
                cmd.append("-ms=off")
        # fmt == "rar" 不需要类型开关：走的是真正的 WinRAR CLI，压缩档类型
        # 就是 rar 本身。`-trar` 是 7-Zip 语法，WinRAR 报 Unknown option。

        pw = opts.get("password") or ""
        if pw:
            if fmt == "rar" and opts.get("encryptNames"):
                cmd.append("-hp" + pw)
            else:
                cmd.append("-p" + pw)
            if fmt == "7z" and opts.get("encryptNames", True):
                cmd.append("-mhe=on")

        split = int(opts.get("splitBytes") or 0)
        if split > 0:
            if split < 64 * 1024:
                raise EngineError("分卷大小不能小于 64 KB")
            # -v<size>b 的 b 后缀（字节）两家都认。
            cmd.append("-v%db" % split)

        threads = opts.get("threads")
        if threads:
            # WinRAR 的线程开关是 -mt<N>；-mmt= 是 7-Zip 的。
            cmd.append(("-mt%d" if fmt == "rar" else "-mmt=%d") % int(threads))

        if opts.get("excludeMeta", True):
            for pat in _META_PATTERNS:
                # -xr! 是 7-Zip 的递归排除；WinRAR 用 -x<通配符掩码>。
                cmd.append("-x" + _RAR_XMASK[pat] if fmt == "rar" else "-xr!" + pat)

        # -bsp/-bso/-bse 是 7-Zip 的输出流开关；WinRAR 不认，它的等价物是
        # -idc（免版权横幅）+ -idn（不逐个报名字，保留百分比进度）。
        cmd += ["-idcn", "-y"] if fmt == "rar" else ["-bsp1", "-bso0", "-bse1", "-y"]
        cmd.append(opts["output"])
        cmd.append("--")
        cmd += opts["relative"]
        return cmd

    def build_extract_cmd(self, opts: dict) -> list[str]:
        entry = self.resolve(opts["archive"])
        fmt = (opts.get("format") or "").lower()
        use_rar = fmt.startswith("rar") and self.rar is not None
        pw = opts.get("password") or ""
        mode = opts.get("overwrite") or "rename"
        # Partial extraction: only the selected entry names are passed to the
        # engine.  Names are validated by server._extract_entries() before a
        # job exists (no wildcards / traversal), so they are safe positional
        # arguments here.  A selected directory pulls its subtree, which is
        # 7-Zip's / WinRAR's own rule for a directory name.
        entries = [str(e) for e in (opts.get("entries") or [])]
        if use_rar:
            # WinRAR 的目标目录是位置参数，且必须以路径分隔符结尾，否则
            # 会被当成文件掩码；-o 家族是覆盖开关（7-Zip 才用 -o<目录> 与
            # -ao*）。WinRAR 没有「仅更新」开关，newer 落到 -or（同样不
            # 破坏既有文件）。语法：rar x <archive> [files…] [dest\] ——
            # 目标目录必须排在选择项之后。
            cmd = [self.rar, "x", entry]
            if pw:
                cmd.append("-p" + pw)
            cmd.append({"overwrite": "-o+", "skip": "-o-",
                        "rename": "-or", "newer": "-or"}.get(mode, "-or"))
            cmd += ["-idcn", "-y"]
            cmd += entries
            cmd.append(opts["dest"] + os.sep)
            return cmd
        cmd = [self.zz, "x", entry, "-o" + opts["dest"]]
        if pw:
            cmd.append("-p" + pw)
        cmd.append({ "overwrite": "-aoa", "skip": "-aos",
                     "rename": "-aou", "newer": "-aot" }.get(mode, "-aou"))
        cmd += ["-bsp1", "-bso0", "-bse1", "-y"]
        if entries:
            # `--` stops switch parsing; without it a name starting with "-"
            # would be read as an option (server rejects those too, belt and
            # braces).
            cmd.append("--")
            cmd += entries
        return cmd

    def build_test_cmd(self, archive: str, password: str = "") -> list[str]:
        cmd = [self.zz, "t", self.resolve(archive), "-bsp1", "-bso0", "-bse1"]
        if password:
            cmd.insert(1, "-p" + password)
        return cmd

    # ----------------------------------------------------------------- running
    def run(self, cmd: list[str], cwd: str | None = None, on_progress=None,
            cancel: threading.Event | None = None, total_bytes: int = 0) -> tuple[int, str]:
        """Run a 7z command, streaming progress. Returns (exit_code, text_log).

        The child is always reaped and its stdout closed, including when a
        read/callback raises: jobs roll back only after the engine can no longer
        write into the destination.
        """
        proc = subprocess.Popen(
            cmd, cwd=cwd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT, env=ENV, bufsize=0,
        )
        procs.register(proc)
        chunks = []
        buf = ""
        last = [0.0, 0.0]  # time, percent
        speed = [0.0]

        def emit(percent, line):
            if not on_progress:
                return
            now = time.time()
            # Only a real percentage feeds the speed estimate: phase lines such
            # as "Scan" arrive with percent=None and must not become a baseline.
            if percent is not None and total_bytes:
                dt = now - last[0]
                if last[0] and dt > 0.25:
                    db = (percent - last[1]) / 100.0 * total_bytes
                    inst = max(0.0, db / dt)
                    speed[0] = inst if speed[0] == 0 else speed[0] * 0.7 + inst * 0.3
                    last[0], last[1] = now, percent
                elif not last[0]:
                    last[0], last[1] = now, percent
            on_progress(percent, line, speed[0])

        try:
            while True:
                if cancel is not None and cancel.is_set():
                    try:
                        proc.terminate()
                    except Exception:
                        pass
                    time.sleep(0.4)
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    break
                chunk = proc.stdout.read(4096)
                if not chunk:
                    break
                text = chunk.decode("utf-8", "replace")
                chunks.append(text)
                buf += text
                # 7-Zip 26.x rewrites its progress line with backspaces when
                # output is not a terminal, so "\r\n" alone never splits
                # anything: the whole stream stayed in buf and no percent was
                # ever reported.
                parts, buf = split_progress(buf)
                for line in parts:
                    line = line.strip()
                    if not line:
                        continue
                    m = re.findall(r"(\d{1,3})%", line)
                    if m:
                        emit(min(100, int(m[-1])), line)
                    elif "Scan" in line:
                        # The first phase prints "0M Scan ." with no percent yet;
                        # without this the UI sat on 「准备中」 until 1% arrived.
                        emit(None, line)
            # The last record has no separator after it: flush it, otherwise the
            # final 100% never reaches the UI and the job looks stuck at 99%.
            tail_parts, tail = split_progress(buf)
            for line in [*tail_parts, tail]:
                line = line.strip()
                if not line:
                    continue
                m = re.findall(r"(\d{1,3})%", line)
                if m:
                    emit(min(100, int(m[-1])), line)
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                pass
            code = proc.returncode if proc.returncode is not None else -1
            log = "".join(chunks)
            return code, log
        finally:
            procs.unregister(proc)
            _reap_process(proc)


# --------------------------------------------------------------------- parsing
# T04a: 7zz -slt 的 Attributes 里，符号链接最明显的标志是 unix 模式 token
# 以 l 开头（如 "A lrwxr-xr-x" / " lrwxrwxrwx"）；个别引擎只写单字母 L。
_LINK_ATTR_RE = re.compile(r"(?:^|\s)l[rwxStTs-]{9}(?:\s|$)")


def _is_link_attributes(attrs: str) -> bool:
    attrs = (attrs or "").strip()
    if not attrs:
        return False
    if _LINK_ATTR_RE.search(attrs):
        return True
    return "L" in attrs.split()


def _slt_entry(data: dict, pool: dict | None = None) -> dict:
    """One -slt entry block -> the dict every consumer reads.

    pool shares the string objects of the low-cardinality fields: a 200k-entry
    snapshot has only a handful of distinct method / attributes / modified
    values, so storing one copy each saves hundreds of kilobytes.  path and
    crc are near-unique and stay out of the pool.
    """
    attrs = data.get("Attributes", "")
    path = data.get("Path", "")
    is_dir = (attrs.strip().startswith("D") or path.endswith("/")
              or data.get("Folder") == "+")
    try:
        size = int(data.get("Size") or 0)
    except ValueError:
        size = 0
    try:
        packed = int(data.get("Packed Size") or 0)
    except ValueError:
        packed = 0
    modified = (data.get("Modified") or "")[:19]
    method = data.get("Method", "")
    if pool is not None:
        attrs = pool.setdefault(attrs, attrs)
        modified = pool.setdefault(modified, modified)
        method = pool.setdefault(method, method)
    return {
        "path": path,
        "size": size,
        "packed": packed,
        "modified": modified,
        "isDir": is_dir,
        "encrypted": data.get("Encrypted") == "+",
        "crc": data.get("CRC", ""),
        "method": method,
        # T04a: 7zz -slt 的 Unix 模式可能出现 "lrwxr-xr-x"（符号链接），
        # 解压预检靠它拒绝含链接的归档。
        "attributes": attrs,
    }


def _parse_slt(text: str) -> tuple[dict, list[dict]]:
    meta: dict = {}
    entries: list[dict] = []
    for block in re.split(r"\n\s*\n", text or ""):
        data = {}
        for line in block.splitlines():
            if " = " in line:
                k, v = line.split(" = ", 1)
                data[k.strip()] = v.strip()
        if not data:
            continue
        if "Attributes" in data or "Folder" in data:
            entries.append(_slt_entry(data))
        elif "Type" in data and not meta:
            meta = data
    return meta, entries


# T5 内存：整份 -slt 输出不能先收下来再解析。实测 20 万条的输出约 59 MB 文本，
# _run_sync 收字节块 + join + decode 三份副本就占 ~190 MiB，re.split 再造 20 万个
# 块字符串 ~62 MiB，最后才轮到条目本身（保留态约 131 MiB）。峰值 301.6 MiB 里
# 一多半是这些一次性中间量 —— 预算 MAX_SNAPSHOT_BYTES 对最大归档因此永远够不着。
# 边读边切块、解析完即丢，峰值才等于保留量。
_PW_RE = re.compile(r"(Wrong password|Enter password|encrypted archive)", re.I)
_PW_OVERLAP = 64        # 最长标记 "encrypted archive" 的两倍，跨块也能命中
_HINT_KEEP = 1 << 20    # 只留首尾各 1 MiB 给 _hint()；它只在「一条都没列出来」时用


def _stream_slt(cmd, timeout=120) -> tuple[dict, list[dict], bool, str]:
    """Run "7zz l -slt" and parse blocks as they arrive.

    Returns (meta, entries, needs_password, text).  text is a bounded
    head+tail sample of the log rather than the whole thing: its only consumer
    is _hint() on the "listed nothing at all" error path, where the output is a
    short error message.  The password markers are matched against the full
    stream (with overlap), so needs_password is unchanged.
    """
    meta: dict = {}
    entries: list[dict] = []
    pool: dict = {}
    total = 0
    found_pw = False
    overlap = ""
    head: list[str] = []
    head_len = 0
    tail = ""
    buf = ""
    block: list[str] = []
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")

    def close_block() -> None:
        nonlocal meta
        if not block:
            return
        data = {}
        for line in "\n".join(block).splitlines():
            if " = " in line:
                k, v = line.split(" = ", 1)
                data[k.strip()] = v.strip()
        block.clear()
        if not data:
            return
        if "Attributes" in data or "Folder" in data:
            entries.append(_slt_entry(data, pool))
            if len(entries) > MAX_LIST_ENTRIES:
                raise EngineError(
                    f"归档条目数超过上限（{MAX_LIST_ENTRIES:,}），暂不支持")
        elif "Type" in data and not meta:
            meta = data

    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, env=ENV, bufsize=0)
    selector = selectors.DefaultSelector()
    try:
        selector.register(p.stdout, selectors.EVENT_READ)
        deadline = time.time() + timeout
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise subprocess.TimeoutExpired(cmd, timeout)
            if not selector.select(timeout=min(0.5, remaining)):
                continue
            chunk = os.read(p.stdout.fileno(), 1 << 20)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_SYNC_BYTES:
                raise EngineError(
                    f"归档元数据超过上限（{MAX_SYNC_BYTES >> 20} MiB），已停止读取")
            text = decoder.decode(chunk)
            if not text:
                continue
            if not found_pw:
                probe = overlap + text
                if _PW_RE.search(probe):
                    found_pw = True
                overlap = probe[-_PW_OVERLAP:]
            if head_len < _HINT_KEEP:
                take = text[:_HINT_KEEP - head_len]
                head.append(take)
                head_len += len(take)
            tail = (tail + text)[-_HINT_KEEP:]
            buf += text
            if "\n" not in buf:
                continue
            lines = buf.split("\n")
            buf = lines.pop()
            for line in lines:
                if line.strip():
                    block.append(line)
                else:
                    close_block()
        buf += decoder.decode(b"", True)
        if buf:
            block.append(buf)
        close_block()
    finally:
        try:
            selector.close()
        except Exception:  # noqa: BLE001
            pass
        if p.poll() is None:
            try:
                p.terminate()
            except Exception:  # noqa: BLE001
                pass
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                try:
                    p.kill()
                except Exception:  # noqa: BLE001
                    pass
                try:
                    p.wait(timeout=3)
                except Exception:  # noqa: BLE001
                    pass
        try:
            p.stdout.close()
        except Exception:  # noqa: BLE001
            pass
    return meta, entries, found_pw, "".join(head) + tail


def _type_label(ftype: str, path: str) -> str:
    t = (ftype or "").lower()
    if t in ("7z",):
        return "7Z"
    if t in ("zip", "zipx"):
        return "ZIP"
    if t.startswith("rar"):
        return "RAR"
    if t in ("tar",):
        return "TAR"
    if t in ("zst", "zstd"):
        return "TAR.ZST" if path.lower().endswith(".tar.zst") else "ZST"
    if t in ("split", "", "unknown"):
        low = path.lower()
        if low.endswith(".tar.zst") or low.endswith(".tzst"):
            return "TAR.ZST"
        if low.endswith(".zst"):
            return "ZST"
        if ".7z" in low:
            return "7Z"
        if ".zip" in low:
            return "ZIP"
        if ".rar" in low:
            return "RAR"
        return "压缩包"
    return t.upper()


def _level(pos) -> int:
    try:
        pos = int(pos)
    except (TypeError, ValueError):
        pos = 3
    pos = min(5, max(0, pos))
    return LEVEL_STEPS[pos]


def _hint(log: str) -> str:
    for needle, msg in _ERROR_HINTS.items():
        if needle.lower() in (log or "").lower():
            return msg
    return ""


ZIP_PASSWORD_HINT = ("ZIP 格式暂不支持含中文等非 ASCII 字符的密码，"
                     "请改用 7z 格式（同时会加密文件名，更安全）")

_ERRNO_LINE = re.compile(r"errno=(\d+)\s*:\s*([^:\n]+?)(?:\s*:\s*(.+))?\s*$")
_OP_HEAD = re.compile(r"^(?:System\s+)?(?:ERROR|WARNING)\s*:?\s*", re.I)


def _errno_entries(log: str) -> list[dict]:
    """Parse 7-Zip lines of the form ``op : errno=N : reason : path``."""
    entries = []
    prev_op = ""
    for raw in (log or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        if "errno=" not in line:
            cleaned = _OP_HEAD.sub("", line).strip().rstrip(":").strip()
            if cleaned:
                prev_op = cleaned
            continue
        head, _, tail = line.partition("errno=")
        op = _OP_HEAD.sub("", head).strip().rstrip(":").strip()
        if not op:
            op = prev_op
        m = _ERRNO_LINE.match("errno=" + tail)
        if not m:
            continue
        path = (m.group(3) or "").strip()
        if path and path != "/":
            path = path.rstrip("/") or "/"
        entries.append({
            "errno": int(m.group(1)),
            "reason": m.group(2).strip(),
            "path": path,
            "op": op,
            "line": line,
        })
    return entries


def _path_state(path: str) -> str:
    if not path:
        return ""
    try:
        if os.path.isdir(path):
            return "dir"
        if os.path.lexists(path):
            return "file"
    except OSError:
        return ""
    return "missing"


def _blocking_file(path: str, dest: str = "") -> str:
    """Return the nearest non-directory ancestor of ``path`` (up to ``dest``)."""
    if not path:
        return ""
    stop = os.path.abspath(dest) if dest else ""
    cur = os.path.abspath(path)
    while cur and cur != os.path.dirname(cur):
        parent = os.path.dirname(cur)
        if stop and parent == stop:
            break
        if parent and parent != stop and _path_state(parent) == "file":
            return parent
        cur = parent
    if stop and _path_state(stop) == "file":
        return stop
    return ""


def _input_failure(operation: str, op: str) -> bool:
    return operation == "test" or any(token in op.lower() for token in (
        "open archive", "open the archive", "open input", "read input",
        "open source", "open file for reading"))


_INPUT_ERRORS = {
    errno.ENOENT: ("来源文件已不存在。", "path_missing"),
    errno.EACCES: ("没有读取来源文件的权限。", "permission"),
    errno.EPERM: ("没有读取来源文件的权限。", "permission"),
    errno.ENOTDIR: ("来源路径里有一段不是文件夹。", "not_dir"),
    errno.EISDIR: ("来源是文件夹，不能当作文件读取。", "is_dir"),
}
_INPUT_RECOVERY = "请确认来源文件仍在原位置并且允许读取。"


def _classify_errno(entries: list[dict], dest: str = "", operation: str = "") -> dict | None:
    """Explain 7-Zip errno failures in Chinese, with a matching recovery."""
    raw_lines = "\n".join(dict.fromkeys(
        e["line"] for e in entries if e.get("line")))[:800]
    best = None  # (priority, info)

    def consider(priority, message, code, target="", recovery=""):
        nonlocal best
        item = {
            "message": message,
            "code": code,
            "recovery": recovery or util.recovery_for(code),
            "target": target or "",
            "detail": raw_lines,
        }
        if best is None or priority < best[0]:
            best = (priority, item)

    for ent in entries:
        eno = ent["errno"]
        op = (ent["op"] or "").lower()
        path = ent["path"]
        # Testing has no output tree. Other operations can fail on input,
        # too; never advise changing the output folder for an input error.
        if _input_failure(operation, op):
            reason, key = _INPUT_ERRORS.get(eno, ("无法读取来源文件。", "engine_error"))
            consider(3, reason, key, path, _INPUT_RECOVERY)
            continue
        state = _path_state(path)
        name = os.path.basename(path.rstrip(os.sep)) or path
        # Archive has a regular file where the target already has a folder.
        if eno in (errno.ENOTEMPTY, errno.EEXIST) and "delete output folder" in op:
            if state in ("dir", "missing", ""):
                consider(1, f"无法解压「{name}」：目标位置已有同名文件夹，"
                            "但归档需要在这里写入普通文件。",
                         "type_conflict", path)
                continue
        if eno == errno.EISDIR and "open output file" in op:
            if state in ("dir", "missing", ""):
                consider(1, f"无法解压「{name}」：目标位置已有同名文件夹，"
                            "但归档需要在这里写入普通文件。",
                         "type_conflict", path)
                continue
        # Archive has a folder where the target already has a regular file.
        if eno in (errno.EEXIST, errno.ENOTDIR) and "create folder" in op:
            if state == "file":
                consider(1, f"无法创建文件夹「{name}」：目标位置已有同名文件，"
                            "解压需要在这里创建文件夹。",
                         "type_conflict", path)
                continue
        if eno == errno.ENOTDIR and ("open output file" in op or "create folder" in op):
            blocker = _blocking_file(path, dest)
            if blocker:
                bname = os.path.basename(blocker.rstrip(os.sep)) or blocker
                cause = "是普通文件，不能用作文件夹" if os.path.isfile(blocker) else "不是文件夹"
                consider(1, f"无法写入「{name}」：目标路径中的「{bname}」{cause}。",
                         "type_conflict", blocker)
                continue
        # Destination root is a regular file (or cannot be created).
        if eno == errno.EEXIST and ("create output directory" in op or not op):
            if path and state == "file":
                consider(0, util.DEST_TYPE_MESSAGE, "dest_type", path or dest)
                continue
            if dest and _path_state(dest) == "file":
                consider(0, util.DEST_TYPE_MESSAGE, "dest_type", dest)
                continue
            if dest and _path_state(dest) == "dir":
                if not os.access(dest, os.W_OK | os.X_OK):
                    consider(1, "没有写入权限：无法创建解压目录。",
                             "permission", dest)
                    continue
                consider(2, "无法创建输出目录：解压引擎无法在目标位置创建文件夹。",
                         "dest_uncreatable", dest)
                continue
        if eno in (errno.EACCES, errno.EPERM):
            if "create" in op:
                msg = "没有写入权限：无法创建解压目录。"
            elif "open output file" in op or "write" in op:
                msg = "没有写入权限：无法写入文件。"
            else:
                msg = "没有写入权限：无法写入目标位置。"
            consider(3, msg, "permission", path or dest)
        elif eno == errno.EROFS:
            msg = ("目标磁盘是只读的，无法创建解压目录。"
                   if "create" in op else "目标磁盘是只读的，无法写入文件。")
            consider(3, msg, "read_only", path or dest)
        elif eno == errno.ENOSPC:
            consider(3, "磁盘空间不足：无法继续写入文件。",
                     "no_space", path or dest)
        elif eno == errno.EDQUOT:
            consider(3, "磁盘配额已满，无法继续写入。", "quota", path or dest)
        elif eno == errno.ENOENT:
            consider(4, "目标路径已不存在：文件或文件夹可能已被移动或删除。",
                     "path_missing", path or dest)
        elif eno == errno.ENOTDIR:
            consider(4, "目标路径里有一段不是文件夹，无法写入文件。",
                     "not_dir", path or dest)
        elif eno == errno.EISDIR:
            consider(4, "目标是一个文件夹，不能当作文件写入。",
                     "is_dir", path or dest)
        elif eno == errno.ENAMETOOLONG:
            consider(5, "文件名或路径太长，超出了系统限制。",
                     "name_too_long", path or dest)
        elif eno in (errno.EMFILE, errno.ENFILE):
            consider(5, "打开的文件太多，请稍后再试。",
                     "too_many_files", path or dest)
        elif eno == errno.EEXIST:
            consider(5, "目标位置已存在同名项目，无法创建所需路径。",
                     "exists", path or dest)
        else:
            consider(9, "归档引擎报告了错误。", "engine_error", path or dest,
                     "请查看技术详情并确认相关文件和路径可用。")
    return best[1] if best else None


_HINT_CODES = {
    "密码不正确": "zip_password",
    "磁盘空间不足": "no_space",
    "没有访问权限": "permission",
    "目标文件已存在": "exists",
    "目标磁盘是只读的，不能写入": "read_only",
    "目标是一个文件夹，不能当作文件写入": "is_dir",
    "目标路径里有一段不是文件夹": "not_dir",
    "目标位置已存在同名项目": "exists",
    "目标路径已不存在": "path_missing",
}


def _raw_error_detail(log: str) -> str:
    lines = [l.strip() for l in (log or "").splitlines() if l.strip()]
    errs = [l for l in lines
            if l.startswith("ERROR") or l.startswith("WARNING")
            or l.startswith("System ERROR") or "Error" in l or "errno=" in l]
    return "\n".join(dict.fromkeys(errs or lines[-3:]))[:600]


def diagnose_error(log: str, code: int, cancelled: bool = False, *,
                   format: str = "", has_password: bool = False,
                   dest: str = "", operation: str = "") -> dict:
    """Return ``{message, code, recovery, target, detail}`` for a failed run.

    ``message`` is a concise Chinese cause for the main UI; ``detail`` keeps
    the raw engine lines for the collapsible diagnostics area.  Classification
    prefers structured ``errno=`` output and only falls back to a small set of
    literal engine messages, so an unknown failure is never blamed on a
    same-name conflict.
    """
    if cancelled:
        return {"message": "已取消", "code": "cancelled", "recovery": "",
                "target": dest or "", "detail": ""}
    if code != 0 and format == "zip" and has_password and "E_INVALIDARG" in (log or "").upper():
        return {"message": ZIP_PASSWORD_HINT, "code": "zip_password",
                "recovery": "", "target": "", "detail": ""}
    operation = operation or ("extract" if dest else "")
    # Piped 7zz progress may end with backspaces immediately before ERROR:.
    # Preserve record boundaries so details exclude scan paths and redraws.
    if "\x08" in (log or ""):
        log = _PROGRESS_SEP.sub("\n", log)
    entries = _errno_entries(log)
    if entries:
        found = _classify_errno(entries, dest, operation)
        if found:
            return found
    # Match the error kind, never a member name or the distinct encrypted
    # variant ("CRC Failed in encrypted file. Wrong password?").
    if code and re.search(r"^[ \t]*ERROR:[ \t]*(?:CRC Failed|Data Error)[ \t]*(?::|$)",
                          log or "", re.I | re.M):
        return {"message": "数据校验失败，压缩包可能已损坏或不完整。",
                "code": "archive_corrupt",
                "recovery": "请重新下载压缩包或向提供方索取完整副本。",
                "target": "", "detail": _raw_error_detail(log)}
    hint = _hint(log)
    if hint:
        hcode = _HINT_CODES.get(hint, "")
        if _input_failure(operation, log or ""):
            for message, source_code in _INPUT_ERRORS.values():
                if source_code == hcode:
                    return {"message": message, "code": hcode, "recovery": _INPUT_RECOVERY,
                            "target": "", "detail": _raw_error_detail(log)}
        return {"message": hint, "code": hcode,
                "recovery": util.recovery_for(hcode),
                "target": dest or "", "detail": _raw_error_detail(log)}
    lines = [l.strip() for l in (log or "").splitlines()
             if l.strip() and not l.strip().startswith("7-Zip")]
    errs = [l for l in lines if l.startswith("ERROR") or "Error" in l]
    if errs or (code == 2 and operation == "test"):
        message, recovery = {
            "extract": ("解压失败：解压引擎报告了错误。", util.recovery_for("engine_error")),
            "compress": ("压缩失败：归档引擎报告了错误。", "请查看技术详情并检查来源文件和保存位置。"),
            "test": ("校验失败：归档引擎报告了错误。", "请查看技术详情并确认压缩包可读取。"),
        }.get(operation, ("归档引擎报告了错误。", "请查看技术详情并确认相关文件和路径可用。"))
        return {"message": message, "code": "engine_error", "recovery": recovery,
                "target": dest or "", "detail": _raw_error_detail(log)}
    if code == 0:
        return {"message": "", "code": "", "recovery": "",
                "target": "", "detail": ""}
    if code == 1:
        return {"message": "完成，但存在警告（部分文件被跳过）",
                "code": "warning", "recovery": "", "target": "", "detail": ""}
    if code == 2:
        return {"message": "操作失败", "code": "task_failed",
                "recovery": util.recovery_for("task_failed"),
                "target": dest or "", "detail": ""}
    if code == 8:
        return {"message": "内存不足", "code": "no_memory",
                "recovery": "请关闭占用内存的程序后重试。",
                "target": "", "detail": ""}
    if code == 255:
        return {"message": "已取消", "code": "cancelled", "recovery": "",
                "target": "", "detail": ""}
    return {"message": f"操作失败（代码 {code}）", "code": "task_failed",
            "recovery": util.recovery_for("task_failed"),
            "target": dest or "", "detail": ""}


def describe_error(log: str, code: int, cancelled: bool = False, *,
                   format: str = "", has_password: bool = False) -> str:
    return diagnose_error(log, code, cancelled, format=format,
                          has_password=has_password)["message"]
