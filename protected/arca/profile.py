"""Fresh I01 fixtures only. Never adopt, chmod or migrate an existing profile."""
import os
from pathlib import Path
import re
import stat
import uuid

from .job_state import Frozen
from .layout import DATA


def root():
    path = DATA
    info = path.lstat()
    if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
            or stat.S_IMODE(info.st_mode) != 0o700 or os.geteuid() == 0):
        raise Frozen('private scene directory required')
    return path


def require_home(home):
    if home.parent != root() or not re.fullmatch('legacy-[0-9a-f]{32}', home.name):
        raise Frozen('synthetic home required')


class PrivateOutput:
    """An explicit, fresh test destination. Never enables arbitrary paths."""
    def __init__(self, binding):
        from .shared_lock import LeaseBinding
        if type(binding) is not LeaseBinding:
            raise Frozen('missing lease')
        self.binding = binding
        binding.check()
        published(binding.home)
        home = Path.home()
        if (home.parent != root() or not re.fullmatch('run-[0-9a-f]{32}', home.name)
                or home.resolve() != home or home == binding.folder
                or any(os.environ.get(k) != str(home) for k in
                       ('HOME','TMPDIR','ARCA_HOME','CFFIXED_USER_HOME'))):
            raise Frozen('isolated application home required')
        self.path = home / ('output-' + uuid.uuid4().hex)
        self.path.mkdir(mode=0o700)
        self.identity = self.path.lstat()

    def permits(self, target):
        self.binding.check()
        p = Path(target)
        s = self.path.lstat()
        return (p.parent == self.path and p.name not in ('', '.', '..')
                and self.path.resolve() == self.path and stat.S_ISDIR(s.st_mode)
                and os.path.samestat(s, self.identity) and s.st_uid == os.getuid()
                and stat.S_IMODE(s.st_mode) == 0o700)


LEGACY_SLOT = Path('Library/Application Support/Arca')
SNAPSHOT = 'snapshot'
NOTICE = b'I01 isolated namespace v2; no legacy state here.\n'


def boundary(home):
    """Fresh namespace only: the legacy directory cannot be traversed.

    Directory write bits are not the exclusion mechanism. An owner capable
    of replacing the slot or writing the snapshot directly is out of scope.
    """
    require_home(home)
    for p in (home, home/'Library', home/LEGACY_SLOT.parent, home/SNAPSHOT):
        s = p.lstat()
        if (not stat.S_ISDIR(s.st_mode) or s.st_uid != os.getuid()
                or stat.S_IMODE(s.st_mode) != 0o700):
            raise Frozen('unsafe synthetic directory')
    for p in (home/LEGACY_SLOT, home/SNAPSHOT/'source.json'):
        s = p.lstat()
        if (not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_uid != os.getuid()
                or stat.S_IMODE(s.st_mode) != 0o400 or os.access(p, os.W_OK)):
            raise Frozen('unsealed legacy input')
    if (home/LEGACY_SLOT).read_bytes() != NOTICE:
        raise Frozen('invalid namespace marker')


def publication(home, *, lock_fd=None):
    """Bind an isolated profile to these file lifetimes, not mutable database bytes."""
    require_home(home)
    if os.path.lexists(home/'selector.db') or any(home.glob('selector.db-*')):
        raise Frozen('mixed storage formats')
    files = (home/LEGACY_SLOT, home/SNAPSHOT/'source.json', home/SNAPSHOT/'instance.lock',
             home/'commit.seal', home.with_name('run-'+home.name[7:])/'synthetic.sqlite')
    keys = ['isolated-v3', home.name]
    for path in files:
        info = path.lstat()
        if path == home/SNAPSHOT/'instance.lock' and lock_fd is not None:
            # Check the exact description used for announcement, not just a name.
            if not os.path.samestat(info, os.fstat(lock_fd)):
                raise Frozen('lock identity changed')
        if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid()
                or info.st_mode & 0o077 or path.resolve() != path):
            raise Frozen('unsafe publication input')
        keys.append(f'{info.st_dev}:{info.st_ino}')
    return ('\n'.join(keys) + '\n').encode('ascii')


def published(home, *, lock_fd=None):
    from .selection import identity
    import hashlib
    payload = publication(home, lock_fd=lock_fd)
    try:
        _, digest = identity(home/'ready')
    except FileNotFoundError as exc:
        raise Frozen('unpublished profile') from exc
    if digest != hashlib.sha256(payload).digest():
        raise Frozen('profile identity changed')


def provision():
    """Reserve a fresh name. A failed final directory sync has unknown outcome."""
    home = root() / ('legacy-' + uuid.uuid4().hex)
    _prepare(home, b'[]\n')
    _publish(home)
    return home


def _prepare(home, source, *, rows=(), restored=None):
    from .job_sqlite import create_empty
    from .rollback_ticket import sync_dir
    require_home(home)
    home.mkdir(mode=0o700)
    snapshot = home/SNAPSHOT
    for directory in (home/'Library', home/LEGACY_SLOT.parent, snapshot):
        directory.mkdir(mode=0o700)
    for path, data, mode in ((home/LEGACY_SLOT, NOTICE, 0o400),
                             (snapshot/'instance.lock', b'', 0o600),
                             (snapshot/'source.json', source, 0o400)):
        with path.open('xb') as f:
            f.write(data)
            f.flush()
            os.fchmod(f.fileno(), mode)
            os.fsync(f.fileno())
    for directory in (snapshot, home/LEGACY_SLOT.parent, home/'Library'):
        sync_dir(directory)
    sync_dir(home)
    sync_dir(home.parent)
    seed = {} if restored is None else {'restored': restored}
    if create_empty(home, rows=rows, **seed) != ('new', 0):
        raise Frozen('incomplete initialization')
    sync_dir(home.with_name('run-' + home.name[7:]))
    sync_dir(home)
    sync_dir(home.parent)


def _publish(home):
    from .rollback_ticket import save, sync_dir
    from .private_output import _rename_set
    save(home/'ready.pending', publication(home))
    fd = os.open(home, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        _rename_set(fd, 'ready.pending', 'ready')
    finally:
        os.close(fd)
    sync_dir(home)
