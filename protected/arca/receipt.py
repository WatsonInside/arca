import hashlib
import json
import os
import re
import stat
from pathlib import Path

MARK = '.install.json'


def validate_plan(doc):
    """Cross-check the exact manifest bytes without resolving any stored path."""
    from .job_state import Frozen

    def require(ok):
        if not ok:
            raise Frozen('保全清单与安装票据不一致')

    def numbers(values, count):
        return len(values) == count and all(type(x) is int and x >= 0 for x in values)

    try:
        item = doc['item']
        target, = item['outputs']
        name = Path(target).name
        require(Path(target).is_absolute() and name not in ('', '.', '..', MARK)
                and re.fullmatch(r'\.arca-new-[a-z0-9_]{8}', item['stage']))
        raw = json.dumps(doc['flatPlan']).encode('ascii')
        manifest = doc['flatReceipt']
        require(len(raw) <= 8388608 and numbers(manifest[:2], 2)
                and type(manifest[2]) is int and manifest[2:] == [len(raw), hashlib.sha256(raw).hexdigest()])
        version, parent, own, rows, copies = doc['flatPlan']
        require(type(version) is int and version == 2 and numbers(parent, 2) and numbers(own, 2)
                and parent[0] == own[0] == manifest[0] and parent != own
                and (len(rows) == 1 or len(rows) >= 3) and rows[0][0] == name)
        seen = {parent[1], own[1], manifest[1]}
        require(len(seen) == 3 and len({n for n, _ in rows}) == len(rows))
        for i, ((member, stamp), (alias, backup)) in enumerate(zip(rows, copies, strict=True)):
            if i:
                require(member == name + '.par2' if i == len(rows) - 1 else
                        re.fullmatch(re.escape(name) + r'\.vol[0-9]+\+[0-9]+\.par2', member))
            require(alias == f'.preserved-{i}' and stamp[2:] == backup[2:])
            for value in (stamp, backup):
                require(len(value) == 4 and numbers(value[:3], 3) and value[2] > 0
                        and value[0] == parent[0] and value[1] not in seen
                        and re.fullmatch('[a-f0-9]{64}', value[3]))
                seen.add(value[1])
    except (TypeError, ValueError, KeyError, IndexError, RecursionError) as exc:
        raise Frozen('保全清单不可解析') from exc


def fingerprint(p, sync=False):
    with os.fdopen(os.open(p, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
        st = os.fstat(f.fileno())
        if not stat.S_ISREG(st.st_mode):
            raise ValueError('not regular')
        if sync:
            os.fsync(f.fileno())
        digest = hashlib.file_digest(f, 'sha256').hexdigest()
        def key(s):
            return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_nlink
        if key(st) != key(os.fstat(f.fileno())) or key(st) != key(os.lstat(p)):
            raise ValueError('安装文件读取期间已变化')
        return [st.st_dev, st.st_ino, st.st_size, digest]


def identity(p):
    st = p.lstat()
    if not stat.S_ISDIR(st.st_mode):
        raise ValueError('not directory')
    return [st.st_dev, st.st_ino]


def flush(p):
    fd = os.open(p, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def reserve(fd, name, copy, *, destination=None):
    # Public hard links share writes with their source. A clone does not.
    import ctypes
    import sys
    if sys.platform != 'darwin':
        raise OSError('需要支持写时复制的输出卷')
    fn = ctypes.CDLL(None, use_errno=True).clonefileat
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    if fn(fd, os.fsencode(name), fd if destination is None else destination, os.fsencode(copy), 1):  # CLONE_NOFOLLOW
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def prepare(root, sources, expected, fd):
    rows, copies = [], []
    for i, p in enumerate(sources):
        stamp = fingerprint(p, True)
        original = expected[p.name]
        if stamp != [*original[:3], original[4]] or p.lstat().st_nlink != 1:
            raise ValueError('暂存输出不再符合编码清单')
        name = f'.preserved-{i}'
        reserve(fd, p.name, name)
        backup = fingerprint(root / name, True)
        if (backup[0] != stamp[0] or backup[1] == stamp[1] or backup[2:] != stamp[2:]
                or (root / name).lstat().st_nlink != 1):
            raise ValueError('暂存保全副本不一致')
        rows.append([p.name, stamp])
        copies.append([name, backup])
    doc = [2, identity(root.parent), identity(root), rows, copies]
    with (root / MARK).open('x') as f:
        json.dump(doc, f)
        f.flush()
        os.fsync(f.fileno())
    flush(root)
    flush(root.parent)
    return doc, fingerprint(root / MARK)


def inspect_stage(root):
    # Only classify. Never trust an on-disk manifest to authorize repair.
    try:
        rid = identity(root)
        with os.fdopen(os.open(root / MARK, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), 'rb') as f:
            if not stat.S_ISREG(os.fstat(f.fileno()).st_mode):
                return 'invalid'
            raw = f.read(8388609)
            if len(raw) > 8388608:
                return 'invalid'
            version, parent, own, rows, *extra = json.loads(raw)
        if type(version) is not int or version not in (1, 2) or parent != identity(root.parent) or own != rid or not rows:
            return 'invalid'
        names = [name for name, _ in rows]
        if any(not isinstance(n, str) or n in ('', '.', '..', MARK) or '/' in n for n in names):
            return 'invalid'
        if len(extra) != version - 1:
            return 'invalid'
        if version == 2:
            for i, ((name, stamp), (_, linked)) in enumerate(zip(extra[0], rows, strict=True)):
                if (name != f'.preserved-{i}' or fingerprint(root / name) != stamp
                        or (root / name).lstat().st_nlink != 1 or stamp[0] != linked[0]
                        or stamp[1] == linked[1] or stamp[2:] != linked[2:]):
                    return 'invalid'
                names.append(name)
        if len(set(names)) != len(names) or set(os.listdir(root)) - {MARK, *names}:
            return 'invalid'
        installed = 0
        for name, expected in reversed(rows):
            src, dst = root / name, root.parent / name
            if fingerprint(src) != expected:
                return 'changed'
            try:
                dst.lstat()
            except FileNotFoundError:
                continue
            if fingerprint(dst) != expected:
                return 'conflict'
            installed += 1
        return 'linked' if installed == len(rows) else 'partial' if installed else 'prepared'
    except (ValueError, TypeError, OSError, RecursionError, IndexError, KeyError):
        return 'invalid'
