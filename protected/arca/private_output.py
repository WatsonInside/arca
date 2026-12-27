"""New archives: encode privately; install without replacing any directory entry."""
import os
import re
import stat
import secrets
from pathlib import Path

from .output_family import public_names


def _rename_set(fd, source, dest):
    """One Darwin namespace operation. Never fall back to replace or a copy."""
    import ctypes
    import sys
    if sys.platform != 'darwin':
        raise OSError('此系统不支持安全安装分卷目录')
    fn = ctypes.CDLL(None, use_errno=True).renameatx_np
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    if fn(fd, os.fsencode(source), fd, os.fsencode(dest), 0x04):  # RENAME_EXCL
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def locations(split):
    # Non-authoritative names only. Commit with admission, before mkdir or clone.
    alphabet = 'abcdefghijklmnopqrstuvwxyz0123456789_'
    stage = '.arca-new-' + ''.join(secrets.choice(alphabet) for _ in range(8))
    return (stage, '.arca-preserved-' + secrets.token_hex(16)) if split else (stage,)


def valid_locations(names):
    return (type(names) is list and len(names) in (1, 2) and all(type(n) is str for n in names)
            and re.fullmatch(r'\.arca-new-[a-z0-9_]{8}', names[0])
            and (len(names) == 1 or re.fullmatch(r'\.arca-preserved-[0-9a-f]{32}', names[1])))


class Stage:
    def __init__(self, target, inputs, split, names):
        if not valid_locations(names) or len(names) != 1 + int(split):
            raise ValueError('暂存位置不一致')
        self.names = names
        self.created = False
        self.target = Path(target).absolute()
        self.split = split
        self.destination = self.target.with_name(self.target.name + '.parts') if split else self.target
        self.plan = None
        self.preservation = None
        self.flat = None
        self.parity = None
        self.cleanup = {self.target.name}
        parent = self.target.parent.resolve(strict=True)
        self.parent_identity = parent.stat()
        if any(Path(i).is_dir() and parent.is_relative_to(Path(i).resolve()) for i in inputs):
            raise ValueError('输出目录不能位于输入目录内')
        # Never recursively discard an incomplete or unidentified set.
        self.retain = split

    def __enter__(self):
        self.root = self.target.parent / self.names[0]
        fd = os.open(self.target.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not os.path.samestat(self.parent_identity, os.fstat(fd)):
                raise RuntimeError('暂存父目录已变化')
            os.mkdir(self.root.name, 0o700, dir_fd=fd)
            self.created = True
            self.identity = os.stat(self.root.name, dir_fd=fd, follow_symlinks=False)
            if not stat.S_ISDIR(self.identity.st_mode) or self.identity.st_uid != os.getuid() or stat.S_IMODE(self.identity.st_mode) != 0o700:
                raise RuntimeError('暂存目录权限不符')
            self.check()
        finally:
            os.close(fd)
        self.path = str(self.root / self.target.name)
        return self

    def check(self):
        if not os.path.samestat(self.identity, self.root.lstat()):
            raise RuntimeError('暂存目录已变化，保留现场')

    @staticmethod
    def stamp(p):
        from . import archtxn
        dev, ino, size, mtime, digest = archtxn.identity(p)
        if not size:
            raise ValueError('空归档、分卷或恢复记录')
        return [dev, ino, size, mtime, digest.hex()]

    def _parity(self, sources, dest, members, engine, opts, cancel):
        from . import par2, util
        paths = list(map(str, sources))
        percent = opts.get('par2Percent', 0)
        if percent:
            if sources[0].name.startswith('-'):
                raise ValueError('不支持此恢复文件名')
            rec = par2.create(engine.par2, paths, percent, single=opts.get('par2Single', False), cancel=cancel)
            made = rec['made']
            if (len(set(made)) != len(made) or len(made) < 2 or made[0] != paths[0]+'.par2'
                    or any(not re.fullmatch(re.escape(paths[0])+r'\.vol[0-9]+\+[0-9]+\.par2', p) for p in made[1:])):
                raise ValueError('恢复记录清单错误')
            members.update({Path(p).name: self.stamp(p) for p in made})
            report = par2.verify(engine.par2, made[0], cancel=cancel)
            if report['code'] or not report['ok'] or report['damagedCount'] or report['missingCount']:
                raise ValueError('恢复记录校验失败，未安装')
            installed = [str(dest / Path(p).name) for p in made]
            self.parity = dict(index=installed[0], made=installed, files=len(made), bytes=rec['bytes'],
                               sizeText=util.human_size(rec['bytes']), percent=percent, single=bool(opts.get('par2Single')))

    def _install_set(self, sources, seal, engine, opts, cancel):
        from . import receipt
        dest = self.destination
        members = {p.name: self.stamp(p) for p in sources}
        command = [engine.zz, 't', '-bso0', '-bsp0', '-bse0']
        if opts.get('password'):
            command.append('-p' + opts['password'])
        if engine.run(command + ['--', str(sources[0])], cancel=cancel)[0]:
            raise ValueError('分卷校验失败，未安装')
        self._parity(sources, dest, members, engine, opts, cancel)

        def match(folder):
            if (not os.path.samestat(self.identity, folder.lstat()) or set(os.listdir(folder)) != members.keys()
                    or any(self.stamp(folder / name) != expected for name, expected in members.items())):
                raise RuntimeError('分卷目录已变化，保留现场')

        match(self.root)
        if public_names(self.target):
            raise FileExistsError('同名归档或分卷已出现，保留暂存现场')
        for name in members:
            with os.fdopen(os.open(self.root / name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
                os.fsync(f.fileno())
        receipt.flush(self.root)
        fd = os.open(dest.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if not os.path.samestat(self.parent_identity, os.fstat(fd)):
                raise RuntimeError('分卷父目录已变化')
            os.fsync(fd)
            # This inventory is persisted with the pending ticket, not inside
            # the delivered folder. It never grants authority to replay.
            self.plan = dict(version=1, parent=receipt.identity(dest.parent),
                             directory=receipt.identity(self.root), members=members)
            from . import volume_delivery
            self.preservation = volume_delivery.preserve(fd, self.root, dest, self.plan, self.names[1])
            seal()
            self.check()
            _rename_set(fd, self.root.name, dest.name)
            os.fsync(fd)
            match(dest)
        finally:
            os.close(fd)
        return [str(dest / p.name) for p in sources]

    def evidence(self):
        if self.split:
            return dict(volumeSet=self.plan, preservation=self.preservation)
        return dict(flatPlan=self.flat[0], flatReceipt=self.flat[1])

    def verify_install(self):
        if not self.split:
            return self.verify_flat()
        from . import volume_delivery
        if not volume_delivery.check(self.destination, self.plan, self.preservation):
            raise RuntimeError('分卷公共目录已变化，保留现场')

    def publish(self, seal, *, engine=None, opts=None, cancel=None):
        self.check()
        self.retain = True
        opts = opts or {}
        names = {p.name for p in self.root.iterdir()}
        expected = ([self.target.name + f'.{i:03d}' for i in range(1, len(names)+1)]
                    if self.split else [self.target.name])
        if self.split and opts.get('format') == 'rar':
            # WinRAR numbers part1, part01, ... according to the set size.
            first = re.escape(self.target.stem) + r'\.part(0*1)\.rar'
            widths = [len(m[1]) for name in names if (m := re.fullmatch(first, name))]
            if len(widths) != 1:
                raise ValueError('RAR 分卷首卷不可识别')
            expected = [f'{self.target.stem}.part{i:0{widths[0]}d}.rar' for i in range(1, len(names)+1)]
        if not names or set(expected) != names:
            raise ValueError('暂存输出不完整')
        sources = [self.root / n for n in expected]
        for src in sources:
            info = src.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not info.st_size:
                raise ValueError('暂存输出无效')
        if self.split:
            return self._install_set(sources, seal, engine, opts, cancel)
        from . import receipt
        parent = self.target.parent
        members = {sources[0].name: self.stamp(sources[0])}
        if opts.get('format') == 'tar.zst':
            check = [engine.zstd, '-t', '-q', self.path]
        else:
            check = [engine.zz, 't', '-bso0', '-bsp0', '-bse0']
            if opts.get('password'):
                check.append('-p' + opts['password'])
            check.extend(['--', self.path])
        if engine.run(check, cancel=cancel)[0]:
            raise ValueError('新归档回读校验失败，未安装')
        self._parity(sources, parent, members, engine, opts, cancel)
        if set(os.listdir(self.root)) != members.keys() or any(
                self.stamp(self.root / name) != stamp for name, stamp in members.items()):
            raise RuntimeError('归档或恢复记录已变化，保留现场')
        if any(os.path.lexists(parent / name) for name in members) or public_names(self.target):
            raise FileExistsError('目标已存在，保留暂存现场')
        # Flat compatibility layout is NOT a group rename. Claim the archive
        # first and the parity index last. On any late conflict keep the
        # prepared receipt and durable pending ticket; never unlink a peer.
        order = [self.target.name]
        if self.parity:
            order.extend(Path(p).name for p in reversed(self.parity['made']))
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        fd = os.open(parent, flags)
        try:
            if not os.path.samestat(self.parent_identity, os.fstat(fd)):
                raise RuntimeError('输出父目录已变化')
            src = os.open(self.root.name, flags, dir_fd=fd)
            try:
                if not os.path.samestat(self.identity, os.fstat(src)):
                    raise RuntimeError('暂存目录已变化')
                self.flat = receipt.prepare(self.root, [self.root / name for name in order], members, src)
                seal()
                for name in order:
                    os.link(name, name, src_dir_fd=src, dst_dir_fd=fd, follow_symlinks=False)
                os.fsync(fd)
                if receipt.inspect_stage(self.root) != 'linked':
                    raise RuntimeError('输出安装结果待核对')
            finally:
                os.close(src)
        finally:
            os.close(fd)
        self.cleanup = {*order, receipt.MARK, *(name for name, _ in self.flat[0][4])}
        # The job, not the encoder context, now owns the independent copies.
        # A lost storage acknowledgement MUST NOT run cleanup.
        return [str(self.target)]

    def verify_flat(self):
        from . import archtxn, receipt
        doc, manifest = self.flat
        _, parent, own, rows, copies = doc
        if (receipt.identity(self.root) != own or set(os.listdir(self.root)) != self.cleanup
                or receipt.identity(self.target.parent) != parent
                or receipt.fingerprint(self.root / receipt.MARK) != manifest
                or public_names(self.target) != {n for n, _ in rows}
                or any((self.root / name).lstat().st_nlink != 2 for name, _ in rows)
                or receipt.inspect_stage(self.root) != 'linked'):
            raise archtxn.RecoveryHold('安装期间输出已变化，保留原件与保全副本。')

    def detach_public_links(self):
        from . import receipt
        self.verify_flat()
        fd = os.open(self.root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            if not os.path.samestat(self.identity, os.fstat(fd)):
                raise RuntimeError('暂存目录身份不符')
            self._finish_flat(fd, set(os.listdir(fd)))
        finally:
            os.close(fd)
        receipt.flush(self.target.parent)

    def _finish_flat(self, fd, names):
        from . import archtxn, receipt
        doc, manifest = self.flat
        _, parent, own, rows, copies = doc
        if names != self.cleanup:
            raise archtxn.RecoveryHold('保全目录已变化。')
        # Retire public aliases first; never delete the last independent copy
        # just because a matching public name existed during publication.
        for name, stamp in rows:
            if (self.root / name).lstat().st_nlink != 2 or receipt.fingerprint(self.root / name) != stamp:
                raise archtxn.RecoveryHold('暂存链接已变化，保留保全副本。')
            os.unlink(name, dir_fd=fd)
        os.fsync(fd)
        if (receipt.identity(self.target.parent) != parent or receipt.identity(self.root) != own
                or public_names(self.target) != {n for n, _ in rows}
                or any(receipt.fingerprint(self.target.parent / n) != stamp
                       or (self.target.parent / n).lstat().st_nlink != 1 for n, stamp in rows)
                or any(receipt.fingerprint(self.root / n) != stamp for n, stamp in copies)
                or receipt.fingerprint(self.root / receipt.MARK) != manifest):
            raise archtxn.RecoveryHold('输出或保全副本不符，禁止自动重试。')
        # No release point: the manifest and the independent copies remain
        # even after explicit handoff. The user, not this worker, owns disposal.
        os.fsync(fd)

    def __exit__(self, kind, *_):
        if self.retain or self.flat is not None:
            return
        self._cleanup()

    def _cleanup(self):
        self.check()
        fd = os.open(self.root, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        try:
            if not os.path.samestat(self.identity, os.fstat(fd)):
                raise RuntimeError('暂存目录身份不符')
            names = set(os.listdir(fd))
            if self.flat is not None or not names <= self.cleanup:
                raise RuntimeError('暂存目录含未识别文件，保留现场')
            else:
                for name in names:
                    os.unlink(name, dir_fd=fd)
        finally:
            os.close(fd)
        self.check()
        self.root.rmdir()
        self.created = False
