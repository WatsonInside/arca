"""Offline logical checkpoints of stopped, selected I01 stations only.

The digest comes from the separate preview, not a file in the incoming set.
No same-user authenticity guarantee. A failed attempt is never resumed,
removed or promoted. Data/selection is the sole final publication point.
"""
from contextlib import closing, contextmanager, ExitStack
from dataclasses import asdict, replace, dataclass, field
import hashlib
import errno
import fcntl
import json
import os
from pathlib import Path
import re
from .capacity import available
import sqlite3
import stat
import uuid

from . import compat, delivery, first_run, layout, profile, receipt, volume_delivery
from .first_preserve import directory, identity, load, save, Hold
from .job_sqlite import Store
from .job_state import Image, Row, Ticket, Refused, _check
from .jobs import JobManager, _pack
from .layout import private, require
from .rollback_ticket import save as persist, sync_dir
from .shared_lock import LeaseBinding, shared_lock

MAX_DOC = 8 << 20
MAX_COUNT = 8192
SALVAGE = r'salvage-[0-9a-f]{32}'
TX = r'[a-f0-9]{12}-[a-f0-9]{32}'
VAULT = rf'vault-{TX}'
EVIDENCE = rf'(?:unwritten-{TX}\.pending|retained-{TX}\.json|receipt-{TX}-(?:staging|switching|cleanup)\.json)'
OUTPUT = r'output-[0-9a-f]{32}'
CODE = r'point-[0-9a-f]{32}'
HASH = r'[0-9a-f]{64}'
SLOT = profile.LEGACY_SLOT


def sha(data):
    return hashlib.sha256(data).hexdigest()


def reserve(root, size):
    # Separate image and backing-store floors; allow SQLite journal, metadata
    # and rewritten manifests as well as the payload. ENOSPC still fails shut.
    budget = (64 << 20) + 3 * size
    if available(root) <= budget:
        raise OSError(errno.ENOSPC, 'reserve')


@dataclass(frozen=True)
class Blob:
    size: int
    digest: str
    root: Path = field(compare=False)
    key: str = field(compare=False)
    stamp: tuple = field(compare=False)

    def transfer(self, parent, leaf):
        with ExitStack() as stack:
            fd = os.open(self.root, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
            stack.callback(os.close, fd)
            require(os.path.samestat(private(self.root), os.fstat(fd)))
            parts = Path(self.key).parts
            for part in parts[:-1]:
                fd = stack.enter_context(directory(fd, part))
            out = os.open(leaf, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=parent)
            f = stack.enter_context(os.fdopen(out, 'wb'))
            actual = stream(fd, parts[-1], self.root, self.key, f)
            require(actual == self and actual.stamp == self.stamp)
            f.flush(); os.fsync(out)
            require(os.path.samestat(os.fstat(out), os.stat(leaf, dir_fd=parent, follow_symlinks=False)))


def stream(fd, leaf, root, key, sink=None):
    before = os.stat(leaf, dir_fd=fd, follow_symlinks=False)
    require(stat.S_ISREG(before.st_mode) and before.st_uid == os.getuid() and before.st_nlink == 1
            and stat.S_IMODE(before.st_mode)==0o600 and before.st_dev==os.fstat(fd).st_dev)
    stamp = identity(before)
    h = hashlib.sha256()
    with os.fdopen(os.open(leaf, os.O_RDONLY|os.O_NONBLOCK|os.O_NOFOLLOW, dir_fd=fd), 'rb') as f:
        require(identity(os.fstat(f.fileno())) == stamp)
        left = before.st_size
        while left:
            chunk = f.read(min(1<<20, left))
            require(chunk)
            h.update(chunk)
            if sink is not None:
                require(sink.write(chunk) == len(chunk))
            left -= len(chunk)
        require(not f.read(1) and identity(os.fstat(f.fileno())) == stamp)
    require(identity(os.stat(leaf, dir_fd=fd, follow_symlinks=False)) == stamp)
    return Blob(before.st_size,h.hexdigest(),root,key,stamp)


def fingerprint(b):
    return [b.size,b.digest] if isinstance(b,Blob) else [len(b),sha(b)]


def member(fd, leaf, root, key, logical):
    p = relative(logical)
    # Only protocol records used by the delivery verifier need decoding.
    if (re.fullmatch(OUTPUT,p.parts[0]) and ((len(p.parts)==3 and p.parts[1].startswith('.arca-') and p.name==receipt.MARK)
            or (len(p.parts)==2 and p.name.startswith('.arca-reviewed-')))):
        data, st = load(fd, leaf, MAX_DOC if p.name==receipt.MARK else 512)
        require(stat.S_IMODE(st.st_mode)==0o600)
        return data
    return stream(fd,leaf,root,key)


def names(folder, limit=MAX_COUNT):
    private(folder)
    result = set()
    with os.scandir(folder) as entries:
        for entry in entries:
            require(len(result) < limit and entry.name not in result)
            result.add(entry.name)
    return result


def settings(raw):
    prefs = compat.decode(raw)
    normalized, skipped = compat.preferences(prefs)
    require(not skipped and compat.encode(normalized) == compat.encode(prefs))
    return prefs


def validate(image):
    _check(image)
    JobManager._validate_image(image)
    require(not image.active and not image.releases)
    for row in image.history + image.overflow:
        doc = compat.decode(row.ticket.payload.encode())
        # A closure or installation intent needs its own incident evidence.
        require(not {'installClosure','mergeClosure','installIntent','exchangePlan','stageHints'} & doc.keys()
                and not doc['item'].get('publishPending'))


def unpack(doc):
    def row(r):
        return Row(Ticket(**r['ticket']), r['status'])
    image = Image(doc['epoch'], doc['generation'], history=tuple(map(row, doc['history'])),
                  overflow=tuple(map(row, doc['overflow'])), history_limit=doc['history_limit'],
                  deliveries=tuple(Ticket(**t) for t in doc['deliveries']))
    require(compat.encode(asdict(image)) == compat.encode(doc))
    validate(image)
    return image


def relative(name):
    p = Path(name)
    require(not p.is_absolute() and str(p) == name and 1 <= len(p.parts) <= 32
            and '..' not in p.parts and '\0' not in name and '.arca-import-pending' not in p.parts)
    if re.fullmatch(SALVAGE,p.parts[0]):
        require(len(p.parts)<=3 and (len(p.parts)==1 or p.parts[1] in ('old','new','partial')))
    elif re.fullmatch(VAULT,p.parts[0]):
        # Archive publication reserves a private flat vault even if interrupted
        # before moving the first original. Preserve its empty directory too.
        require(len(p.parts)<=2)
    else:
        require(p.parts[0]=='Fixtures' or re.fullmatch(OUTPUT,p.parts[0]) or
                (p.parent==SLOT and re.fullmatch(EVIDENCE,p.name)))
    return p


def evidence(content, image):
    # These are inert records. Never open old absolute paths or reinstall a journal.
    groups = {}
    for key,v in content.items():
        p=relative(key)
        if re.fullmatch(VAULT,p.parts[0]):
            require((v is None)==(len(p.parts)==1))
        if p.parent==SLOT:
            require(v is not None and (fingerprint(v)[0]==0 if p.name.endswith('.pending')
                                        else 0<fingerprint(v)[0]<=1048576))
        if re.fullmatch(SALVAGE,p.parts[0]):
            require((v is None)==(len(p.parts)<3))
            g=groups.setdefault(p.parts[0],set())
            if len(p.parts)==2: g.add(p.name)
    for g in groups.values(): require(g in ({'old','new'},{'old','partial'}))
    for row in image.history+image.overflow:
        doc=compat.decode(row.ticket.payload.encode())
        if 'resolution' not in doc or 'overwritePlan' not in doc: continue
        decision=doc['resolution']; tx=doc['overwritePlan']['id']
        require(row.status=='interrupted' and decision['transaction']==tx and re.fullmatch(TX,tx))
        if decision['direction']=='forward':
            require(groups.get(decision['export'])=={'old','new'})
        else:
            require(decision['direction']=='keep-originals' and {'old','partial'} in groups.values())
        stamps=doc.get('overwriteReceipts',{}).get('records',[])
        for i,stamp in enumerate(stamps):
            name = ('retained-'+tx+'.json' if i==len(stamps)-1 else
                    'receipt-'+tx+'-'+('staging','switching','cleanup')[i]+'.json')
            require(fingerprint(content[str(SLOT/name)])==[stamp[2],stamp[-1]])


def data_tree(app):
    # No tokens, diagnostic files, WebKit state or original donor bytes.
    # Refuse unfamiliar durable state rather than silently omitting it.
    roots = []
    for n in names(app):
        if n == 'Fixtures' or re.fullmatch(OUTPUT, n) or re.fullmatch(SALVAGE,n) or re.fullmatch(VAULT,n):
            roots.append(n)
        elif re.fullmatch(r'port-[a-f0-9]{32}\.json', n):
            compat.regular((app/n).lstat())
        else:
            require(n == 'Library' or re.fullmatch('rules-[a-z0-9_]{8}', n))
            private(app/n)
    require('Fixtures' in roots)
    require(names(app/'Library') <= {'Application Support', 'WebKit'})
    require(names(app/SLOT.parent) == {'Arca'})
    support = app/SLOT
    files = names(support)
    extra = files-{'settings.json','archive-txns'}
    require('settings.json' in files and all(re.fullmatch(EVIDENCE,n) for n in extra))
    if 'archive-txns' in files:
        require(not names(support/'archive-txns'))
    prefs = settings(compat.read(support/'settings.json', 262144))
    content = {}
    with ExitStack() as stack:
        fd = os.open(support,os.O_DIRECTORY|os.O_RDONLY|os.O_NOFOLLOW)
        stack.callback(os.close,fd)
        require(os.path.samestat(private(support),os.fstat(fd)))
        for n in extra:
            content[str(SLOT/n)] = stream(fd,n,app,str(SLOT/n))
    def walk(fd, path):
        require(len(content) < MAX_COUNT)
        relative(path)
        content[path] = None
        before = identity(os.fstat(fd))
        with os.scandir(fd) as entries:
            for entry in entries:
                require(len(content) < MAX_COUNT)
                key = path + '/' + entry.name
                relative(key)
                if entry.is_dir(follow_symlinks=False):
                    with directory(fd, entry.name) as child:
                        walk(child, key)
                else:
                    content[key] = member(fd, entry.name, app, key, key)
        require(identity(os.fstat(fd)) == before)
    fd = os.open(app, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        for name in roots:
            with directory(fd, name) as child:
                walk(child, name)
    finally:
        os.close(fd)
    return prefs, content


def paths(ticket, app):
    doc = delivery.validate(ticket)
    target = Path(doc['item']['outputs'][0])
    require(target.parent.parent == app and re.fullmatch(OUTPUT, target.parent.name))
    folder = doc['preservation']['folder'] if 'volumeSet' in doc else doc['item']['stage']
    return doc, target, target.parent/folder


def audit_deliveries(image, app, content):
    marks = set()
    for ticket in image.deliveries:
        doc, target, folder = paths(ticket, app)
        mark = str((folder/receipt.MARK).relative_to(app))
        require(mark in content and mark not in marks and delivery.inspect(ticket)['matched'])
        marks.add(mark)
    # Each reserved top-level entry must belong to exactly one live ticket
    # or a complete, explicitly reviewed and now inert preservation set.
    found, expected = set(), set()
    for key, value in content.items():
        p = relative(key)
        if p.parts[0] == 'Fixtures' or len(p.parts) != 2 or not p.name.startswith('.arca-'):
            continue
        if p.name.startswith('.arca-reviewed-'):
            found.add(key)
        elif str(p/receipt.MARK) not in marks:
            require(value is None)
            expected.add(delivery.audit_kept(content, p, fingerprint=fingerprint))
    require(found == expected)


def capture(home, store):
    root = home.parent
    require(first_run.selected_home(root) == home)
    folder = store.binding.folder
    app = compat.app_home(home)
    members = names(root)
    donors = {n for n in members if re.fullmatch('donor-[0-9a-f]{32}', n)}
    if 'cleanup-private' in members:
        tmp = root/'cleanup-private'
        before = private(tmp)
        require(before.st_dev == private(root).st_dev and not names(tmp) and identity(before) == identity(private(tmp)))
        members.remove('cleanup-private')
    require(members - donors == {'started','selection',home.name,app.name,folder.name})
    require(not donors or compat.receipt(home)['schema'] == 'synthetic-copy-v1')
    for n in donors:
        private(root/n)
    require(names(folder) == {'synthetic.sqlite'} and names(home) == {'snapshot','Library','ready','commit.seal'})
    require(names(home/'snapshot') == {'source.json','instance.lock'} and
            names(home/'Library') == {'Application Support'} and names(home/SLOT.parent) == {'Arca'})
    image = store.load_confirmed()
    validate(image)
    baseline = json.loads(store._baseline)
    require(baseline[2][0] == list(store.seal.task_key) and baseline[3][:2] == [5,image.epoch]
            and 0 <= baseline[3][2] <= image.generation)
    if baseline[3][2] == image.generation:
        from .commit_seal import digest
        require(baseline[2][1] == digest(store.db, task_only=True) and
                baseline[3][3:] == [store.op,store.checksum])
    prefs, content = data_tree(app)
    evidence(content,image)
    audit_deliveries(image, app, content)
    store._check_source()
    store.seal.verify(rows=True)
    require(first_run.selected_home(root) == home)
    entries = {k:None if b is None else fingerprint(b) for k,b in content.items()}
    raw = compat.encode(dict(schema='i01-point-v1', source=str(app),
                             seal=store.seal.value.decode('ascii'), image=asdict(image),
                             settings=prefs, entries=entries))
    require(len(raw) <= MAX_DOC)
    return raw, content


@contextmanager
def station_fd():
    require(layout.PACKAGED and layout.DATA == profile.root())
    station = layout.DATA.parent
    info = private(station)
    fd = os.open(station, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        require(os.path.samestat(info, os.fstat(fd)))
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield fd
        require(os.path.samestat(private(station), os.fstat(fd)))
    finally:
        os.close(fd)


def blobs(content):
    return {f'part-{i:04}':(k,content[k]) for i,k in enumerate(sorted(content)) if content[k] is not None}


def receipt_bytes(code, token):
    return ('i01-point-v1 ' + code + ' ' + token + '\n').encode('ascii')


def read_point(station, code, token, *, committed=True):
    require(re.fullmatch(CODE, code) and re.fullmatch(HASH, token))
    with directory(station, code) as fd:
        def read(n, bound):
            b, st = load(fd, n, bound)
            require(stat.S_IMODE(st.st_mode) == 0o600)
            return b
        if committed:
            require(read('complete', 256) == receipt_bytes(code, token))
        raw = read('manifest', MAX_DOC)
        require(sha(raw) == token)
        doc = compat.decode(raw)
        require(compat.encode(doc) == raw and doc['schema'] == 'i01-point-v1'
                and set(doc) == {'schema','source','seal','image','settings','entries'}
                and re.fullmatch('R' + HASH, doc['seal']))
        entries = doc['entries']
        require(type(entries) is dict and len(entries) <= MAX_COUNT and entries['Fixtures'] is None)
        for name in entries:
            p = relative(name)
            if p.parent==SLOT:
                require(entries[name] is not None)
            else:
                require(entries[name] is None if len(p.parts)==1 else entries[str(p.parent)] is None)
        parts = blobs(entries)
        expected = {'manifest',*parts}
        if committed:
            expected.add('complete')
        require(names(layout.DATA.parent/code, MAX_COUNT+2) == expected)
        content = dict(entries)
        for part,(k,stamp) in parts.items():
            b = member(fd, part, layout.DATA.parent/code, part, k)
            require(stamp == fingerprint(b) and type(stamp[0]) is int)
            content[k] = b
        settings(compat.encode(doc['settings']))
        evidence(content,unpack(doc['image']))
        if committed:
            require(read('complete',256) == receipt_bytes(code, token))
        return raw, content


def overview(raw):
    doc = compat.decode(raw)
    image = unpack(doc['image'])
    return dict(digest=sha(raw), history=len(image.history), overflow=len(image.overflow),
                pending=len(image.deliveries), files=len(blobs(doc['entries'])),
                bytes=sum(v[0] for v in doc['entries'].values() if v is not None))


def backup(station, token=None):
    home = first_run.selected_home(layout.DATA)
    with shared_lock(home) as check, closing(Store(LeaseBinding(home,check),review_only=True)) as store:
        raw, content = capture(home, store)
        report = overview(raw)
        if token is None:
            require(capture(home,store) == (raw,content))
            return dict(report, state='preview', notice='先退出所有写入程序。另存摘要，备份含导入副本、输出、历史与故障证据，不含口令库、旧版原件和临时会话。')
        require(token == report['digest'])
        reserve(home, len(raw) + report['bytes'])
        code = 'point-' + uuid.uuid4().hex
        with directory(station, code, True) as fd:
            os.fsync(station)
            for part,(_,b) in blobs(content).items():
                if isinstance(b,Blob): b.transfer(fd,part)
                else: save(fd, part, b, 0o600)
            save(fd,'manifest',raw,0o600)
            os.fsync(fd)
            require(read_point(station,code,token,committed=False) == (raw,content))
            require(capture(home,store) == (raw,content))
            save(fd,'complete',receipt_bytes(code,token),0o600)
            os.fsync(fd)
        require(read_point(station,code,token) == (raw,content))
        return dict(report, state='saved', code=code, notice='备份完成。请将摘要与备份分开保管，恢复仅允许在独立空站点进行。')


def rebind(ticket, old, app, epoch, desired):
    doc, path, original = paths(ticket, old)
    target = app/path.relative_to(old)
    folder = app/original.relative_to(old)
    mark = folder/receipt.MARK
    key = str(mark.relative_to(app))
    require(not os.path.lexists(mark))
    doc['item']['outputs'] = [str(target)]
    def stamp(p, expected):
        actual = receipt.fingerprint(p)
        require(p.lstat().st_nlink == 1 and actual[2:] == [expected[2],expected[-1]])
        return actual
    if 'volumeSet' in doc:
        plan, backup = doc['volumeSet'], doc['preservation']
        require(desired[key] == volume_delivery._manifest(path,plan,backup))
        plan.update(parent=receipt.identity(target.parent), directory=receipt.identity(target))
        backup['directory'] = receipt.identity(folder)
        for n, previous in plan['members'].items():
            p = target/n
            now = stamp(p, previous)
            plan['members'][n] = [*now[:3],p.lstat().st_mtime_ns,now[-1]]
            backup['copies'][n] = stamp(folder/n,backup['copies'][n])
        raw = volume_delivery._manifest(target,plan,backup)
        persist(mark,raw)
        backup['receipt'] = receipt.fingerprint(mark)
    else:
        plan = doc['flatPlan']
        require(desired[key] == json.dumps(plan).encode('ascii'))
        plan[1:3] = [receipt.identity(target.parent),receipt.identity(folder)]
        for n,s in plan[3]:
            s[:] = stamp(target.parent/n,s)
        for n,s in plan[4]:
            s[:] = stamp(folder/n,s)
        raw = json.dumps(plan).encode('ascii')
        persist(mark,raw)
        doc['flatReceipt'] = receipt.fingerprint(mark)
    desired[key] = raw
    rebound = replace(ticket,epoch=epoch,payload=_pack(doc))
    require(delivery.inspect(rebound)['matched'])
    return rebound


def rebuild(old, app, image, content):
    # Old history is descriptive only. In particular, never translate a retry
    # request to a fresh path and thereby silently authorize it in a new scope.
    epoch = uuid.uuid4().hex
    def row(r):
        doc = compat.decode(r.ticket.payload.encode())
        if doc['retry'] is not None:
            require(r.status == 'interrupted')
            doc.update(retry=None,entries=None)
            doc['item']['result']['retryable'] = False
            doc['item']['note'] = '从备份恢复，请重新核对输入、选择范围和目标后另建任务。'
        return replace(r,ticket=replace(r.ticket,epoch=epoch,payload=_pack(doc)))
    marks = set()
    for ticket in image.deliveries:
        _, _, folder = paths(ticket, old)
        key = str((folder/receipt.MARK).relative_to(old))
        require(key in content and key not in marks)
        marks.add(key)
    desired = dict(content)
    for key,b in sorted(content.items()):
        p = app/relative(key)
        require(p.resolve() == p and not os.path.lexists(p))
        if b is None:
            p.mkdir(mode=0o700)
            sync_dir(p.parent)
        elif key not in marks:
            if isinstance(b,Blob):
                fd = os.open(p.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
                try:
                    require(os.path.samestat(private(p.parent),os.fstat(fd)))
                    b.transfer(fd,p.name)
                    os.fsync(fd)
                finally: os.close(fd)
            else: persist(p,b)
    result = replace(image,epoch=epoch,history=tuple(map(row,image.history)),
                     overflow=tuple(map(row,image.overflow)),
                     deliveries=tuple(rebind(t,old,app,epoch,desired) for t in image.deliveries))
    validate(result)
    audit_deliveries(result,app,desired)
    return result, desired


def restore(station, code, token):
    root = layout.DATA
    require(not names(root))
    raw, content = read_point(station,code,token)
    doc = compat.decode(raw)
    old = Path(doc['source'])  # lexical anchor only; never open the old path
    require(old.is_absolute() and str(old) == doc['source'] and '..' not in old.parts
            and old.parent.name == 'Data' and re.fullmatch('run-[0-9a-f]{32}',old.name))
    report = overview(raw)
    reserve(root, len(raw) + report['bytes'])
    suffix = uuid.uuid4().hex
    home = root/('legacy-'+suffix)
    app = compat.app_home(home)
    key = ('reset-'+suffix).encode('ascii')
    require(not names(root) and app != old)
    persist(root/'started',key)
    require(names(root) == {'started'})
    compat.prepare_settings(app,doc['settings'])
    image, desired = rebuild(old, app, unpack(doc['image']), content)
    info = dict(schema='synthetic-restore-v1', profile=home.name, app=compat.dirs(app),
                checkpoint=token, rows=len(image.history), skipped_settings=0, unread_entries=0)
    profile._prepare(home,compat.encode(info),restored=image)
    profile._publish(home)
    def verify():
        require(compat.receipt(home) == info and compat.read(root/'started',64) == key)
        require(data_tree(app) == (doc['settings'],desired))
        audit_deliveries(image,app,desired)
        require(read_point(station,code,token) == (raw,content))
    verify()
    first_run.publish_selection(home,verify,restored=True)
    with shared_lock(home) as check, closing(Store(LeaseBinding(home,check),review_only=True)) as store:
        require(store.load_confirmed() == image)
        capture(home,store)
        verify()
    return dict(report,state='restored',notice='已在独立空站点恢复并复核，尚未启动。不自动重试，待交付文件仍须人工核对。')


def status():
    # Observation only. The incoming point is not needed after selection.
    root = layout.DATA
    key = compat.read(root/'started',64).decode('ascii')
    require(re.fullmatch('reset-[0-9a-f]{32}',key))
    if not os.path.lexists(root/'selection'):
        return dict(state='partial',notice='恢复未完成。请保留整个站点，不要在这里继续写入。核对原备份及独立摘要后，另选全新空站点。')
    home = first_run.selected_home(root)
    with shared_lock(home) as check, closing(Store(LeaseBinding(home,check),review_only=True)) as store:
        raw,_ = capture(home,store)
        return dict(overview(raw),state='selected',origin=compat.receipt(home)['checkpoint'],
                    notice='已选定恢复资料，当前快照可读。请核对来源摘要和待交付文件；这不代表已交付或原备份仍是最新。')


def operate(args):
    with station_fd() as station:
        if args == ['status']:
            return status()
        if args == ['preview']:
            return backup(station)
        if len(args)==3 and args[0]=='save' and args[2]=='--writers-stopped' and re.fullmatch(HASH,args[1]):
            return backup(station,args[1])
        if len(args)==3 and args[0]=='check':
            raw,_ = read_point(station,*args[1:])
            return dict(overview(raw),state='verified',notice='副本清单及内容一致，尚未恢复。请保留原资料与独立摘要。')
        if len(args)==4 and args[0]=='restore' and args[3]=='--new-empty-only':
            return restore(station,*args[1:3])
        require(False)


def main(args):
    try:
        result, code = operate(args), 0
    except BlockingIOError:
        result, code = dict(state='busy',notice='资料正在使用。请先退出所有相关程序，保留现场。'), 3
    except OSError as e:
        space = e.errno in (errno.ENOSPC,errno.EDQUOT)
        result, code = dict(state='space' if space else 'hold',notice=(
            '可用空间不足。' if space else '未能核对全部文件。') + '保留原件、备份和残件，不要重复写入。'), 5
    except (Hold, Refused, sqlite3.Error, ValueError, TypeError, KeyError, IndexError,
            RecursionError, OverflowError, AttributeError):
        result, code = dict(state='hold',notice='无法确认一致性。请保留原件和残件，核对备份与独立摘要；勿覆盖、清理或重复导入。'), 5
    print(json.dumps(dict(schema=1,replay=False,**result),sort_keys=True))
    return code
