"""User-kept check code for a private output. Not a credential or a handoff record."""
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from . import compat, layout, receipt, volume_delivery
from .extract_stage import directory, _digest
from .shared_lock import shared_lock


def require(ok):
    if not ok:
        raise ValueError('无法核对保全副本')


def locator(folder, doc):
    parent = folder.parent
    if parent.parent != Path.home() or not re.fullmatch('output-[0-9a-f]{32}', parent.name):
        return None  # No traversal, enumeration or path-based fallback for other destinations.
    mark = doc['preservation']['receipt'] if 'volumeSet' in doc else doc['flatReceipt']
    return f'{parent.name}.{folder.name[1:]}.{mark[3]}'


def regular(fd, name):
    s = os.stat(name, dir_fd=fd, follow_symlinks=False)
    require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and s.st_uid == os.getuid()
            and s.st_dev == os.fstat(fd).st_dev and s.st_size > 0)
    return s


def members(fd, folder, checksum, parent, own):
    # Check the user-retained digest *before* parsing. Never use the manifest
    # as a source of paths outside this directory or to authorize a write.
    s = regular(fd, receipt.MARK)
    require(s.st_size <= 8388608)
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(receipt.MARK, flags, dir_fd=fd), 'rb') as stream:
        require(os.path.samestat(s, os.fstat(stream.fileno())))
        raw = stream.read(s.st_size + 1)
    require(len(raw) == s.st_size and hashlib.sha256(raw).hexdigest() == checksum)
    data = json.loads(raw)
    stamp = [s.st_dev, s.st_ino, s.st_size, checksum]
    if folder.startswith('.arca-new-'):
        _, outer, inner, rows, copies = data
        name = rows[0][0]
        require(name and Path(name).name == name and '\0' not in name)
        receipt.validate_plan(dict(item=dict(outputs=['/'+name], stage=folder), flatPlan=data, flatReceipt=stamp))
        result = dict(copies)
    else:
        plan = data['volumeSet']
        backup = data['preservation']
        require(backup['folder'] == folder and 'receipt' not in backup)
        backup['receipt'] = stamp
        name = data['target']
        require(name and Path(name).name == name)
        volume_delivery.validate_manifest('/'+name,plan,backup)
        outer, inner, result = plan['parent'], backup['directory'], backup['copies']
    require(outer == parent and inner == own)
    return {**result, receipt.MARK:stamp}


def review(legacy, code):
    match = re.fullmatch(r'(output-[0-9a-f]{32})\.(arca-new-[a-z0-9_]{8}|arca-preserved-[0-9a-f]{32})\.([0-9a-f]{64})', code or '')
    home = Path.home()
    require(match and compat.app_home(legacy) == home)
    out, tail, checksum = match.groups()
    folder = '.' + tail
    with shared_lock(legacy) as check, directory(home, expected=layout.private(home)) as root, \
            directory(out,root) as parent, directory(folder,parent) as fd:
        check()
        require(compat.receipt(legacy))
        def identity(d):
            s = os.fstat(d)
            require(s.st_dev == os.fstat(root).st_dev and s.st_uid == os.getuid() and stat.S_IMODE(s.st_mode)==0o700)
            return [s.st_dev,s.st_ino]
        files = members(fd,folder,checksum,identity(parent),identity(fd))
        def snapshot():
            require(os.path.samestat(os.fstat(root),layout.private(home)))
            for base,name,d in ((root,out,parent),(parent,folder,fd)):
                require(os.path.samestat(os.stat(name,dir_fd=base,follow_symlinks=False),os.fstat(d)))
                identity(d)
            require(set(os.listdir(fd)) == files.keys())
            result = {}
            for name, stamp in files.items():
                require(name not in ('.','..','') and Path(name).name == name)
                s = regular(fd,name)
                require([s.st_dev,s.st_ino,s.st_size] == stamp[:3])
                result[name] = s
            return result
        before = snapshot()
        for name, stamp in files.items():
            require(_digest(fd,name,before[name],1).hex() == stamp[3])
        after = snapshot()
        for name,s in before.items():
            require((s.st_ctime_ns,s.st_mtime_ns,s.st_mode) ==
                    (after[name].st_ctime_ns,after[name].st_mtime_ns,after[name].st_mode))
        check()
    return dict(directory=out+'/'+folder, count=len(files)-1,
                bytes=sum(row[2] for n,row in files.items() if n != receipt.MARK),
                notice='仅核对保全副本与所给清单摘要，不证明已接管、共享文件一致或归档可用。未恢复或删除文件。')
