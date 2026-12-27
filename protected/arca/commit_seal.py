"""One SQLite database and a content-free, pinned commit receipt (synthetic only).

A receipt is NOT an independent authority against a same-user writer. It lets
us reject partial restores. Pending/torn receipts never authorize writes or
automatic recovery. No database pathname is opened outside SQLite while locked.
"""
import hashlib
import json
import os
import stat
from .job_state import Frozen
from . import profile


def key(path):
    s = path.lstat()
    if (path.resolve() != path or not stat.S_ISREG(s.st_mode) or s.st_nlink != 1
            or s.st_uid != os.getuid() or stat.S_IMODE(s.st_mode) != 0o600):
        raise Frozen('unsafe commit input')
    return s.st_dev, s.st_ino


def digest(db, *, task_only=False):
    """Ordered, length-framed logical rows; independent of SQLite page layout."""
    sha = hashlib.sha256(b'I01-task-v3' if task_only else b'I01-db-v3')
    def add(row):
        buf = json.dumps(row, separators=(',', ':'), allow_nan=False).encode('ascii')
        sha.update(len(buf).to_bytes(8, 'big'))
        sha.update(buf)
    tables = ['meta', 'policy', 'items']
    if not task_only:
        tables.extend(['choice', 'head', 'conflict', 'prior', 'superseded', 'quarantine'])
        if {r[0] for r in db.execute("select name from main.sqlite_schema where type='table'")} != set(tables):
            raise Frozen('unexpected database tables')
        for row in db.execute('select type,name,tbl_name,sql from main.sqlite_schema order by type,name'):
            add(row)
    for name in tables:
        add(name)
        for row in db.execute('select * from main.' + name + ' order by 1'):
            add(row)
    return sha.hexdigest()


def begin(db):
    # Exclusive SQLite connections may otherwise retain a nonempty invalidated
    # rollback journal until close. Truncate in SQLite's own commit protocol.
    db.execute('pragma synchronous=FULL')
    db.execute('pragma locking_mode=exclusive')
    db.execute('pragma journal_size_limit=0')
    db.execute('begin exclusive')
    db.execute('pragma busy_timeout=0')


class Seal:
    def _protocol(self):
        db = self.db
        # SQLite may initialize the empty temp schema during DDL/integrity
        # checks. No attached database, disk temp store or temp objects.
        main = [(0,'main',str(self.task))]
        schemas = db.execute('pragma database_list').fetchall()
        if (not db.in_transaction or
                schemas not in (main, main + [(1,'temp','')]) or
                db.execute('pragma temp_store').fetchone() != (2,) or
                (len(schemas)==2 and db.execute('select 1 from temp.sqlite_schema limit 1').fetchone()) or
                db.execute('pragma main.locking_mode').fetchone() != ('exclusive',) or
                db.execute('pragma busy_timeout').fetchone() != (0,) or
                db.execute('pragma journal_size_limit').fetchone() != (0,) or
                db.execute('pragma journal_mode').fetchone() != ('delete',) or
                db.execute('pragma synchronous').fetchone()[0] < 2):
            raise Frozen('unsafe commit protocol')

    def __init__(self, home, check, db, *, seed=False):
        self.home, self.check, self.db = home, check, db
        self.path = home/'commit.seal'
        self.task = home.with_name('run-'+home.name[7:])/'synthetic.sqlite'
        self.task_key = key(self.task)
        self.seed = seed
        check()
        self._protocol()
        if db.execute('pragma integrity_check').fetchall() != [('ok',)]:
            raise Frozen('invalid database')
        if seed:
            from .rollback_ticket import save
            self.value = b'P' + b'0'*64
            save(self.path, self.value)
        else:
            self.value = self.target()
        self.seal_key = key(self.path)
        self.verify()

    def target(self):
        return b'R' + digest(self.db).encode('ascii')

    def verify(self, *, rows=False):
        self.check()
        if not self.seed:
            profile.published(self.home)
        if self.task_key != key(self.task) or self.seal_key != key(self.path):
            raise Frozen('commit identity changed')
        from .selection import identity
        stamp, hashed = identity(self.path)
        if (stamp[:2] != self.seal_key or hashed != hashlib.sha256(self.value).digest()
                or (rows and self.target() != self.value)):
            raise Frozen('unconfirmed commit')

    def _write(self, value):
        self.verify()
        fd = os.open(self.path, os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            s = os.fstat(fd)
            if ((s.st_dev, s.st_ino) != self.seal_key or s.st_nlink != 1
                    or os.pread(fd, 66, 0) != self.value):
                raise Frozen('commit receipt replaced')
            if os.pwrite(fd, value, 0) != 65:
                raise Frozen('short commit receipt')
            os.fsync(fd)
        finally:
            os.close(fd)
        self.value = value
        self.verify()

    def commit(self):
        self._protocol()
        ready = self.target()
        if ready != self.value:
            self._write(b'P' + ready[1:])
            self.db.execute('commit')
            if self.target() != ready:
                raise Frozen('commit readback mismatch')
            self._write(ready)
        else:
            self.verify()
            self.db.execute('commit')
        self.verify(rows=True)
