"""I01 only: relocate the old inodes, never discard them during publication."""
from contextlib import ExitStack
import ctypes
import os
from pathlib import Path
import re
import stat
import sys

from . import archtxn, profile, util


def require(ok):
    if not ok:
        raise archtxn.RecoveryHold('旧集合保全未确认，请保留全部现场。')


def directory(path, expected=None):
    s = path.lstat()
    key = [s.st_dev, s.st_ino]
    require(path.resolve() == path and stat.S_ISDIR(s.st_mode)
            and stat.S_IMODE(s.st_mode) == 0o700 and s.st_uid == os.getuid()
            and (expected is None or key == list(expected)))
    return key


def location(plan, parent):
    output = Path(plan['target']).parent
    home = output.parent
    require(sys.platform == 'darwin' and home == Path.home() and home.parent == profile.root()
            and re.fullmatch('run-[a-f0-9]{32}', home.name)
            and re.fullmatch('output-[a-f0-9]{32}', output.name)
            and re.fullmatch('[a-f0-9]{12}-[a-f0-9]{32}', plan['id']))
    directory(output, parent)
    require(directory(home)[0] == parent[0])
    return home / ('vault-' + plan['id'])


def reserve(plan, parent):
    root = location(plan, parent)
    root.mkdir(mode=0o700)
    key = directory(root)
    require(key[0] == parent[0])
    util._fsync_directory(str(root))
    util._fsync_directory(str(root.parent))
    return key


def checked(plan):
    root = location(plan, plan['parent'])
    key = plan['vault']
    require(type(key) is list and len(key) == 2 and all(type(x) is int for x in key)
            and key[0] == plan['parent'][0])
    directory(root, key)
    return root


def keep(plan, original, backup, stamp):
    root = checked(plan)
    src = Path(backup)
    dst = root / Path(original).name
    require(src.parent == Path(plan['target']).parent == Path(original).parent
            and plan['backups'][original] == backup and archtxn.identity(src) == stamp)
    rename = ctypes.CDLL(None, use_errno=True).renameatx_np
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    with ExitStack() as stack:
        def pin(path, key):
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            s = os.fstat(fd)
            require([s.st_dev, s.st_ino] == key and s.st_uid == os.getuid()
                    and stat.S_IMODE(s.st_mode) == 0o700)
            return fd
        a = pin(src.parent, plan['parent'])
        b = pin(root, plan['vault'])
        # Darwin RENAME_EXCL. Never unlink a conflicting name, even on error.
        if rename(a, os.fsencode(src.name), b, os.fsencode(dst.name), 0x04):
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
        os.fsync(b)
        os.fsync(a)
    require(checked(plan) == root and archtxn.identity(dst) == stamp)


def verify(plan, old):
    root = checked(plan)
    require(set(root.iterdir()) == {root / Path(p).name for p in old})
    for p, stamp in old.items():
        require(archtxn.identity(root / Path(p).name) == stamp
                and not os.path.lexists(plan['backups'][p]))
