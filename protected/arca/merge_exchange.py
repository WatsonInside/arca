"""I01: confirmed replacement of existing regular files only, within a fresh output lease.

Darwin swaps are atomic per pair, NOT for a set. Keep the original in the private
stage until every pair has been checked and synced. A crash never replays a path.
"""
import ctypes
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
from contextlib import ExitStack
from dataclasses import dataclass

from . import archtxn, profile, txn_receipts
from .extract_stage import directory, _digest


def _stamp(fd, name):
    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1 or st.st_uid != os.getuid():
        raise ValueError('只允许替换独立普通文件')
    return st.st_dev, st.st_ino, st.st_mode, st.st_size, st.st_mtime_ns, _digest(fd, name, st, 1)


def _swap(src, dst, name):
    if sys.platform != 'darwin':
        raise ValueError('系统不支持安全交换')
    fn = ctypes.CDLL(None, use_errno=True).renameatx_np
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    raw = os.fsencode(name)
    if fn(src, raw, dst, raw, 0x02):  # Darwin RENAME_SWAP, no overwrite fallback
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def _id(fd):
    s = os.fstat(fd)
    return s.st_dev, s.st_ino


def _scope(output, dest, archive):
    if type(output) is not profile.PrivateOutput or not output.permits(output.path/'check'):
        raise ValueError('需要受保护工作区的独立输出目录')
    for path in (dest, archive):
        if (path.resolve(strict=True) != path or not path.is_relative_to(output.path)
                or path == output.path or '..' in path.parts):
            raise ValueError('不在独立目录内')
    if archive.is_relative_to(dest) or archive.suffix.lower() not in ('.7z','.zip'):
        raise ValueError('请另存到新目录')


@dataclass(frozen=True)
class Plan:
    output: object
    dest: Path
    archive: Path
    source: tuple
    request: bytes
    folders: dict
    files: dict

    def verify(self):
        _scope(self.output, self.dest, self.archive)
        if archtxn.identity(self.archive) != self.source:
            raise ValueError('归档已变化')
        with ExitStack() as stack:
            targets = _parents(stack, self.dest, self.folders)
            for p, old in self.files.items():
                if _stamp(targets[p.parent], p.name) != old:
                    raise ValueError('替换目标已变化')


def _parents(stack, root, folders):
    opened = {}
    for p, expected in folders.items():
        fd = stack.enter_context(directory(root) if p == Path('.') else directory(p.name, opened[p.parent]))
        if expected is not None and _id(fd) != expected:
            raise ValueError('目录已换位')
        opened[p] = fd
    return opened


def preview(output, dest, archive, body, engine, password, saved):
    dest, archive = Path(dest), Path(archive)
    _scope(output, dest, archive)
    source = archtxn.identity(archive)
    if engine.parts(str(archive)):
        raise ValueError('分卷不支持合并替换')
    engine.precheck_extract(str(archive), password, saved=saved)
    rows = engine.list_entries(str(archive), password, saved=saved)
    if not 1 <= len(rows) <= 128:
        raise ValueError('请使用新目录')
    files, folders = {}, {Path('.'):None}
    for row in rows:
        # zipfix preserves the explicit ZIP directory marker; 7zz may omit it.
        # Strip only that one marker. Repeated separators still fail round-trip.
        name = row['path'].removesuffix('/') if row['isDir'] else row['path']
        p = Path(name)
        if (not p.name or p.is_absolute() or '..' in p.parts or str(p) != name
                or len(p.parts) > 8 or any(not c.isprintable() or c in ':\\' for c in name)):
            raise ValueError('名称不明确')
        for parent in reversed(p.parents):
            folders[parent] = None
        if row['isDir']:
            folders[p] = None
        elif p in files:
            raise ValueError('重复文件名')
        else:
            files[p] = None
    if not files or len(folders) > 64:
        raise ValueError('超出合并范围')
    with ExitStack() as stack:
        targets = _parents(stack, dest, folders)
        for p, fd in targets.items():
            if p.name and p.name not in os.listdir(targets[p.parent]):
                raise ValueError('目录名称不一致')
            folders[p] = _id(fd)
        for p in files:
            if p.name not in os.listdir(targets[p.parent]):
                raise ValueError('目标名称不一致')
            files[p] = _stamp(targets[p.parent], p.name)
    if len(set(files.values())) != len(files) or len(set(folders.values())) != len(folders):
        raise ValueError('目标别名冲突')
    request = hashlib.sha256(json.dumps(body, sort_keys=True, allow_nan=False).encode()).digest()
    plan = Plan(output, dest, archive, source, request, folders, files)
    plan.verify()
    return plan


def _receipt(stage, plan, new, src):
    # For offline comparison only. Never store the password-bound request digest,
    # plaintext archive member names or an instruction to replay a filesystem op.
    def key(p):
        return hashlib.sha256(os.fsencode(p)).hexdigest()
    def pack(stamp):
        return [*stamp[:-1], stamp[-1].hex()]
    return dict(phase='switching', stage=stage.path.name, source=pack(plan.source),
                folders={key(p):[plan.folders[p],_id(src[p])] for p in plan.folders},
                pairs={key(p):[pack(plan.files[p]),pack(new[p])] for p in plan.files})


def _preserve(stage, plan, src):
    # No cleanup of originals. Move the entire tree outside the staging area,
    # without replacing any prior evidence. Both names derive from the ticket.
    from .layout import private
    home = plan.output.path.parent
    if home != Path.home() or home.parent != profile.root() or stage.path.parent != profile.root()/'cleanup-private':
        raise ValueError('无法核实保全位置')
    saved = home/('merge-vault-' + stage.path.name)
    with directory(home, expected=private(home)) as owner, directory(stage.path.parent, expected=stage.area_identity) as area:
        def verify(parent, name):
            with directory(name, parent, stage.identity) as tree:
                if _id(tree) != _id(src[Path('.')]):
                    raise RuntimeError('保全目录变化')
            for p, fd in src.items():
                if p.name:
                    with directory(p.name, src[p.parent], os.fstat(fd)):
                        pass
                if set(os.listdir(fd)) != {q.name for q in (*plan.files,*plan.folders) if q.name and q.parent == p}:
                    raise RuntimeError('保全清单变化')
            for p, stamp in plan.files.items():
                if _stamp(src[p.parent],p.name) != stamp:
                    raise RuntimeError('保全文件变化')
        verify(area, stage.path.name)
        txn_receipts.rename(area, stage.path.name, owner, saved.name, txn_receipts.EXCL)
        os.fsync(owner)
        os.fsync(area)
        verify(owner, saved.name)
        if not os.path.samestat(private(home), os.fstat(owner)) or not os.path.samestat(private(saved), stage.identity):
            raise RuntimeError('保全位置变化')
    return saved.name


def publish(stage, plan, seal, confirm_commit):
    if type(plan) is not Plan or stage.fresh or stage.used or plan.dest != stage.dest:
        raise ValueError('无效合并授权')
    stage.used = True
    with ExitStack() as stack:
        src = _parents(stack, stage.path, {p:None for p in plan.folders})
        root = src[Path('.')]
        if not os.path.samestat(stage.identity, os.fstat(root)):
            raise ValueError('暂存已变化')
        manifest = stage._scan(root)
        try:
            plan.verify()
            dst = _parents(stack, plan.dest, plan.folders)
            if not os.path.samestat(stage.original, os.fstat(dst[Path('.')])):
                raise ValueError('原目录变化')
            for p, fd in src.items():
                expected = {q.name for q in (*plan.files, *plan.folders) if q.name and q.parent == p}
                if set(os.listdir(fd)) != expected:
                    raise ValueError('暂存结果与确认范围不符')
            new = {p:_stamp(src[p.parent],p.name) for p in plan.files}
            for p in new:
                with os.fdopen(os.open(p.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=src[p.parent]), 'rb') as f:
                    os.fsync(f.fileno())
            for fd in reversed(list(src.values())):
                os.fsync(fd)
            with directory(stage.path.parent, expected=stage.area_identity) as area:
                os.fsync(area)
            seal(_receipt(stage, plan, new, src))
        except Exception:
            stage._finish(manifest)
            raise

        def check(p, switched):
            a,b = (plan.files[p],new[p]) if switched else (new[p],plan.files[p])
            if _stamp(src[p.parent],p.name) != a or _stamp(dst[p.parent],p.name) != b:
                raise RuntimeError('交换对象变化')

        def confirm(switched):
            for p in plan.files:
                check(p,switched)
            for fd in (*src.values(), *dst.values()):
                os.fsync(fd)
            _scope(plan.output, plan.dest, plan.archive)
            with ExitStack() as again:
                _parents(again,plan.dest,plan.folders)

        done = []
        try:
            for p in plan.files:
                check(p,False)
                _swap(src[p.parent],dst[p.parent],p.name)
                done.append(p)
                check(p,True)
            confirm(True)
        except Exception as exc:
            try:
                for p in reversed(done):
                    check(p,True)
                    _swap(src[p.parent],dst[p.parent],p.name)
                confirm(False)
                stage._finish(manifest)
            except Exception as failed:
                raise archtxn.RecoveryHold('合并回退未确认，保留暂存与目标') from failed
            raise RuntimeError('合并失败，原文件已核对') from exc
        try:
            # UNKNOWN is not permission to undo a possibly committed exchange.
            confirm_commit()
            confirm(True)
            stage.preserved = _preserve(stage, plan, src)
            confirm(True)
        except Exception as exc:
            raise archtxn.RecoveryHold('合并保全未确认，请保留目标、暂存和保全目录') from exc
    return len(done), 0
