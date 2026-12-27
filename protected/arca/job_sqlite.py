"""C2 isolated, single-owner SQLite adapter. Never infer an application path."""
import os
import re
import sqlite3
import uuid
from . import profile
from .job_state import Commit, Frozen, Image, Row, Ticket
import hashlib
import json
from .job_state import _check, Lifecycle, review_after_clear
from . import fence


class LocalLifecycle(Lifecycle):
    def __init__(self, store, validate, recover):
        def incremental(image):
            prior = getattr(self, '_state', None)
            if prior is None:
                return validate(image)
            # Only unchanged frozen objects in the same bucket are trusted.
            def changed(before, after):
                if before is after:
                    return ()
                known = set(map(id, before))
                return tuple(item for item in after if id(item) not in known)
            validate(Image(image.epoch, image.generation,
                           changed(prior.active, image.active),
                           changed(prior.history, image.history),
                           overflow=changed(prior.overflow, image.overflow),
                           releases=changed(prior.releases, image.releases),
                           deliveries=changed(prior.deliveries, image.deliveries)))
        super().__init__(store, incremental, recover)


def fingerprint(image, data, prior, cache):
    # Domain-separated header and fixed-width leaves ordered by serial.
    def pack(value):
        return json.dumps(value, separators=(',', ':')).encode('ascii')
    header = ['S5', image.epoch, image.generation, image.history_limit, len(data)]
    leaves = {k: cache[k] if prior.get(k) == row else
              hashlib.sha256(pack([k, *row])).digest() for k,row in data.items()}
    h = hashlib.sha256(pack(header))
    h.update(b''.join(map(leaves.__getitem__, sorted(leaves))))
    return h.hexdigest(), leaves

from . import shared_lock


def records(image, previous):
    out = {}
    def put(t, group, rank, status):
        out[t.serial] = (group, rank, status, t.job_id, t.kind, t.payload)
    for i, t in enumerate(image.active):
        put(t, 'a', i, '')
    for i, t in enumerate(image.releases):
        put(t, 'r', i, 'release-pending')
    for i, t in enumerate(image.deliveries):
        put(t, 'd', i, 'generated')
    for i, r in enumerate(image.history):
        put(r.ticket, 'h', i, r.status)
    # C1 only prepends or deletes overflow. Keep existing ranks, even across gaps.
    rank = 0
    for r in reversed(image.overflow):
        old = previous.get(r.ticket.serial)
        next_rank = old[1] if old and old[0] == 'o' else rank - 1
        if next_rank >= rank:
            raise Frozen('unexpected overflow order')
        rank = next_rank
        put(r.ticket, 'o', rank, r.status)
    return out


class Store:
    def __init__(self, folder, initial=None, *, reservation_gate=None, review_only=False):
        self.review_only = review_only
        self.gate = None
        if type(folder) is not shared_lock.LeaseBinding:
            raise Frozen('startup lease required')
        self.binding = folder
        self.binding.check()
        profile.published(self.binding.home)
        folder = self.binding.folder
        if (folder.parent != profile.root() or not re.fullmatch('run-[0-9a-f]{32}', folder.name)
                or folder.with_name('legacy-' + folder.name[4:]) != self.binding.home
                or folder.resolve() != folder or not folder.is_dir()):
            raise Frozen('not synthetic')
        path = folder / 'synthetic.sqlite'
        if initial is not None or self.gate is not None or reservation_gate is not None:
            raise Frozen('selected reopen only')
        from .selection import task_inventory, check_pager, preflight_writer
        from .commit_seal import Seal, begin
        journal = task_inventory(folder, allow_empty=True)
        if path.resolve()!=path or not path.is_file() or path.stat().st_nlink!=1:
            raise Frozen('bad database path')
        self.current = None
        # Wait only for SQLite to acquire its startup locks. A short reader
        # may still be draining even after we have the cooperative lease.
        mode = '?mode=ro' if review_only else '?mode=rw'
        if not review_only:
            preflight_writer(path, 0.25)
        self.db = db = sqlite3.connect(path.as_uri()+mode, uri=True,
                                        timeout=0.25, isolation_level=None)
        try:
            if review_only:
                check_pager(db)
            elif db.execute('pragma locking_mode=exclusive').fetchone() != ('exclusive',):
                raise Frozen('unverified pager')
            db.execute('pragma temp_store=memory')
            db.execute('pragma trusted_schema=OFF')
            if db.execute('pragma main.secure_delete=ON').fetchone() != (1,):
                raise Frozen('secure delete unavailable')
            if self.gate is not None:
                self.gate.attach(db)
            if self.gate is not None or initial is not None:
                raise Frozen('selected reopen only')
            home=folder.with_name('legacy-'+folder.name[4:])
            if review_only:
                # A hot journal must not be replayed by a preview. Use real
                # SQLite locking (not immutable=1), keep a single read snapshot
                # until close, and retain Seal's complete protocol checks.
                db.execute('pragma query_only=ON')
                db.execute('pragma synchronous=FULL')
                db.execute('pragma locking_mode=exclusive')
                db.execute('pragma journal_size_limit=0')
                db.execute('begin')
                db.execute('select gen from meta').fetchall()
                db.execute('pragma busy_timeout=0')
            else:
                begin(db)
            if task_inventory(folder, allow_empty=True) != journal:
                raise Frozen('journal changed')
            if journal is not None and db.execute('select gen from meta').fetchone()[0] <= 0:
                raise Frozen('unexpected journal on empty database')
            self.seal = Seal(home, self.binding.check, db)
            if (db.execute('select phase,rev from main.choice').fetchall()!=[('new',0)] or
                db.execute('select * from main.quarantine').fetchall() or
                db.execute("select 1 from main.meta where op like 'retired-%'").fetchone() or
                db.execute('select version,epoch,gen,op,digest from main.head').fetchall()!=db.execute('select version,epoch,gen,op,hash from main.meta').fetchall()):
                raise Frozen('unconfirmed task head')
            if db.execute('pragma journal_mode').fetchone() != ('delete',):
                raise Frozen('journal mode')
            if db.execute('select bound from main.policy').fetchall()!=[(2,)]:
                raise Frozen('selected binding required')
            self._source = home / profile.SNAPSHOT / 'source.json'
            self._baseline = db.execute('select baseline from main.choice where id=1').fetchone()[0]
            self._check_source()
            if not review_only:
                db.execute('commit')
        except Exception:
            db.close()
            raise

    def _check_source(self):
        from .selection import identity, legacy_inventory
        self.binding.check()
        self.seal.verify(rows=not self.db.in_transaction)
        if self._source.resolve() != self._source:
            raise Frozen('source path changed')
        # Bind each transaction to exactly the inventory approved at startup.
        conflicts = self.db.execute('select id,state,legacy from main.conflict').fetchall()
        if not conflicts:
            approved = None
        elif len(conflicts) == 1 and conflicts[0][:2] == (1, 'accepted'):
            approved = conflicts[0][2]
            if os.access(self._source.with_name('history.json'), os.W_OK):
                raise Frozen('writable legacy history')
        else:
            raise Frozen('unresolved legacy inventory')
        if legacy_inventory(self._source.parent) != approved:
            raise Frozen('legacy inventory changed')
        stamp, digest = identity(self._source)
        expected = json.loads(self._baseline)
        if (not isinstance(expected, list) or len(expected) != 4
                or expected[0] != self.binding.home.name
                or expected[1] != [list(stamp[:4]), digest.hex()]
                or self.db.execute('select phase,rev,baseline from main.choice where id=1').fetchall()
                   != [('new', 0, self._baseline)]):
            raise Frozen('source or selection changed')

    def enroll(self, gate, rows):
        # Explicit one-time synthetic bootstrap, never implicit on reopen.
        if self.gate is not None or self.current is None or self.current.generation != getattr(gate, 'initial_generation', 0):
            raise Frozen('not bootstrap')
        if self.db.execute('pragma database_list').fetchall()[0][2] != str(gate.folder / 'synthetic.sqlite'):
            raise Frozen('different task database')
        gate.attach(self.db)
        try:
            self.db.execute('begin immediate')
            gate.enroll(self.db, rows, (5,self.current.epoch,self.current.generation,self.op,self.checksum))
            if self.db.execute('update main.policy set bound=1 where bound=0').rowcount != 1:
                raise Frozen('already bound')
            if not gate._matches(rows):
                raise Frozen('legacy changed during enrollment')
            initial = fence.token(gate, (5,self.current.epoch,self.current.generation,self.op,self.checksum))
            fence.reserve(gate, initial)
            self.db.execute('commit')
            fence.advance(gate, 'pending', initial, 'ready', initial)
        finally:
            self.close()

    def insert(self, data):
        self.db.executemany('insert into items values(?,?,?,?,?,?,?)',
                            ((k, *v) for k, v in data.items()))

    def close(self):
        self.current = None
        self.db.close()

    @staticmethod
    def decode_snapshot(db):
        """Validate task records without constructing or admitting a Store."""
        version, epoch, gen, op, checksum = db.execute(
            'select version,epoch,gen,op,hash from meta where id=1').fetchone()
        if version != 5 or not op:
            raise Frozen('metadata')
        (limit,), = db.execute('select history_limit from main.policy')
        groups = {'a': [], 'h': [], 'o': [], 'r': [], 'd': []}
        data = {}
        for serial, *values in db.execute('select * from items order by bucket,rank'):
            group, rank, status, job, kind, payload = values
            ticket = Ticket(epoch, serial, job, kind, payload)
            groups[group].append(ticket if group in ('a', 'r', 'd') else Row(ticket, status))
            data[serial] = tuple(values)
        image = Image(epoch, gen, tuple(groups['a']), tuple(groups['h']), overflow=tuple(groups['o']),
                      history_limit=limit, releases=tuple(groups['r']), deliveries=tuple(groups['d']))
        _check(image)
        actual, leaves = fingerprint(image, data, {}, {})
        if actual != checksum or records(image, data) != data:
            raise Frozen('invalid rows')
        return (version,epoch,gen,op,checksum), image, data, leaves

    def _validated_snapshot(self):
        header, image, data, leaves = self.decode_snapshot(self.db)
        if self.gate is not None:
            self.gate.check(self.db, header)
        return header, image, data, leaves

    def confirm_empty_clear(self):
        """Recover only a committed clear marked by the submitting lifecycle."""
        gate = self.gate
        if gate is None or not gate.exclusive() or self.current is not None:
            raise Frozen('clear authorization')
        self.db.execute('begin exclusive')
        try:
            for schema in ('main', 'proof', 'witness', 'anchor'):
                if self.db.execute(f'pragma {schema}.integrity_check').fetchall() != [('ok',)]:
                    raise Frozen('integrity')
            header, _, data, _ = self._validated_snapshot()
            if not re.fullmatch(r'clear-v1-[0-9a-f]{32}', header[3]):
                raise Frozen('missing clear intent')
            expected_target = fence.token(gate, header)
            if data or header[2] < 1:
                raise Frozen('not an empty clear')
            with fence.connection(gate) as witness:
                if witness.execute('select * from witness').fetchall() != [(1, 'pending', expected_target)]:
                    raise Frozen('not pending')
                gate.check(self.db, header)
                if witness.execute("update witness set phase='ready' where id=1 and phase='pending' and value=?",
                                   (expected_target,)).rowcount != 1:
                    raise Frozen('witness conflict')
        finally:
            self.db.rollback()
        return self.load_confirmed()

    def load_confirmed(self):
        header, image, data, leaves = self._validated_snapshot()
        _, _, _, op, checksum = header
        if self.gate is not None:
            fence.verify(self.gate, header)
        self.leaves = leaves
        self.current, self.data, self.op, self.checksum = image, data, op, checksum
        return image

    def compare_clear(self, old, new):
        return self.compare_commit(old, new, clearing=True)

    def compare_commit(self, old, new, clearing=False):
        if self.review_only:
            raise Frozen('read-only review')
        if old is not self.current or new.epoch != old.epoch or new.generation != old.generation+1:
            return Commit.CONFLICT
        # No ordinary store operation may drop a closure or rewrite its claim,
        # even if a future caller bypasses the manager's review/ack policy.
        if old.overflow is not new.overflow or old.history is not new.history:
            retained = {r.ticket.serial:r for r in new.history + new.overflow}
            for row in old.history + old.overflow:
                if (row.status == 'interrupted' and retained.get(row.ticket.serial) != row
                        and {'installClosure','mergeClosure'} & json.loads(row.ticket.payload).keys()):
                    return Commit.CONFLICT
        # Private adapter: Lifecycle._publish has already run _check(new).
        data = records(new, self.data)
        checksum, leaves = fingerprint(new, data, self.data, self.leaves)
        removed = [(k,) for k,v in self.data.items() if data.get(k) != v]
        added = {k:v for k,v in data.items() if self.data.get(k) != v}
        if clearing and (new.active != old.active or new.releases != old.releases or new.overflow != review_after_clear(old)
                         or new.deliveries != old.deliveries
                         or new.history or new.history_limit != old.history_limit):
            return Commit.CONFLICT
        recoverable = clearing is True and old.history and not data
        self.attempt = ('clear-v1-' if recoverable else '') + uuid.uuid4().hex
        db = self.db
        try:
            db.execute('begin immediate')
            self.seal.verify(rows=True)
            self._check_source()
            if db.execute('update main.policy set history_limit=? where bound=2 and history_limit=?',
                          (new.history_limit, old.history_limit)).rowcount != 1:
                db.rollback()
                return Commit.CONFLICT
            changed = db.execute('''update meta set gen=?,op=?,hash=? where id=1 and version=5
                and epoch=? and gen=? and op=? and hash=?''',
                (new.generation,self.attempt,checksum,old.epoch,old.generation,self.op,self.checksum))
            if changed.rowcount != 1:
                db.execute('rollback')
                return Commit.CONFLICT
            if db.executemany('delete from items where serial=?', removed).rowcount != len(removed):
                db.execute('rollback')
                return Commit.CONFLICT
            self.insert(added)
            if self.gate is not None:
                self.gate.check(db, (5,old.epoch,old.generation,self.op,self.checksum),
                                (5,new.epoch,new.generation,self.attempt,checksum))
                self.gate.check(db, (5,new.epoch,new.generation,self.attempt,checksum))
                prior = fence.token(self.gate, (5,old.epoch,old.generation,self.op,self.checksum))
                target = fence.token(self.gate, (5,new.epoch,new.generation,self.attempt,checksum))
                fence.advance(self.gate, 'ready', prior, 'pending', target)
            if db.execute("""update main.head set gen=?,op=?,digest=?
                    where id=1 and version=5 and epoch=? and gen=? and op=? and digest=?
                    and (select bound from main.policy)=2
                    and exists(select 1 from main.choice where id=1 and phase='new' and rev=0)""",
                    (new.generation,self.attempt,checksum,old.epoch,old.generation,self.op,self.checksum)).rowcount!=1:
                db.rollback()
                return Commit.CONFLICT
            self._check_source()
            self.seal.commit()
            self._check_source()
            # A non-participating old writer may race the last precommit read.
            # Never report a clean result if the postcommit read disagrees.
            if self.gate is not None:
                self.gate.check(db, (5,new.epoch,new.generation,self.attempt,checksum))
                fence.advance(self.gate, 'pending', target, 'ready', target)
        except (sqlite3.Error, OSError, ValueError, Frozen) as exc:
            self.error = getattr(exc, "sqlite_errorname", "SQLITE_ERROR")
            self.close()
            return Commit.UNKNOWN
        self.leaves = leaves
        self.current, self.data, self.op, self.checksum = new, data, self.attempt, checksum
        return Commit.DURABLE


def create_empty(home, *, rows=(), restored=None):
    from contextlib import closing
    from .selection import _locked, check_pager
    with shared_lock.shared_lock(home) as check:
        folder=home.with_name('run-'+home.name[7:])
        import os
        if any(os.path.lexists(p) for p in (folder,home/'selector.db',home/'commit.seal')) or any(home.glob('selector.db-*')):
            raise Frozen('initialization already reserved')
        folder.mkdir(mode=0o700)
        path=folder/'synthetic.sqlite'
        os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        epoch = uuid.uuid4().hex
        history = tuple(Row(Ticket(epoch, len(rows)-i, item['id'], item['kind'], payload), item['status'])
                        for i,(item,payload) in enumerate(rows))
        initial=Image(epoch,len(history),history=history)
        if restored is not None:
            from . import compat
            if (rows or compat.receipt(home)['schema'] != 'synthetic-restore-v1'
                    or restored.active or restored.releases):
                raise Frozen('invalid restore seed')
            initial = restored
            epoch = initial.epoch
        _check(initial)
        if history or restored is not None:
            from .jobs import JobManager
            JobManager._validate_image(initial)
        data=records(initial,{})
        with closing(sqlite3.connect(path.as_uri()+'?mode=rw',uri=True,isolation_level=None)) as db:
            db.execute('pragma synchronous=FULL')
            db.execute('begin exclusive')
            db.execute('create table policy(bound integer primary key check(bound=2), history_limit integer not null check(history_limit between 0 and 40)) strict')
            db.execute('insert into policy values(2,?)', (initial.history_limit,))
            db.execute('create table meta(id integer primary key check(id=1), version integer, epoch text, gen integer, op text, hash text) strict')
            db.execute('create table items(serial integer primary key, bucket text, rank integer, status text, job text unique, kind text, payload text, unique(bucket,rank)) strict')
            db.executemany('insert into items values(?,?,?,?,?,?,?)', ((k,*v) for k,v in data.items()))
            db.execute('insert into meta values(1,5,?,?,?,?)',(epoch,initial.generation,uuid.uuid4().hex,fingerprint(initial,data,{}, {})[0]))
            check()
            db.commit()
        with closing(sqlite3.connect(path.as_uri()+'?mode=ro',uri=True)) as db:
            check_pager(db)
            if (db.execute('pragma integrity_check').fetchall()!=[('ok',)] or
                    db.execute('select * from items order by serial').fetchall()!=sorted((k,*v) for k,v in data.items()) or
                    db.execute('select version,epoch,gen,hash from meta').fetchall()!=[(5,epoch,initial.generation,fingerprint(initial,data,{}, {})[0])] or
                    (restored is not None and Store.decode_snapshot(db)[1] != restored)):
                raise Frozen('seed verification failed')
        return _locked(home,check,'seed',expect=initial.generation)
