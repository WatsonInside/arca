"""I01 synthetic empty-selector rollback only. Caller holds shared_lock."""
import hashlib
import json
import os
import sqlite3
import stat
import uuid
from contextlib import closing
from .selection import Frozen, identity, legacy_inventory, task_inventory, check_pager
from .profile import SNAPSHOT


def require(condition):
    if not condition:
        raise Frozen('unsafe journal')


def mark(path):
    sig, digest = identity(path)
    return [list(sig[:3]), digest.hex()]


def evidence(home, check, main):
    check()
    support = home / SNAPSHOT
    folder = home.with_name('run-' + home.name[7:])
    require(folder.resolve() == folder and folder.is_dir() and not folder.stat().st_mode & 0o077)
    require(legacy_inventory(support) is None)
    task_inventory(folder, allow_empty=False)
    require({p.name for p in home.iterdir()} <= {'Library', SNAPSHOT, 'ready', 'selector.db', 'selector.db-journal'})
    task = folder / 'synthetic.sqlite'
    with closing(sqlite3.connect(task.as_uri() + '?mode=ro', uri=True, timeout=0)) as db:
        check_pager(db)
        head, = db.execute('select version,epoch,gen,op,hash from meta')
        require(head[2] == 0 and not db.execute('select 1 from items').fetchall())
        require(db.execute('pragma integrity_check').fetchall() == [('ok',)])
    def stamp(p):
        sig, digest = identity(p)
        return [list(sig[:4]), digest.hex()]
    check()
    return [home.name, stamp(support/'source.json'), stamp(task), list(head), main]


def vault(home):
    return home.with_name('rollback-' + home.name[7:])


def sync_dir(path):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def private(path):
    s = path.lstat()
    require(stat.S_ISDIR(s.st_mode) and s.st_uid == os.getuid() and not s.st_mode & 0o077)


def save(path, data):
    with open(path, 'xb', opener=lambda p,flags: os.open(p,flags,0o600)) as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    sync_dir(path.parent)


def arm(home, check, main, baseline):
    proof = evidence(home, check, main)
    require(proof[:4] == baseline)
    folder = vault(home)
    folder.mkdir(mode=0o700, exist_ok=True)
    private(folder)
    sync_dir(folder.parent)
    ticket = folder/'empty.json'
    data = json.dumps(proof, separators=(',', ':')).encode()
    if os.path.lexists(ticket):
        require(identity(ticket)[1] == hashlib.sha256(data).digest())
    else:
        save(ticket, data)
    check()


def binding(home, side, digest):
    # SQLite can rewrite the checksum seed in place during recovery.
    # Bind the file lifetime, not the changing checksum or modification time.
    s = side.lstat()
    # The target macOS Python exposes st_birthtime as seconds only.
    birth = getattr(s, 'st_birthtime', 0.0)
    require(birth > 0 and stat.S_ISREG(s.st_mode) and s.st_nlink == 1
            and s.st_uid == os.getuid() and stat.S_IMODE(s.st_mode) == 0o600)
    key = f'{s.st_dev}-{s.st_ino}-{birth}'
    return vault(home)/(key + '.bound'), key.encode() + b':' + digest.hex().encode()


def bind(home, check):
    check()
    folder = vault(home)
    private(folder)
    side = home/'selector.db-journal'
    record, data = binding(home, side, identity(folder/'empty.json')[1])
    require(not os.path.lexists(record))
    save(record, data)
    check()


def restore(home, check):
    path = home/'selector.db'
    side = home/'selector.db-journal'
    folder = vault(home)
    require(os.path.lexists(folder))
    private(folder)
    ticket = folder/'empty.json'
    require(os.path.lexists(ticket))
    proof = evidence(home, check, mark(path))
    digest = hashlib.sha256(json.dumps(proof, separators=(',', ':')).encode()).digest()
    require(identity(ticket)[1] == digest)
    record, payload = binding(home, side, digest)
    require(os.path.lexists(record) and identity(record)[1] == hashlib.sha256(payload).digest())
    sig, raw = identity(side)
    require(binding(home, side, digest) == (record, payload))
    require(sig[2] == 4616 and sig[0] == path.stat().st_dev and stat.S_IMODE(side.lstat().st_mode) == 0o600)
    data = side.read_bytes()
    require(hashlib.sha256(data).digest() == raw and proof[4][0][2] == 32768)
    require(data[:12] == bytes(12) and data[16:512] == bytes.fromhex('000000080000020000001000') + bytes(484))
    require(data[512:516] == bytes.fromhex('00000002') and data[516:-4] == path.read_bytes()[4096:8192])
    checksum = int.from_bytes(data[12:16], 'big') + sum(data[516+i] for i in range(3896, 0, -200))
    require(checksum & 0xffffffff == int.from_bytes(data[-4:], 'big'))
    save(folder/(uuid.uuid4().hex + '.journal'), data)
    require(evidence(home, check, mark(path)) == proof and identity(side) == (sig, raw))
    with closing(sqlite3.connect(path.as_uri()+'?mode=rw', uri=True, timeout=0, isolation_level=None)) as db:
        require(db.execute('pragma journal_mode').fetchone() == ('delete',))
        db.execute('begin immediate')
        require(db.execute('pragma integrity_check').fetchall() == [('ok',)])
        row, = db.execute('select phase,rev,baseline from choice')
        require(row[:2] == ('new', 0) and json.loads(row[2]) == proof[:4])
        require(db.execute('select version,epoch,gen,op,digest from head').fetchall() == [tuple(proof[3])])
        require(db.execute("select rootpage from sqlite_master where name='choice'").fetchall() == [(2,)])
        require(evidence(home, check, proof[4]) == proof and identity(side) == (sig, raw))
        require(db.execute("update choice set phase='offline',rev=1 where phase='new' and rev=0").rowcount == 1)
        db.rollback()
    require(not os.path.lexists(side) and evidence(home, check, mark(path)) == proof)
