"""I01 synthetic single-database selection; never adopt an existing profile."""
import json, sqlite3, stat, os
from contextlib import closing
import hashlib



def identity(path):
    with open(path, 'rb', opener=lambda p,f: os.open(p,f|os.O_NOFOLLOW|os.O_NONBLOCK)) as stream:
        def signature(s):
            if not stat.S_ISREG(s.st_mode) or s.st_uid != os.getuid() or s.st_nlink != 1 or s.st_mode & 0o077:
                raise Frozen('unsafe file')
            return s.st_dev,s.st_ino,s.st_size,s.st_mtime_ns,s.st_ctime_ns
        before = signature(os.fstat(stream.fileno()))
        digest = hashlib.file_digest(stream, 'sha256').digest()
        if before != signature(os.fstat(stream.fileno())) or before != signature(path.lstat()):
            raise Frozen('changed while reading')
        return before,digest



from arca.shared_lock import shared_lock
from arca.job_state import Frozen


def empty_journal(path):
    journal = path.with_name(path.name + '-journal')
    try:
        s = journal.lstat()
    except FileNotFoundError:
        return None
    if (not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_size != 0
            or s.st_uid != os.getuid() or stat.S_IMODE(s.st_mode) != 0o600
            or s.st_dev != path.lstat().st_dev):
        raise Frozen('unsafe journal')
    return s.st_dev, s.st_ino, s.st_mtime_ns, s.st_ctime_ns


def task_inventory(folder, *, allow_empty):
    names = {p.name for p in folder.iterdir()}
    if names == {'synthetic.sqlite'}:
        return None
    if allow_empty and names == {'synthetic.sqlite', 'synthetic.sqlite-journal'}:
        token = empty_journal(folder/'synthetic.sqlite')
        if token is not None:
            return token
    raise Frozen('inventory')


def check_pager(db):
    # Must precede *any* pager access. On the bundled SQLite, even mode=ro
    # with query_only can create WAL/SHM before a late journal_mode check.
    # Exclusive locking selects the no-shared-memory path. A read-only
    # connection cannot create the WAL there. Do not use immutable=1 or
    # open/close a raw fd: another thread may hold POSIX locks on this inode.
    if db.execute('pragma locking_mode=exclusive').fetchone() != ('exclusive',):
        raise Frozen('unverified pager')
    db.execute('pragma trusted_schema=OFF')
    db.execute('pragma query_only=ON')
    try:
        mode = db.execute('pragma journal_mode').fetchone()
    except sqlite3.OperationalError as exc:
        if getattr(exc, 'sqlite_errorcode', None) != sqlite3.SQLITE_IOERR_LOCK:
            raise
        raise Frozen('unverified pager') from exc
    if mode != ('delete',):
        raise Frozen('unverified pager')


def preflight_writer(path, timeout):
    # A writable connection could create even an exclusive WAL. Screen the
    # stopped store under the cooperative lease before opening it for writes.
    # This does not exclude a nonparticipant changing the file between opens.
    with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=timeout,
                                 isolation_level=None)) as probe:
        check_pager(probe)


def legacy_inventory(support):
    names={p.name for p in support.iterdir()}
    if names=={'source.json','instance.lock'}:
        return None
    if names!={'source.json','instance.lock','history.json'}:
        raise Frozen('inventory')
    sig,digest=identity(support/'history.json')
    return json.dumps([sig[:4],digest.hex()])


def select(home, action, barrier=None):
    if action not in ('inspect','rollback'):
        raise ValueError('unsupported transition')
    with shared_lock(home) as check:
        return _locked(home,check,action,barrier)


def review_history(home, *, keep_new=False, expect=None):
    """Synthetic only. Review an exact frozen conflict, never import old rows."""
    if keep_new is False and expect is None:
        action='preview'
    elif keep_new is True and type(expect) is str and expect:
        action='confirm'
    else:
        raise Frozen('explicit decision required')
    with shared_lock(home) as check:
        return _locked(home,check,action,expect=expect)


def refresh_history(home):
    """Re-inventory only. Never accept a changed file on behalf of the user."""
    with shared_lock(home) as check:
        return _locked(home,check,'refresh')


def _locked(home,check,action,barrier=None,*,expect=None):
    from .profile import published, SNAPSHOT
    if action != 'seed':
        published(home)
    folder = home.with_name('run-'+home.name[7:])
    support = home/SNAPSHOT
    from .commit_seal import Seal, begin, digest, key as file_key
    path = folder/'synthetic.sqlite'
    if folder.resolve()!=folder or not folder.is_dir() or folder.stat().st_mode & 0o077:
        raise Frozen('unsafe root')
    # Check before SQLite can touch an untrusted rollback journal. After BEGIN
    # our own writes create a journal; re-check the inventory on COMMIT.
    allow_empty = action in ('inspect', 'rollback')
    journal = task_inventory(folder, allow_empty=allow_empty)
    key = file_key(path)
    if not path.stat().st_size:
        raise Frozen('incomplete initialization')
    def inode():
        return file_key(path)
    history_unstable = False
    def inventory():
        nonlocal history_unstable
        try:
            return legacy_inventory(support)
        except (Frozen, OSError):
            history_unstable = True
            raise
    accepted=None
    def snapshot():
        check()
        if folder.resolve()!=folder or not folder.is_dir() or folder.stat().st_mode & 0o077:
            raise Frozen('unsafe root')
        if inode()!=key:
            raise Frozen('task replaced')
        if not db.in_transaction:
            # The exclusive connection retains its own truncated journal until
            # close, including during seed. Admission above is still strict.
            task_inventory(folder, allow_empty=True)
        nonlocal history_unstable
        if inventory()!=accepted:
            history_unstable = True
            raise Frozen('inventory')
        def stamp(p):
            signature,digest=identity(p)
            # ctime varies even on untouched payloads across processes.
            # identity still checks it during each individual read.
            return [list(signature[:4]),digest.hex()]
        source=stamp(support/'source.json')
        file=[list(key),digest(db,task_only=True)]
        header,=db.execute('select version,epoch,gen,op,hash from meta')
        if journal is not None and header[2] <= 0 and not retired_receipt:
            raise Frozen('unexpected journal on empty database')
        return [home.name,source,file,list(header)]
    retired_receipt=False
    preflight_writer(path, 0.2)
    with closing(sqlite3.connect(path.as_uri()+'?mode=rw',uri=True,timeout=0.2,isolation_level=None)) as db:
        db.execute('pragma trusted_schema=OFF')
        db.execute('pragma temp_store=memory')
        begin(db)
        if inode()!=key or task_inventory(folder,allow_empty=allow_empty)!=journal:
            raise Frozen('journal changed')
        seal=Seal(home,check,db,seed=action=='seed')
        if action=='seed':
            db.execute('create table choice(id integer primary key check(id=1), phase text not null, rev integer not null, baseline text not null) strict')
            seed=snapshot()
            if seed[3][2]!=expect:raise Frozen('unexpected seed generation')
            db.execute("insert into choice values(1,'new',0,?)",(json.dumps(seed),))
            db.execute('create table head(id integer primary key check(id=1),version integer,epoch text,gen integer,op text,digest text) strict')
            db.execute('insert into head values(1,?,?,?,?,?)',seed[3])
            db.execute('create table conflict(id integer primary key check(id=1),state text not null, evidence text not null, legacy text not null) strict')
            db.execute('create table prior(seq integer primary key, evidence text not null unique, legacy text not null) strict')
            db.execute('create table superseded(seq integer primary key, evidence text not null unique) strict')
            db.execute('create table quarantine(id integer primary key check(id=1),phase text not null,rev integer not null,reason text not null,rescan integer not null check(rescan in (0,1)),head text not null) strict')
        rows=db.execute('select id,phase,rev,baseline from choice').fetchall()
        conflicts=db.execute('select id,state,evidence,legacy from conflict').fetchall()
        previous = db.execute('select seq,evidence from prior order by seq desc limit 1').fetchone()
        last = db.execute('select seq,evidence from superseded order by seq desc limit 1').fetchone()
        has_quarantine=db.execute("select 1 from sqlite_master where type='table' and name='quarantine'").fetchone()
        quarantine=db.execute('select phase,rev,reason,rescan,head from quarantine').fetchall() if has_quarantine else []
        def anchor():
            return json.dumps([key,rows[0][3],db.execute('select * from head').fetchall(),conflicts,previous,last])
        def evidence(parent=previous, *, legacy=None, revision=last):
            check()
            if key!=inode() or not accepted or inventory()!=accepted:
                raise Frozen('changed conflict')
            snap=snapshot()
            baseline=json.loads(rows[0][3])
            head=db.execute('select version,epoch,gen,op,digest from head').fetchall()
            if (head!=[tuple(snap[3])] or snap[:2]!=baseline[:2] or
                snap[2][0][:2]!=baseline[2][0][:2] or snap[3][:2]!=baseline[3][:2] or
                snap[3][2]<=0 or (snap!=baseline and snap[3][2]<=baseline[3][2]) or inventory()!=accepted):
                raise Frozen('unconfirmed conflict')
            return hashlib.sha256(json.dumps([key,rows[0][3],snap,legacy or accepted,parent,revision]).encode()).hexdigest()
        def stage_decision():
            nonlocal accepted
            accepted=inventory()
            if conflicts and accepted == conflicts[0][3]:
                raise Frozen('unchanged history')
            parent = ((previous[0] + 1 if previous else 1, conflicts[0][2])
                      if conflicts else previous)
            ticket=evidence(parent)
            if conflicts:
                if db.execute('select id,state,evidence,legacy from conflict').fetchall()!=conflicts:
                    raise Frozen('decision changed')
                db.execute('insert into prior values(?,?,?)',(*parent,conflicts[0][3]))
                db.execute('delete from prior where seq<=?',(parent[0]-8,))
                db.execute("update conflict set state='pending',evidence=?,legacy=? where id=1",(ticket,accepted))
            else:
                db.execute("insert into conflict values(1,'pending',?,?)",(ticket,accepted))
            return ticket
        if quarantine:
            # A failed observation isn't approval to ignore an inconsistent pair.
            # Only an explicit offline refresh can turn history-only drift into
            # a *pending* decision. Retirement and damaged stores stay sealed.
            if (action!='refresh' or len(rows)!=1 or rows[0][:3]!=(1,'hold',0)
                    or len(quarantine)!=1 or quarantine[0][:2]!=('new',0)
                    or quarantine[0][3:]!=(1,anchor())
                    or (conflicts and (len(conflicts)!=1 or conflicts[0][:2]!=(1,'accepted')))):
                raise Frozen('persistent hold')
            ticket=stage_decision()
            if db.execute('delete from quarantine where id=1').rowcount!=1:
                raise Frozen('quarantine changed')
            seal.commit()
            db.close()
            if key!=inode() or _locked(home,check,'preview')!=ticket:
                raise Frozen('changed after refresh')
            return ticket
        if action in ('preview','confirm','refresh','history-preview','history-keep-new'):
            if (len(rows)!=1 or rows[0][:3]!=(1,'hold',0) or len(conflicts)!=1 or
                conflicts[0][:2]!=(1,'pending')):
                raise Frozen('no pending history decision')
            _,_,ticket,accepted=conflicts[0]
            if action=='refresh':
                old=accepted
                accepted=inventory()
                # Reconstruct the prior ticket against today's non-history inputs.
                if evidence(legacy=old)!=ticket:
                    raise Frozen('stale evidence')
                if old==accepted:
                    return ticket
                revision=(last[0]+1 if last else 1,ticket)
                replacement=evidence(revision=revision)
                db.execute('insert into superseded values(?,?)',revision)
                db.execute('delete from superseded where seq<=?',(revision[0]-8,))
                if db.execute("update conflict set evidence=?,legacy=? where id=1 and state='pending' and evidence=?",
                              (replacement,accepted,ticket)).rowcount!=1 or evidence(revision=revision)!=replacement:
                    raise Frozen('concurrent refresh')
                seal.commit()
                db.close()
                if key!=inode() or _locked(home,check,'preview')!=replacement:
                    raise Frozen('changed after refresh')
                return replacement
            if evidence()!=ticket:
                raise Frozen('stale evidence')
            if action=='preview':
                return ticket
            if action in ('history-preview','history-keep-new'):
                from .recovery_cli import history_summary
                summary = history_summary(home, db, ticket, accepted)
                if action == 'history-preview':
                    return summary
                if expect != summary['digest']:
                    raise Frozen('stale history review')
                expect = ticket
            if expect!=ticket:
                raise Frozen('stale decision')
            if os.access(support/'history.json', os.W_OK):
                raise Frozen('writable legacy history')
            db.execute("update conflict set state='accepted' where id=1")
            db.execute("update choice set phase='new' where id=1")
            if evidence()!=ticket:
                raise Frozen('changed during decision')
            seal.commit()
            db.close()
            # A non-cooperating legacy writer can replace history at COMMIT.
            # Reopen under the same lease; inspect persists hold on drift.
            if key != inode() or _locked(home, check, 'inspect') != ('new', 0):
                raise Frozen('selection changed after confirmation')
            return 'accepted'
        if conflicts:
            if len(conflicts)==1 and conflicts[0][:2]==(1,'accepted'):
                accepted=conflicts[0][3]
                if os.access(support/'history.json', os.W_OK):
                    raise Frozen('writable legacy history')
            else:
                raise Frozen('persistent hold')
        if len(rows)==1 and rows[0][:3] in ((1,'hold',0),(1,'hold',1)):
            raise Frozen('persistent hold')
        if len(rows)!=1 or rows[0][:3] not in ((1,'new',0),(1,'offline',1)):
            raise Frozen('invalid selection')
        _,phase,rev,baseline=rows[0]
        # A crash just after sealing retirement may retain a zero-byte journal.
        # This is an offline-only state, never permission to start a Store.
        retired_receipt = (phase=='offline' and rev==1 and not conflicts and
                           db.execute("select gen,op from meta where id=1 and gen=0 and op glob 'retired-*'").fetchone() is not None)
        if journal is not None and (phase!='new' or conflicts) and not retired_receipt:
            raise Frozen('unexpected journal')
        def verify():
            nonlocal accepted
            check()
            if key!=inode():
                raise Frozen('selector replaced')
            try:
                snap=snapshot()
                original=json.loads(baseline)
                head=db.execute('select version,epoch,gen,op,digest from head where id=1').fetchone()
                if (head and list(head)==snap[3] and snap[:2]==original[:2]
                    and snap[2][0][:2]==original[2][0][:2] and snap[3][:2]==original[3][:2]
                    and (snap==original or (phase=='new' and snap[3][2]>original[3][2]))):
                    return
                reason='drift'
            except (Frozen,OSError) as exc:
                reason=str(exc)
            if action=='seed':
                raise Frozen(reason)
            # Do not commit a tentative rollback to record the failure.
            if committed:
                db.execute('begin immediate')
            else:
                db.execute('rollback to verified')
            check()
            if key!=inode():
                raise Frozen('selector replaced')
            expected=rows[0] if not committed else (1,phase,rev,baseline)
            if db.execute('select id,phase,rev,baseline from choice').fetchall()!=[expected]:
                raise Frozen('selection changed')
            pending=False
            can_review = history_unstable and action=='inspect' and expected[:3]==(1,'new',0)
            if can_review and reason=='inventory':
                db.execute('savepoint decision')
                try:
                    stage_decision()
                except (Frozen,OSError):
                    db.execute('rollback to decision')
                else:
                    pending=True
            if not pending:
                code=reason if reason in ('inventory','drift','changed while reading','unsafe file','journal changed') else 'unverified'
                db.execute('insert into quarantine values(1,?,?,?,?,?)',(*expected[1:3],code,int(can_review),anchor()))
            if db.execute("update choice set phase='hold' where id=1").rowcount!=1:
                raise Frozen('hold conflict')
            check()
            seal.commit()
            raise Frozen(reason)
        db.execute('savepoint verified')
        committed=False
        verify()
        if action=='rollback' and phase=='new':
            if snapshot()!=json.loads(baseline) or json.loads(baseline)[3][2]!=0:
                raise Frozen('rollback would discard writes')
            import uuid
            old=json.loads(baseline)[3][3]
            op='retired-'+uuid.uuid4().hex
            if db.execute('select 1 from items limit 1').fetchone() is not None:
                raise Frozen('rollback would discard writes')
            for table in ('meta','head'):
                if db.execute('update '+table+' set op=? where id=1 and gen=0 and op=?',(op,old)).rowcount!=1:
                    raise Frozen('retirement conflict')
            baseline=json.dumps(snapshot())
            if db.execute("update choice set phase='offline',rev=1,baseline=? where id=1 and phase='new' and rev=0",(baseline,)).rowcount!=1:
                raise Frozen('conflict')
            phase,rev='offline',1
            if barrier:barrier('before')
        verify()
        seal.commit()
        committed=True
        if barrier:barrier('after')
        verify()
        return phase,rev
