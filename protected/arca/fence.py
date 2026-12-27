"""Synthetic separate transaction domain, same volume. Never auto-repair."""
import hashlib
import json
import sqlite3
from contextlib import closing, contextmanager
from .job_state import Frozen


def token(gate, header):
    return hashlib.sha256(json.dumps([gate.source_id, header]).encode()).hexdigest()


@contextmanager
def connection(gate, create=False):
    root = gate.folder.parent.parents[3] / 'state'
    path = root / (gate.folder.name + '.sqlite')
    if not gate.exclusive() or root.resolve() != root or root.stat().st_mode & 0o077:
        raise ValueError('unsafe witness')
    if create:
        path.open('xb').close()
    gate._file(path)
    with closing(sqlite3.connect(path.as_uri()+'?mode=rw', uri=True, timeout=0.2)) as db:
        db.execute('pragma synchronous=FULL')
        db.execute('begin immediate')
        yield db
        if not gate.exclusive():
            raise ValueError('lease lost')
        db.commit()


def external(run, before, after):
    raise ValueError('authority unavailable')


def reserve(gate, value):
    external(gate.folder.name, None, ['pending',value])
    with connection(gate, True) as db:
        db.execute('create table witness(id integer primary key check(id=1), phase text, value text) strict')
        db.execute("insert into witness values(1,'pending',?)", (value,))


def advance(gate, phase, old, next_phase, new):
    if next_phase == 'pending':
        external(gate.folder.name, [phase,old], [next_phase,new])
    with connection(gate) as db:
        if db.execute('update witness set phase=?,value=? where id=1 and phase=? and value=?',
                      (next_phase,new,phase,old)).rowcount != 1:
            raise ValueError('witness conflict')
    if next_phase == 'ready':
        external(gate.folder.name, [phase,old], [next_phase,new])
        # Both commits may already be durable. Do not undo or retry them
        # if the lease changed while waiting for remote confirmation.
        if not gate.exclusive():
            raise ValueError('lease lost after confirmation')


def verify(gate, header):
    with connection(gate) as db:
        if db.execute('select * from witness').fetchall() != [(1,'ready',token(gate,header))]:
            raise Frozen('unconfirmed witness')
    try:
        external(gate.folder.name, ['ready',token(gate,header)], None)
    except (OSError, ValueError) as exc:
        raise Frozen('external generation unavailable or stale') from exc
