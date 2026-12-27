"""Darwin live manifest transitions. Preserve both sides, including on error.

The active ticket remains authoritative. A scratch entry in archive-txns
blocks offline advancement until separately investigated. No fallback to
replace/unlink: a directory lock cannot exclude another same-UID writer.
"""
from contextlib import ExitStack, contextmanager
from copy import deepcopy
import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys

from . import archtxn as tx
from .job_state import Ticket

SWAP, EXCL = 0x02, 0x04
PHASES = ('staging', 'switching', 'cleanup')


def require(ok):
    if not ok:
        raise tx.RecoveryHold('覆盖清单交接未确认，请保留全部记录。')


def directory(s):
    require(stat.S_ISDIR(s.st_mode) and s.st_uid == os.getuid() and not s.st_mode & 0o077)
    return s.st_dev, s.st_ino


def rename(a, src, b, dst, flags):
    fn = ctypes.CDLL(None, use_errno=True).renameatx_np
    fn.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    fn.restype = ctypes.c_int
    if fn(a, os.fsencode(src), b, os.fsencode(dst), flags):
        err = ctypes.get_errno()
        raise OSError(err, os.strerror(err))


def encoded(stamp):
    return [*stamp[:-1], stamp[-1].hex()]


def saved(root, transaction, phase):
    return root.parent / f'receipt-{transaction}-{phase}.json'


def validate_set(root, transaction, binding, current):
    """Every bound inode is either the current manifest or its exact predecessor.

    current may point at the offline retained location. An in-flight pending
    exchange is never guessed: both objects must remain available for review.
    """
    require(type(binding) is dict and set(binding) == {'dirs', 'records'})
    require(binding['dirs'] == [list(directory(p.lstat())) for p in (root.parent, root)])
    records = binding['records']
    require(type(records) is list and 1 <= len(records) <= len(PHASES))
    phases = PHASES[:len(records)]
    kept = phases if current is None else phases[:-1]
    expected = [saved(root, transaction, p) for p in kept]
    prefix = 'receipt-' + transaction + '-'
    require({p for p in root.parent.iterdir() if p.name.startswith(prefix)} == set(expected))
    if current is not None:
        expected.append(current)
    for path, stamp in zip(expected, records, strict=True):
        require(type(stamp) is list and len(stamp) == 5 and all(type(n) is int for n in stamp[:4]))
        require(path.lstat().st_size == stamp[2] <= 1048576 and encoded(tx.identity(path)) == stamp)
    return phases[-1]


class Journal:
    def __init__(self, transaction, bind):
        require(callable(bind))
        require(sys.platform == 'darwin' and re.fullmatch('[A-Za-z0-9_-]{1,64}-[0-9a-f]{32}', transaction))
        self.root = Path(tx._root())
        self.key = self.binding()
        self.transaction = transaction
        self.name = transaction + '.json'
        self.phase = self.stamp = None
        self.bind = bind
        self.binding_record = {'dirs': list(map(list, self.key)), 'records': []}

    def binding(self):
        require(self.root.resolve() == self.root)
        return directory(self.root.parent.lstat()), directory(self.root.lstat())

    @contextmanager
    def pinned(self):
        flags = os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY
        with ExitStack() as stack:
            parent = os.open(self.root.parent, flags)
            stack.callback(os.close, parent)
            active = os.open(self.root.name, flags, dir_fd=parent)
            stack.callback(os.close, active)
            require((directory(os.fstat(parent)), directory(os.fstat(active))) == self.key == self.binding())
            yield parent, active
            require(self.binding() == self.key)

    def preserve_empty_start(self, parent, active, fd, name):
        # A failed first write has not yet reached bind(). Never infer this
        # from a pathname after a restart. Keep the opened inode as evidence.
        require(self.phase is None and not self.binding_record['records'])
        require(name == '.' + self.transaction + '-staging.pending')
        dest = 'unwritten-' + self.transaction + '.pending'
        def verify(directory_fd, leaf):
            require((directory(os.fstat(parent)), directory(os.fstat(active))) == self.key == self.binding())
            current = os.stat(leaf, dir_fd=directory_fd, follow_symlinks=False)
            opened = os.fstat(fd)
            require(os.path.samestat(current, opened))
            for s in (opened, current):
                require(stat.S_ISREG(s.st_mode) and s.st_uid == os.getuid()
                        and stat.S_IMODE(s.st_mode) == 0o600 and s.st_nlink == 1 and s.st_size == 0)
        require(os.listdir(active) == [name])
        verify(active, name)
        rename(active, name, parent, dest, EXCL)
        verify(parent, dest)
        os.fsync(parent)
        os.fsync(active)
        verify(parent, dest)
        require(not os.listdir(active))

    def create(self, parent, active, name, data):
        fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW, 0o600, dir_fd=active)
        with os.fdopen(fd, 'wb', buffering=0) as stream:
            try:
                written = stream.write(data)
            except OSError as failure:
                if failure.errno == errno.ENOSPC and self.phase is None:
                    self.preserve_empty_start(parent, active, fd, name)
                raise
            require(written == len(data))
            os.fsync(fd)
            s = os.fstat(fd)
            require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and s.st_size == len(data))
            stamp = (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, hashlib.sha256(data).digest())
            require(tx.identity(self.root / name) == stamp)
        os.fsync(active)
        return stamp

    def publish(self, manifest):
        phase = manifest['phase']
        require(manifest['id'] == self.transaction and
                (self.phase, phase) in ((None, 'staging'), ('staging', 'switching'), ('switching', 'cleanup')))
        data = json.dumps(manifest, ensure_ascii=False, allow_nan=False, indent=2).encode()
        require(len(data) <= 1048576)
        pending = '.' + self.transaction + '-' + phase + '.pending'
        with self.pinned() as (parent, active):
            require(os.listdir(active) == ([self.name] if self.phase else []))
            if self.phase:
                require(tx.identity(self.root / self.name) == self.stamp)
            new = self.create(parent, active, pending, data)
            # Pin the inode before making it visible. An uncertain DB write
            # leaves a pending file and never authorizes an exchange.
            self.binding_record['records'].append(encoded(new))
            ticket = self.bind(self.transaction, deepcopy(self.binding_record))
            require(type(ticket) is Ticket and ticket.kind == 'compress' and ticket.job_id == manifest['job'])
            doc = json.loads(ticket.payload)
            # Cleanup is still governed by the switching plan until seal().
            plan = dict(manifest, phase='switching') if phase == 'cleanup' else manifest
            mode = 'overwrite-starting' if phase == 'staging' else 'overwrite-switching'
            require(doc['item']['mode'] == mode and doc['item']['id'] == ticket.job_id)
            require(json.dumps([doc['overwritePlan'], doc['overwriteReceipts']], sort_keys=True, allow_nan=False)
                    == json.dumps([plan, self.binding_record], sort_keys=True, allow_nan=False))
            if self.phase is None:
                rename(active, pending, active, self.name, EXCL)
            else:
                # Exchange captures the actual displaced inode, not the object
                # we happened to see before the syscall. Keep it on mismatch.
                rename(active, pending, active, self.name, SWAP)
                os.fsync(active)
                require(tx.identity(self.root / pending) == self.stamp)
                require(tx.identity(self.root / self.name) == new)
                self.keep(parent, active, pending)
            os.fsync(active)
            os.fsync(parent)
            require(os.listdir(active) == [self.name] and tx.identity(self.root / self.name) == new)
            require(validate_set(self.root, self.transaction, self.binding_record, self.root / self.name) == phase)
        self.phase, self.stamp = phase, new

    def keep(self, parent, active, name):
        dest = saved(self.root, self.transaction, self.phase).name
        rename(active, name, parent, dest, EXCL)
        os.fsync(parent)
        os.fsync(active)
        require(tx.identity(self.root.parent / dest) == self.stamp)

    def retire(self, phase):
        require(self.phase == phase and phase in ('staging', 'cleanup'))
        with self.pinned() as (parent, active):
            require(os.listdir(active) == [self.name] and tx.identity(self.root / self.name) == self.stamp)
            self.keep(parent, active, self.name)
            require(not os.listdir(active))
            require(validate_set(self.root, self.transaction, self.binding_record, None) == phase)
        self.phase = 'closed'
