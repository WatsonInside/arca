"""Arca protected child: immutable bundle resources, separate private APFS data."""
import ctypes
import fcntl
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import stat
import struct
import sys
import tempfile

from .job_state import Frozen

SOURCE = Path(__file__).absolute().parents[1]
RESOURCES = SOURCE.parent
PACKAGED = SOURCE.name == 'protected' and RESOURCES.parts[-2:] == ('Contents', 'Resources')
BRIDGE = RESOURCES / 'python/lib/python3.13/site-packages'
VENDOR = RESOURCES / 'vendor'
DATA = None  # Bound once before importing any service, profile or UI code.
_PINS = None
_DIR_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
_KEYS = ('HOME', 'TMPDIR', 'CFFIXED_USER_HOME', 'ARCA_HOME', 'ARCA_BUILD_DIR')
_MARKER = '.arca-protected-v1'


def require(ok):
    if not ok:
        raise Frozen('unverified protected layout')


def private(path):
    s = path.lstat()
    require(stat.S_ISDIR(s.st_mode) and stat.S_IMODE(s.st_mode) == 0o700
            and s.st_uid == os.getuid() == os.geteuid() != 0 and path.resolve() == path)
    return s


def _volume(fd):
    # Darwin arm64, sys/mount.h __DARWIN_STRUCT_STATFS64.
    buf = ctypes.create_string_buffer(4096)
    query = ctypes.CDLL(None, use_errno=True).fstatfs
    query.argtypes = (ctypes.c_int, ctypes.c_void_p)
    require(query(fd, buf) == 0)
    flags, _, name = struct.unpack_from('=II16s', buf.raw, 64)
    require(name.split(b'\0', 1)[0] == b'apfs' and flags & 0x1000  # MNT_LOCAL
            and not flags & (0x00000001 | 0x00200000))  # read-only / ignore ownership


def _resource_stat(path, folder=False):
    s = path.lstat()
    require((stat.S_ISDIR if folder else stat.S_ISREG)(s.st_mode)
            and s.st_uid in (0, os.getuid()) and not s.st_mode & 0o7022
            and s.st_dev == RESOURCES.stat().st_dev and path.resolve(strict=True) == path)
    if not folder:
        require(s.st_nlink == 1)
    return s


def _read(path, limit):
    s = _resource_stat(path)
    require(0 < s.st_size <= limit)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, 'rb') as f:
        require(os.path.samestat(s, os.fstat(fd)))
        data = f.read(s.st_size + 1)
        after = _resource_stat(path)
        require(os.path.samestat(s, after) and s.st_size == len(data) == after.st_size
                and (s.st_ctime_ns, s.st_mtime_ns) == (after.st_ctime_ns, after.st_mtime_ns))
        return data


def _unique(pairs):
    obj = dict(pairs)
    require(len(obj) == len(pairs))
    return obj


def _inventory():
    # Parent checks the manifest before dispatch. Compare exact paths and
    # contents again here, including this module and main.py, before any writes.
    raw = _read(RESOURCES / 'protected-manifest.json', 1024 * 1024)
    expected = json.loads(raw, object_pairs_hook=_unique)
    required = {'protected/main.py', 'protected/arca/layout.py', 'protected/arca/app.py',
                'protected/arca/web/app.js', 'protected/arca/web/index.html',
                'sources/7z2606-src.tar.xz', 'sources/provenance.json',
                'vendor/7zz', 'vendor/zstd', 'THIRD-PARTY-NOTICES.txt'}
    require(type(expected) is dict and required <= expected.keys())
    fixed = {'vendor/7zz', 'vendor/zstd', 'THIRD-PARTY-NOTICES.txt'}
    dirs = set()
    for key, value in expected.items():
        p = Path(key)
        require(isinstance(value, str) and re.fullmatch('[a-f0-9]{64}', value)
                and str(p) == key and not p.is_absolute() and '..' not in p.parts
                and (key in fixed or (len(p.parts) >= 2 and p.parts[0] in ('protected', 'sources', 'licenses'))))
        dirs.update(p.parents[:-1])
    stack = [Path(k) for k in ('protected', 'licenses', 'sources')]
    files = set(fixed)
    while stack:
        rel = stack.pop()
        require(rel in dirs)
        _resource_stat(RESOURCES / rel, folder=True)
        for entry in (RESOURCES / rel).iterdir():
            name = entry.relative_to(RESOURCES)
            if stat.S_ISDIR(entry.lstat().st_mode):
                stack.append(name)
            else:
                require(str(name) in expected)
                files.add(str(name))
    require(files == expected.keys())
    for name in sorted(files):
        data = _read(RESOURCES / name, 64 * 1024 * 1024)
        require(hashlib.sha256(data).hexdigest() == expected[name])
    for tool in (VENDOR / '7zz', VENDOR / 'zstd'):
        require(os.access(tool, os.X_OK))
    return expected


def verify_runtime():
    global _PINS
    try:
        require(PACKAGED and __debug__ and sys.flags.isolated and sys.flags.no_site
                and sys.dont_write_bytecode and sys.version_info[:3] in ((3, 13, 12), (3, 13, 15))
                and sys.platform == 'darwin' and platform.machine() == 'arm64'
                and sys.byteorder == 'little' and struct.calcsize('P') == 8
                and os.getuid() == os.geteuid() != 0)
        exe = Path(sys.executable)
        require(exe == RESOURCES / 'python/bin/python3.13' and exe.resolve(strict=True) == exe)
        for folder in (RESOURCES.parents[1], RESOURCES.parent, RESOURCES, VENDOR, BRIDGE):
            _resource_stat(folder, folder=True)
        for name, mod in tuple(sys.modules.items()):
            if name == 'arca' or name.startswith('arca.'):
                f = Path(mod.__file__)
                require(f.suffix == '.py' and f.resolve(strict=True) == f and f.is_relative_to(SOURCE / 'arca'))
        pins = _inventory()
        require(_PINS is None or _PINS == pins)
        _PINS = pins
    except Frozen:
        raise
    except Exception:
        raise Frozen('unverified protected runtime') from None


def tool_pins():
    require(_PINS is not None)
    return {k: _PINS['vendor/' + k] for k in ('7zz', 'zstd')}


def read_notices():
    name = 'THIRD-PARTY-NOTICES.txt'
    data = _read(RESOURCES / name, 4 * 1024 * 1024)
    require(_PINS and hashlib.sha256(data).hexdigest() == _PINS[name])
    return data.decode('utf-8')


def _marker(station, fd, *, create=False):
    # Never adopt someone else's pair of directories called Data and Control.
    # Bind to the directory inodes: copying the tree is not a restore operation.
    s = os.fstat(fd)
    control = private(station / 'Control')
    data = private(station / 'Data')
    expected = f'arca-protected-v1:{s.st_ino}:{control.st_ino}:{data.st_ino}\n'.encode('ascii')
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL) if create else os.O_RDONLY
    desc = os.open(_MARKER, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=fd)
    with os.fdopen(desc, 'wb' if create else 'rb') as f:
        mark = os.fstat(desc)
        require(stat.S_ISREG(mark.st_mode) and stat.S_IMODE(mark.st_mode) == 0o600
                and mark.st_uid == s.st_uid and mark.st_dev == s.st_dev and mark.st_nlink == 1)
        if create:
            f.write(expected)
            f.flush()
            os.fsync(desc)
        else:
            require(f.read(len(expected) + 1) == expected)


def _inspect(station, fd):
    st = os.fstat(fd)
    require(os.path.samestat(st, private(station)))
    _volume(fd)
    contents = set(os.listdir(fd))
    if '.DS_Store' in contents:
        require(stat.S_ISREG((station / '.DS_Store').lstat().st_mode))
        contents.remove('.DS_Store')
    pair = {'Data', 'Control'}
    initialized = bool(contents & (pair | {_MARKER}))
    if initialized:
        require(pair | {_MARKER} <= contents)
        _marker(station, fd)
        contents.remove(_MARKER)
    for name in contents:
        require(name in pair or re.fullmatch(r'(point|vault)-[a-f0-9]{32}', name))
        require(private(station / name).st_dev == st.st_dev)
    return not initialized


def initialize(raw, *, check_only=False):
    """Bind exactly one dedicated directory. Never fix ownership or recover in place."""
    global DATA
    verify_runtime()
    station = Path(raw)
    require(DATA is None and station.is_absolute() and str(station) == raw
            and len(station.parts) > 2 and not station.is_mount() and '..' not in station.parts
            and not any(c in raw for c in '\r\n:\0') and not RESOURCES.is_relative_to(station)
            and not any(part.lower().endswith('.app') for part in station.parts))
    s = private(station)
    fd = os.open(station, _DIR_FLAGS)
    try:
        require(os.path.samestat(os.fstat(fd), s))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fresh = _inspect(station, fd)
        if check_only:
            return fresh
        if fresh:
            os.mkdir('Control', 0o700, dir_fd=fd)
            os.mkdir('Data', 0o700, dir_fd=fd)
            _marker(station, fd, create=True)
            os.fsync(fd)
        require(not _inspect(station, fd))
        scratch = station / 'Control'
        os.chdir(scratch)
        require(Path.cwd() == scratch and os.path.samestat(private(station), s))
        os.environ.clear()
        os.environ['PATH'] = '/usr/bin:/bin:/usr/sbin:/sbin'
        os.environ.update(dict.fromkeys(_KEYS, str(scratch)))
        tempfile.tempdir = None
        DATA = station / 'Data'
        return fresh
    finally:
        os.close(fd)
