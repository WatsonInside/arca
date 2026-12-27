"""Keep an independently readable named set outside the public rename."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from . import receipt
from .job_state import Frozen, Refused
from .output_family import public_names


def _manifest(target, plan, backup):
    data = dict(target=target.name, volumeSet=plan,
                preservation={k:v for k,v in backup.items() if k != 'receipt'})
    raw = json.dumps(data, sort_keys=True, allow_nan=False).encode('ascii')
    if len(raw) > 8388608:
        raise ValueError('分卷保全清单过大')
    return raw


def _names(base, members):
    parts = {n for n in members if not n.endswith('.par2')}
    if not parts:
        return False
    if base.endswith('.rar'):
        widths = [len(m[1]) for n in parts if (m := re.fullmatch(re.escape(base[:-4])+r'\.part(0*1)\.rar', n))]
        if len(widths) != 1:
            return False
        expected = [f'{base[:-4]}.part{i:0{widths[0]}d}.rar' for i in range(1,len(parts)+1)]
    else:
        expected = [f'{base}.{i:03d}' for i in range(1,len(parts)+1)]
    parity = set(members) - parts
    index = expected[0]+'.par2'
    return set(expected) == parts and (not parity or (
        len(parity) >= 2 and index in parity and all(
            re.fullmatch(re.escape(expected[0])+r'\.vol[0-9]+\+[0-9]+\.par2', n)
            for n in parity - {index})))


def validate_plan(doc):
    """Validate stored names and disjoint identities without following a path."""
    try:
        item = doc['item']
        target, = item['outputs']
        if not re.fullmatch(r'\.arca-new-[a-z0-9_]{8}', item['stage']):
            raise Frozen('分卷暂存目录不一致')
        validate_manifest(target, doc['volumeSet'], doc['preservation'])
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError) as exc:
        raise Frozen('无法解析分卷保全票据') from exc


def validate_manifest(target, plan, backup):
    """The preserved set has a standalone manifest, not a staging ticket."""
    def require(ok):
        if not ok:
            raise Frozen('分卷保全票据不一致')

    try:
        path = Path(target)
        require(path.is_absolute() and str(path)==target and '..' not in path.parts and '\x00' not in target
                and path.name.endswith('.parts') and len(path.name)>6)
        require(set(plan)=={'version','parent','directory','members'} and type(plan['version']) is int
                and plan['version']==1 and set(backup)=={'folder','directory','copies','receipt'}
                and re.fullmatch(r'\.arca-preserved-[0-9a-f]{32}',backup['folder']))
        members, copies = plan['members'], backup['copies']
        require(type(members) is dict and type(copies) is dict and members.keys()==copies.keys()
                and _names(path.name[:-6],members))
        seen = set()

        def identity(stamp, size):
            require(type(stamp) is list and len(stamp)==size and all(type(n) is int and n>=0
                    for n in (stamp if size==2 else stamp[:-1])) and stamp[0]==plan['parent'][0]
                    and stamp[1] not in seen)
            seen.add(stamp[1])
            if size>2:
                require(stamp[2]>0 and re.fullmatch('[0-9a-f]{64}',stamp[-1]))

        for directory in (plan['parent'],plan['directory'],backup['directory']):
            identity(directory,2)
        for name, stamp in members.items():
            identity(stamp,5)
            identity(copies[name],4)
            require(copies[name][2:]==[stamp[2],stamp[4]])
        identity(backup['receipt'],4)
        raw = _manifest(path,plan,backup)
        require(backup['receipt'][2:]==[len(raw),hashlib.sha256(raw).hexdigest()])
    except (ValueError, TypeError, KeyError, IndexError, AttributeError, RecursionError) as exc:
        raise Frozen('无法解析分卷保全票据') from exc


@contextmanager
def _folder(parent, name, expected=None):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_DIRECTORY, dir_fd=parent)
    try:
        st = os.fstat(fd)
        if ((expected is not None and [st.st_dev,st.st_ino] != expected)
                or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) != 0o700):
            raise Refused('分卷目录身份或权限已变化')
        yield fd
    finally:
        os.close(fd)


def preserve(parent, root, target, plan, name):
    if not re.fullmatch(r'\.arca-preserved-[0-9a-f]{32}', name):
        raise Refused('分卷保全位置不一致')
    directory = target.parent / name
    copies = {}
    with _folder(parent, root.name, plan['directory']) as source:
        os.mkdir(name, 0o700, dir_fd=parent)
        with _folder(parent, name) as dest:
            st = os.fstat(dest)
            backup = dict(folder=name,directory=[st.st_dev,st.st_ino],copies=copies)
            for member, expected in plan['members'].items():
                receipt.reserve(source, member, member, destination=dest)
                stamp = receipt.fingerprint(directory/member, sync=True)
                if stamp[2:] != [expected[2],expected[4]] or (directory/member).lstat().st_nlink != 1:
                    raise Refused('分卷保全副本与编码结果不一致')
                copies[member] = stamp
            raw = _manifest(target,plan,backup)
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(receipt.MARK,flags,0o600,dir_fd=dest),'wb') as f:
                f.write(raw)
                f.flush()
                os.fsync(f.fileno())
            backup['receipt'] = receipt.fingerprint(directory/receipt.MARK)
            os.fsync(dest)
            os.fsync(parent)
            if set(os.listdir(dest)) != {receipt.MARK,*copies} or receipt.identity(directory)!=backup['directory']:
                raise Refused('分卷保全目录已变化')
    return backup


def check(target, plan, backup):
    """Snapshot only. No cleanup even after the user assumes custody."""
    folder = target.parent / backup['folder']
    try:
        if (folder.resolve(strict=True)!=folder or receipt.identity(target.parent)!=plan['parent']
                or receipt.identity(folder)!=backup['directory'] or folder.lstat().st_uid!=os.getuid()
                or stat.S_IMODE(folder.lstat().st_mode)!=0o700
                or set(os.listdir(folder))!={receipt.MARK,*backup['copies']}):
            raise Refused('分卷保全目录已变化')
        for name, stamp in ((receipt.MARK, backup['receipt']), *backup['copies'].items()):
            p = folder/name
            if p.lstat().st_nlink != 1 or receipt.fingerprint(p)!=stamp:
                raise Refused('分卷保全文件已变化')
    except (ValueError, OSError, RuntimeError) as exc:
        raise Refused('分卷保全副本无法核对') from exc
    try:
        if (public_names(target.with_name(target.name[:-6])) != {target.name}
                or receipt.identity(target)!=plan['directory'] or set(os.listdir(target))!=plan['members'].keys()):
            return False
        for name, stamp in plan['members'].items():
            p = target/name
            if p.lstat().st_nlink!=1 or p.lstat().st_mtime_ns!=stamp[3] or receipt.fingerprint(p)!=[*stamp[:3],stamp[4]]:
                return False
        return True
    except (ValueError, OSError):
        return False
