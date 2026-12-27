"""Preserve only exchanged file contents, not a backup of the destination.

The job remains held. A receipt is a consistency check under a cooperative
lease, never permission to resume, remove evidence or replace live paths.
"""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
import re
import stat

from . import compat, layout
from .extract_stage import directory, _digest
from .merge_review import at, key, require
from .recovery_cli import space


def identity(s):
    return [s.st_dev, s.st_ino]


def stamp(s):
    require(stat.S_ISREG(s.st_mode) and s.st_uid == os.getuid() and s.st_nlink == 1)
    return [*identity(s), s.st_mode, s.st_size, s.st_mtime_ns, s.st_ctime_ns]


@contextmanager
def folder(parent, name, create=False):
    if create:
        os.mkdir(name, 0o700, dir_fd=parent)
    before = at(parent, name)
    require(before and before.st_mode == stat.S_IFDIR | 0o700 and before.st_uid == os.getuid()
            and before.st_dev == os.fstat(parent).st_dev)
    with directory(name, parent, before) as fd:
        if create:
            require(not os.listdir(fd))
        yield fd
        if create:
            os.fsync(fd)
        after = at(parent, name)
        require(after and os.path.samestat(before, after) and before.st_mode == after.st_mode
                and before.st_uid == after.st_uid)


@contextmanager
def fresh(parent, name):
    fd = os.open(name, os.O_CREAT | os.O_WRONLY | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
    try:
        initial = os.fstat(fd)
        require(stamp(initial)[2] == stat.S_IFREG | 0o600 and initial.st_dev == os.fstat(parent).st_dev)
        yield fd
        os.fsync(fd)
        require(stamp(os.fstat(fd)) == stamp(at(parent,name)))
    finally:
        os.close(fd)


def write(fd, data):
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        require(n > 0)
        view = view[n:]


def transfer(parent, name, row, dest, check, *, index=None):
    # Installation salvage uses opaque numbers, not private member names.
    if index is not None:
        require(type(index) is int and index >= 0)
    check()
    before = stamp(at(parent, name))
    require(before[:-1] == row[:-1])
    reader = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        require(stamp(os.fstat(reader)) == before)
        digest = hashlib.sha256()
        remaining = row[3]
        with fresh(dest, name if index is None else f'part-{index}') as fd:
            while remaining:
                chunk = os.read(reader, min(remaining, 1024 * 1024))
                require(chunk)
                space(Path.home(), [len(chunk)])
                write(fd, chunk)
                digest.update(chunk)
                remaining -= len(chunk)
            require(not os.read(reader, 1) and digest.hexdigest() == row[-1])
        require(before == stamp(os.fstat(reader)) == stamp(at(parent,name)))
    finally:
        os.close(reader)


def slot_for(digest):
    return 'merge-copy-' + hashlib.sha256(('slot-v1:' + digest).encode('ascii')).hexdigest()[:32]


def preserve(owner, members, folders, plan, digest, confirm, copy, check):
    create = confirm is not None
    home = Path.home()
    require(os.path.samestat(os.fstat(owner),layout.private(home)))
    pairs = plan['pairs']
    # One exclusive slot per reviewed state. A crash leaves this slot occupied,
    # never interpreted as a successful copy or reused for an automatic retry.
    slot = slot_for(digest)
    if create:
        require(confirm == digest and copy is None)
        space(home, [row[3] for rows in pairs.values() for row in rows])
        copy = slot
    require(copy == slot and re.fullmatch('merge-copy-[0-9a-f]{32}',copy))
    children = {p:set() for p in folders}
    for path in folders | members.keys():
        if path.name:
            children[path.parent].add(path.name)

    def visit(fd, path, index, writing, records):
        records[key(path)] = identity(os.fstat(fd))
        for name in sorted(children[path]):
            child = path / name
            if child in folders:
                with folder(fd,name,writing) as sub:
                    visit(sub, child, index, writing, records)
            else:
                token = key(child)
                row = pairs[token][index]
                if writing:
                    transfer(members[child][index], name, row, fd, check)
                info = at(fd,name)
                observed = stamp(info)
                require(observed[2:4] == [stat.S_IFREG | 0o600, row[3]] and info.st_dev == row[0]
                        and identity(info) not in [source[:2] for source in pairs[token]]
                        and _digest(fd,name,info,1).hex() == row[-1])
                records[token] = observed
        require(set(os.listdir(fd)) == children[path])

    def receipt(root, writing):
        records = {}
        for index, side in enumerate(('old','new')):
            records[side] = {}
            with folder(root,side,writing) as fd:
                visit(fd, Path('.'), index, writing, records[side])
        return hashlib.sha256(compat.encode(['merge-copy-v1',copy,digest,identity(os.fstat(root)),records])).digest()

    check()
    if create:
        with folder(owner,copy,True) as root:
            expected = receipt(root,True)
            require(set(os.listdir(root)) == {'old','new'})
            check()
            space(home,[len(expected)])
            with fresh(root,'receipt') as fd:
                write(fd, expected)
        os.fsync(owner)
    with folder(owner,copy) as root:
        actual = receipt(root,False)
        if create:
            require(expected == actual)
        info = at(root,'receipt')
        require(stamp(info)[2:4] == [stat.S_IFREG | 0o600,len(actual)]
                and _digest(root,'receipt',info,1) == hashlib.sha256(actual).digest()
                and set(os.listdir(root)) == {'old','new','receipt'})
    check()
    return dict(copy=copy, preview=digest, receipt=actual.hex(), pairs=len(pairs), next='hold',
                bytes=sum(row[3] for rows in pairs.values() for row in rows),
                notice='仅核对计划内文件的新旧内容，不含其他文件或原始权限。未恢复、解锁或交付，请保留全部现场。')
