"""I01 only. Cooperative startup lock; never a substitute for isolated storage."""
import fcntl
import os
import stat
import time
from contextlib import ExitStack, contextmanager
from .profile import boundary, LEGACY_SLOT, SNAPSHOT
from .job_state import Frozen

_issued = {}


class LeaseBinding:
    """Explicit in-process handoff to the storage thread, never a path fallback."""
    def __init__(self, home, check):
        if _issued.get(check) != home:
            raise Frozen('unissued lease')
        check()
        self.home = home
        self.folder = home.with_name('run-' + home.name[7:])
        self.check = check


@contextmanager
def shared_lock(home, *, announce=False):
    boundary(home)
    owner = os.getpid()
    active = True
    with ExitStack() as stack:
        parent = None
        chain = []
        for name in (home, SNAPSHOT):
            fd = os.open(name, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent)
            stack.callback(os.close, fd)
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_mode & 0o022:
                raise PermissionError('unsafe support directory')
            chain.append((parent, name, fd))
            parent = fd
        marker = os.open(home/LEGACY_SLOT, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        stack.callback(os.close, marker)
        chain.append((None, home/LEGACY_SLOT, marker))
        flags = os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK
        lock = os.open('instance.lock', flags, 0o600, dir_fd=parent)
        stack.callback(os.close, lock)
        chain.append((parent, 'instance.lock', lock))
        # An unpublished seed is already under import_once's donor lock. All
        # published operations, including offline selection, share that lock
        # with cooperating old clients. Never write the old holder record.
        donor_check = None
        if announce or os.path.lexists(home/'ready'):
            from .compat import donor_lock, receipt
            info = receipt(home)
            if info is not None and info['schema'] in ('synthetic-empty-v1', 'synthetic-restore-v1'):
                # No shared donor on an independent restore. Never infer this
                # from a missing lock on an imported profile.
                from .first_run import selected_home
                if selected_home(home.parent) != home:
                    raise Frozen('empty profile selection changed')
            elif info is not None:
                token, donor_check = stack.enter_context(donor_lock(home))
                if token != info['donor']:
                    raise Frozen('old lock identity changed')

        def check():
            if not active or os.getpid() != owner:
                raise Frozen('expired lease')
            if donor_check is not None:
                donor_check()
            boundary(home)
            for base, name, fd in chain:
                current = os.stat(name, dir_fd=base, follow_symlinks=False)
                if not os.path.samestat(current, os.fstat(fd)):
                    raise PermissionError('lock path changed')
            item = os.fstat(lock)
            if (not stat.S_ISREG(item.st_mode) or item.st_nlink != 1 or
                    item.st_uid != os.getuid() or item.st_mode & 0o022):
                raise PermissionError('unsafe instance lock')

        check()
        # Bound admission on this pinned open description. No publication,
        # writes, or session construction before the OS grants exclusivity.
        deadline = time.monotonic() + 0.25
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(.01, remaining))
        # Closing this fd alone may leave the open description locked (dup,
        # concurrent spawn). Release after invalidation, before descriptor close.
        # A fork child must never unlock the parent controller's description.
        def release():
            if os.getpid() == owner:
                fcntl.flock(lock, fcntl.LOCK_UN)
        stack.callback(release)
        check()
        if announce:
            # Diagnostic only: never infer liveness or ownership from these bytes.
            from .profile import published
            published(home, lock_fd=lock)
            if stat.S_IMODE(os.fstat(lock).st_mode) != 0o600:
                raise PermissionError('unsafe holder mode')
            record = f'pid={os.getpid()} home={home}\n'.encode('utf-8')
            if os.pwrite(lock, record, 0) != len(record):
                raise OSError('short holder write')
            os.ftruncate(lock, len(record))
            check()
        _issued[check] = home
        try:
            yield check
            check()
        finally:
            active = False
            del _issued[check]
