"""D15: isolate engine writes; never roll back by sweeping the visible tree."""
import hashlib
import os
import stat
import tempfile
from contextlib import contextmanager
from pathlib import Path


@contextmanager
def directory(name, parent=None, expected=None):
    fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent)
    try:
        if expected is not None and not os.path.samestat(expected, os.fstat(fd)):
            raise RuntimeError('目录已替换，停止提交')
        yield fd
    finally:
        os.close(fd)


def _matches_file(expected, actual, links):
    # Linking changes ctime, but not file size, mtime or mode.
    return (os.path.samestat(expected, actual) and actual.st_nlink == links
            and expected.st_size == actual.st_size
            and expected.st_mtime_ns == actual.st_mtime_ns
            and expected.st_mode == actual.st_mode)


def _digest(parent, name, info, links):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        before = os.fstat(fd)
        if not _matches_file(info, before, links):
            raise RuntimeError('文件身份变化')
        h = hashlib.sha256()
        remaining = info.st_size
        while remaining:
            chunk = os.read(fd, min(remaining, 1024 * 1024))
            if not chunk:
                raise RuntimeError('文件被截短')
            remaining -= len(chunk)
            h.update(chunk)
        after = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not _matches_file(info, after, links) or before.st_ctime_ns != after.st_ctime_ns:
            raise RuntimeError('读取时文件变化')
        return h.digest()
    finally:
        os.close(fd)


def _verify(target, entries):
    for name, info, children, digest in entries:
        if children is not None:
            with directory(name, target, info) as child:
                _verify(child, children)
        elif _digest(target, name, info, 2) != digest:
            raise RuntimeError('内容变化')


def _preflight(target, manifest, policy):
    """Reject known conflicts before any visible link; _install still owns race checks."""
    import errno
    from .engine import EngineError
    for name, (_, children, _) in manifest.items():
        try:
            existing = os.stat(name, dir_fd=target, follow_symlinks=False)
        except FileNotFoundError:
            continue
        if children is not None:
            try:
                with directory(name, target, existing) as child:
                    _preflight(child, children, policy)
            except NotADirectoryError as exc:
                if stat.S_ISDIR(existing.st_mode):
                    raise
                raise EngineError(
                    f'无法创建文件夹「{name}」：目标位置已有同名文件，解压需要在这里创建文件夹。',
                    code='type_conflict', target=name, detail=f'open directory: errno={exc.errno}') from exc
        elif policy not in ('skip', 'rename'):
            if stat.S_ISDIR(existing.st_mode):
                with directory(name, target, existing) as child:
                    with os.scandir(child) as entries:
                        nonempty = next(entries, None) is not None
                reason = f'ENOTEMPTY (errno={errno.ENOTEMPTY})' if nonempty else 'directory'
                raise EngineError(
                    f'无法解压「{name}」：目标位置已有同名文件夹，但归档需要在这里写入普通文件。',
                    code='type_conflict', target=name, detail=f'preflight classification only: {reason}')
            raise FileExistsError('目标冲突，未授权安全替换，保留现场')


class ExtractStage:
    def __init__(self, dest, fresh, *, selected_parent=None, selected_root=None):
        self.dest = Path(dest).absolute()
        self.fresh = fresh
        if not self.dest.name or self.dest.name == '..':
            raise ValueError('无效目标')
        if selected_root is not None:
            if fresh or selected_parent is not None:
                raise ValueError('无效解压位置')
            self.dest = self.dest.resolve(strict=True)
            if not self.dest.name:
                raise ValueError('无效解压位置')
        elif selected_parent is not None:
            # Resolve the selected root, never a child named by an archive.
            # All subsequent publication uses the canonical directory and
            # reopens it by identity, not through a mutable alias.
            self.dest = self.dest.parent.resolve(strict=True) / self.dest.name
        with directory(self.dest.parent) as parent:
            self.parent = os.fstat(parent)
            if selected_parent is not None and (self.parent.st_dev, self.parent.st_ino) != selected_parent:
                raise RuntimeError('解压位置变化，停止提交')
            if fresh:
                if os.path.lexists(self.dest):
                    raise FileExistsError(self.dest)
                self.original = None
            else:
                with directory(self.dest.name, parent) as target:
                    self.original = os.fstat(target)
                    if selected_root is not None and (self.original.st_dev, self.original.st_ino) != selected_root:
                        raise RuntimeError('解压位置变化，停止提交')
            # I01 only: never leave a staging tree inside the selected output
            # root (including when dest is an automatically named subfolder).
            from . import profile
            lab = profile.root()
            area = lab / 'cleanup-private'
            if area.resolve() != area:
                raise RuntimeError('暂存根不是普通目录')
            if area.resolve().is_relative_to(self.dest.resolve()):
                raise ValueError('暂存区与目标重叠')
            area.mkdir(mode=0o700, exist_ok=True)
            with directory(area) as private:
                info = os.fstat(private)
                self.area_identity = info
                if (info.st_uid != os.getuid() or info.st_mode & 0o077
                        or info.st_dev != self.parent.st_dev
                        or self.dest.resolve().is_relative_to(area)):
                    raise RuntimeError('需要同卷独立私有暂存区')
                self.path = Path(tempfile.mkdtemp(dir=area, prefix='extract-'))
                self.identity = os.stat(self.path.name, dir_fd=private, follow_symlinks=False)
        self.used = False
        self.linked = set()
        self.created_directory = False
        self.attempted = False
        self.written = self.skipped = 0

    def discard_unpublished(self):
        if self.used or self.attempted:
            raise RuntimeError('提交状态不明，保留现场')
        self.used = True
        with directory(self.path, expected=self.identity) as source:
            manifest = self._scan(source)
        self._finish(manifest)

    def _finish(self, manifest):
        # Only this new private stage, never a destination or a sibling.
        def walk(fd, tree, remove):
            if set(os.listdir(fd)) != set(tree):
                raise RuntimeError('暂存清单变化')
            for name, (expected, children, digest) in tree.items():
                if children is not None:
                    with directory(name, fd, expected) as child:
                        walk(child, children, remove)
                    if remove:
                        if not os.path.samestat(expected, os.stat(name, dir_fd=fd, follow_symlinks=False)):
                            raise RuntimeError('暂存目录变化')
                        os.rmdir(name, dir_fd=fd)
                else:
                    links = 2 if (expected.st_dev, expected.st_ino) in self.linked else 1
                    if _digest(fd, name, expected, links) != digest:
                        raise RuntimeError('暂存内容变化')
                    if remove:
                        os.unlink(name, dir_fd=fd)
        if self.path.parent.resolve() != self.path.parent or not self.path.name.startswith('extract-'):
            raise RuntimeError('暂存位置变化')
        with directory(self.path.parent, expected=self.area_identity) as area:
            with directory(self.path.name, area, self.identity) as source:
                walk(source, manifest, False)
                walk(source, manifest, True)
            if not os.path.samestat(self.identity, os.stat(self.path.name, dir_fd=area, follow_symlinks=False)):
                raise RuntimeError('暂存根变化')
            os.rmdir(self.path.name, dir_fd=area)

    def _check_claims(self, guard, target, path, tree, policy):
        # Dry-run even the names reached by rename-on-conflict. No visible
        # writes (including an earlier sibling) before the whole walk passes.
        occupied = set()
        for name, (_, children, _) in tree.items():
            stem, ext = os.path.splitext(name)
            for attempt in range(1000):
                candidate = name if not attempt else f'{stem}_{attempt}{ext}'
                existing = None
                if target is not None:
                    try:
                        existing = os.stat(candidate, dir_fd=target, follow_symlinks=False)
                    except FileNotFoundError:
                        pass
                st = os.fstat(target) if target is not None else None
                parent = (st.st_dev, st.st_ino) if st else None
                obj = (existing.st_dev, existing.st_ino) if existing else None
                guard.reject(guard.matches(path / candidate, parent, obj))
                if children is not None:
                    if existing is None:
                        self._check_claims(guard, None, path / name, children, policy)
                    elif stat.S_ISDIR(existing.st_mode):
                        with directory(name, target, existing) as child:
                            self._check_claims(guard, child, path / name, children, policy)
                    break
                if policy != 'rename' or (existing is None and candidate not in occupied):
                    occupied.add(candidate)
                    break

    def publish(self, policy, seal, *, guard):
        if self.used:
            raise RuntimeError('不能重复提交')
        self.used = True
        with directory(self.dest.parent, expected=self.parent) as parent, \
                directory(self.path, expected=self.identity) as source:
            manifest = self._scan(source)
            try:
                guard.reject(guard.directory(self.dest.parent))
                guard.require(self.dest.parent, parent, self.dest.name)
                if self.fresh:
                    self._check_claims(guard, None, self.dest, manifest, policy)
                else:
                    with directory(self.dest.name, parent, self.original) as target:
                        guard.reject(guard.directory(self.dest))
                        self._check_claims(guard, target, self.dest, manifest, policy)
                seal()
            except Exception:
                self._finish(manifest)
                raise
            if self.fresh:
                try:
                    os.mkdir(self.dest.name, mode=0o700, dir_fd=parent)
                except (PermissionError, FileExistsError):
                    # No visible entry was created by this job. Never remove
                    # the competing entry or discard evidence on ambiguous I/O.
                    self._finish(manifest)
                    raise
                self.created_directory = True
            with directory(self.dest.name, parent, self.original) as target:
                identity = os.fstat(target)
                try:
                    if not os.access('.', os.W_OK | os.X_OK, dir_fd=target):
                        import errno
                        raise PermissionError(errno.EACCES, os.strerror(errno.EACCES), str(self.dest))
                    if not self.fresh:
                        _preflight(target, manifest, policy)
                    installed = self._install(source, target, manifest, policy, guard, self.dest)
                except Exception:
                    if not self.attempted and not self.linked and not self.created_directory:
                        self._finish(manifest)
                    raise
                try:
                    _verify(target, installed)
                except (OSError, RuntimeError) as exc:
                    raise RuntimeError('提交结果不明，需人工核对') from exc
                if not os.path.samestat(identity, self.dest.lstat()):
                    raise RuntimeError('目标已变化，需人工核对')
        self._finish(manifest)
        self.published_directory = identity.st_dev, identity.st_ino
        return self.written, self.skipped

    def _scan(self, fd):
        result = {}
        for name in sorted(os.listdir(fd)):
            info = os.stat(name, dir_fd=fd, follow_symlinks=False)
            children = None
            if stat.S_ISDIR(info.st_mode):
                with directory(name, fd, info) as child:
                    children = self._scan(child)
            elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ValueError('暂存区含链接或特殊文件')
            digest = _digest(fd, name, info, 1) if children is None else None
            result[name] = info, children, digest
        return result

    def _install(self, source, target, manifest, policy, guard, path):
        published = []
        for name, (info, children, digest) in manifest.items():
            if children is not None:
                guard.require(path, target, name)
                try:
                    os.mkdir(name, mode=0o700, dir_fd=target)
                    self.created_directory = True
                except FileExistsError:
                    pass
                with directory(name, source, info) as src, directory(name, target) as dst:
                    child_identity = os.fstat(dst)
                    entries = self._install(src, dst, children, policy, guard, path / name)
                    published.append((name, child_identity, entries, None))
                continue
            stem, ext = os.path.splitext(name)
            for attempt in range(1000):
                candidate = name if not attempt else f'{stem}_{attempt}{ext}'
                current = os.stat(name, dir_fd=source, follow_symlinks=False)
                if not _matches_file(info, current, 1):
                    raise RuntimeError('暂存文件已变化')
                guard.require(path, target, candidate)
                try:
                    self.attempted = True
                    os.link(name, candidate, src_dir_fd=source, dst_dir_fd=target,
                            follow_symlinks=False)
                except FileExistsError:
                    self.attempted = False
                    if policy == 'skip':
                        self.skipped += 1
                        break
                    if policy == 'rename':
                        continue
                    conflict = os.stat(candidate, dir_fd=target, follow_symlinks=False)
                    if stat.S_ISDIR(conflict.st_mode):
                        from .engine import EngineError
                        raise EngineError('无法写入文件：目标位置已有同名文件夹。',
                                          code='type_conflict', target=candidate)
                    raise FileExistsError('目标冲突，未授权安全替换，保留现场')
                installed = os.stat(candidate, dir_fd=target, follow_symlinks=False)
                if not _matches_file(info, installed, 2):
                    raise RuntimeError('提交结果不明，需人工核对')
                published.append((candidate, installed, None, digest))
                self.linked.add((info.st_dev, info.st_ino))
                self.written += 1
                break
            else:
                raise FileExistsError('没有可用的新名称')
        return published
