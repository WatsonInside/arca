"""I01 offline salvage, never automatically replay or discard an overwrite.

The live manager must be stopped. Use the active ticket in the selected
database, not an unauthenticated JSON file, to identify files. Export first.
Explicit reconciliation preserves every extant backup and the loose manifest.
"""
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import time
import uuid

from . import archive_vault, archtxn, profile, util
from .job_sqlite import Store
from .job_state import Commit, Row, _check, retain
from .selection import _locked
from .shared_lock import shared_lock, LeaseBinding


def require(ok):
    if not ok:
        raise archtxn.RecoveryHold('覆盖记录与文件身份不一致，请保留全部现场。')


def copy_member(src, dst, stamp):
    require(archtxn.identity(src) == stamp)
    digest = hashlib.sha256()
    with open(src, 'rb', opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW | os.O_NONBLOCK)) as original:
        info = os.fstat(original.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1
                and (info.st_dev,info.st_ino,info.st_size,info.st_mtime_ns) == stamp[:4])
        # A GUI launch need not inherit the lab's private umask.
        with open(dst, 'xb', opener=lambda p, f: os.open(p, f | os.O_NOFOLLOW, 0o600)) as out:
            remaining = info.st_size
            while remaining:
                data = original.read(min(1048576, remaining))
                require(data and out.write(data) == len(data))
                digest.update(data)
                remaining -= len(data)
            require(not original.read(1) and digest.digest() == stamp[-1])
            out.flush()
            os.fsync(out.fileno())
    require(archtxn.identity(src) == stamp and archtxn.identity(dst)[-1] == stamp[-1])


def _files(ticket, home):
    doc = json.loads(ticket.payload)
    item = doc['item']
    require(ticket.kind == 'compress' and item['id'] == ticket.job_id
            and re.fullmatch('[a-f0-9]{12}', ticket.job_id) and doc['retry'] is None
            and item['mode'] in ('overwrite-switching','overwrite-cleanup-pending','overwrite-installed'))
    plan = doc['overwritePlan']
    target = Path(plan['target'])
    parent = target.parent
    require(plan['phase'] == 'switching' and plan['job'] == ticket.job_id
            and re.fullmatch(ticket.job_id + '-[0-9a-f]{32}', plan['id'])
            and str(target) == plan['target'] and item['outputs'] == [str(target)]
            and parent.parent == home and re.fullmatch('output-[0-9a-f]{32}', parent.name)
            and target.name not in ('', '.', '..') and parent.resolve() == parent)
    info = parent.lstat()
    require(stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
            and info.st_uid == os.getuid() and [info.st_dev,info.st_ino] == plan['parent'])
    base = '.' + target.name + '.arca-'
    staging = parent / (base + 'txn-' + plan['id'])
    backup = parent / (base + 'backup-' + plan['id'])
    require(plan['staging'] == str(staging))
    old = plan['old']
    moves = plan['moves']
    require(moves and len(old) == len(set(old)) and set(old) == set(plan['backups']))
    require(set(plan['identities']) == set(old) | {m['src'] for m in moves})
    expected = {}
    # A missing binding is not permission to accept a missing original. Older
    # tickets must stay on hold for inspection by their own version.
    require('vault' in plan)
    vault = archive_vault.checked(plan)
    def register(key, a, b, final, retained=None, saved=None):
        raw = plan['identities'][key]
        require(len(raw) == 5 and all(type(x) is int for x in raw[:4])
                and re.fullmatch('[a-f0-9]{64}', raw[4]))
        stamp = (*raw[:4], bytes.fromhex(raw[4]))
        paths = (a,b) if retained is None else (a,b,retained)
        if saved is not None:
            paths += (saved,)
        matches = [p for p in paths if os.path.lexists(p) and archtxn.identity(p) == stamp]
        require(len(matches) == 1 and matches[0] not in expected)
        expected[matches[0]] = (final,stamp)
    parity = bool(plan['par2']['percent'])
    for key in old:
        require(key.startswith(str(target)) and archtxn.member_suffix(key[len(str(target)):],parity))
        other = str(backup) + key[len(str(target)):]
        require(plan['backups'][key] == other)
        retained = _kept(plan,Path(key)) if 'resolution' in doc else None
        register(key,Path(key),Path(other),Path('old')/Path(key).name,
                 retained=retained,
                 saved=vault/Path(key).name if item['mode'] != 'overwrite-switching' else None)
    archives = [m for m in moves if not m['src'].endswith('.par2')]
    sidecars = [m for m in moves if m['src'].endswith('.par2')]
    require(archives)
    suffixes = [''] if len(archives)==1 and archives[0]['src']==str(staging) else [
        '.%03d' % i for i in range(1,len(archives)+1)]
    if sidecars:
        first = str(staging)+suffixes[0]
        require(parity and len(sidecars)>=2 and sidecars[0]['src']==first+'.par2'
                and all(re.fullmatch(re.escape(first)+r'\.vol[0-9]+\+[0-9]+\.par2',m['src'])
                        for m in sidecars[1:]))
        suffixes.extend(m['src'][len(str(staging)):] for m in sidecars)
    ordered = sorted(archives,key=lambda m:m['src'])+sidecars
    for move,suffix in zip(ordered,suffixes,strict=True):
        src, dst = str(staging)+suffix, str(target)+suffix
        require(move == {'src':src, 'dst':dst})
        register(src,Path(src),Path(dst),Path('new')/Path(dst).name)
    installed = archtxn.inventory(str(target),parity=parity)[1]
    candidates = set(map(Path,installed))
    for prefix in (staging,backup):
        candidates.update(map(Path,archtxn._glob_owned(str(prefix))))
    candidates.update(parent.glob('.retained-'+plan['id']+'-*'))
    candidates.update(vault.iterdir())
    require(candidates == set(expected))
    return expected


def export_copies(legacy, job_id):
    home = Path.home()
    require(home.parent == profile.root() and home.resolve() == home
            and re.fullmatch('run-[0-9a-f]{32}', home.name)
            and all(os.environ.get(k) == str(home) for k in ('ARCA_HOME','TMPDIR','CFFIXED_USER_HOME')))
    with shared_lock(legacy) as check:
        require(_locked(legacy, check, 'inspect') == ('new',0))
        binding = LeaseBinding(legacy,check)
        require(home != binding.folder)
        store = Store(binding)
        try:
            image = store.load_confirmed()
            tickets = [t for t in image.active if t.job_id == job_id]
            require(len(tickets) == 1)
            ticket = tickets[0]
            members = _files(ticket,home)
            out = home/('salvage-' + uuid.uuid4().hex)
            out.mkdir(mode=0o700)
            for name in ('old','new'):
                (out/name).mkdir(mode=0o700)
            for src,(dest,stamp) in members.items():
                check()
                copy_member(src,out/dest,stamp)
            require(_files(ticket,home) == members)
            for directory in (out/'old',out/'new',out,home):
                util._fsync_directory(str(directory))
            check()
            return out
        finally:
            store.close()


def _kept(plan, original):
    return original.with_name('.retained-' + plan['id'] + '-' + original.name)


def _manifest(doc, home, resolving, allow_absent):
    # No loose path, even a matching-looking one, authorizes a destination.
    from .txn_receipts import validate_set
    plan = doc['overwritePlan']
    folder = home/profile.LEGACY_SLOT/'archive-txns'
    for p in (home, *reversed(folder.parents[:3]), folder):
        s = p.lstat()
        require(stat.S_ISDIR(s.st_mode) and s.st_uid == os.getuid() and not s.st_mode & 0o077)
    active = folder/(plan['id']+'.json')
    kept = folder.parent/('retained-'+plan['id']+'.json')
    entries = list(folder.iterdir())
    if os.path.lexists(kept):
        require(resolving and not entries)
        source = kept
    elif entries:
        require(entries == [active])
        source = active
    else:
        require(allow_absent)
        source = None
    mode = doc['item']['mode']
    if 'overwriteReceipts' not in doc:
        # Only the initial intent may predate allocation of any receipt.
        require(mode == 'overwrite-starting' and source is None and not any(
            p.name.startswith('receipt-'+plan['id']+'-') for p in folder.parent.iterdir()))
        return None
    phase = validate_set(folder, plan['id'], doc['overwriteReceipts'], source)
    allowed = {'overwrite-starting': ('staging',), 'overwrite-staging': ('staging',),
               'overwrite-switching': ('staging','switching','cleanup'),
               'overwrite-cleanup-pending': ('cleanup',), 'overwrite-installed': ('cleanup',)}
    require(phase in allowed[mode])
    if source is None:
        require(mode in ('overwrite-staging','overwrite-cleanup-pending','overwrite-installed'))
        return None
    stamp = archtxn.identity(source)
    require(stamp[2] <= 1048576)
    raw = source.read_bytes()
    # Storage sorts keys; compare the typed document and require an exact
    # writer encoding (including no duplicate keys) in the original key order.
    parsed = json.loads(raw.decode('utf-8'))
    possible = [plan]
    if plan['phase'] == 'switching':
        # The ticket is published before replacing the old staging manifest.
        possible.extend([dict(plan,phase='cleanup'),archtxn.staging_plan(plan)])
    require(parsed['phase'] == phase and raw == json.dumps(parsed,ensure_ascii=False,indent=2,allow_nan=False).encode()
            and any(json.dumps(parsed,sort_keys=True) == json.dumps(candidate,sort_keys=True)
                    for candidate in possible) and archtxn.identity(source) == stamp)
    return source, kept, stamp


def _review(ticket, home, export):
    require(export.parent == home and re.fullmatch('salvage-[a-f0-9]{32}',export.name))
    for p in (export,export/'old',export/'new'):
        s = p.lstat()
        require(stat.S_ISDIR(s.st_mode) and s.st_uid == os.getuid() and stat.S_IMODE(s.st_mode)==0o700)
    require(set(export.iterdir()) == {export/'old',export/'new'})
    members = _files(ticket,home)
    copies = {p.relative_to(export) for d in ('old','new') for p in (export/d).iterdir()}
    require(copies == {dest for dest,_ in members.values()})
    for dest,stamp in members.values():
        copied = archtxn.identity(export/dest)
        require((copied[2],copied[-1]) == (stamp[2],stamp[-1]))
    return members


def _commit(store, before, after):
    from .jobs import JobManager
    _check(after)
    JobManager._validate_image(after)
    require(store.compare_commit(before,after) is Commit.DURABLE)


def _finish(store, image, ticket, doc, outputs, note):
    from .jobs import _pack
    item = doc['item']
    item.update(status='interrupted',outputs=sorted(outputs),recoveredAt=time.time(),note=note,
                result=dict(interrupted=True,mode=item.pop('mode'),
                            expected=item.pop('total'),retryable=False))
    row = Row(replace(ticket,payload=_pack(doc)),'interrupted')
    visible, overflow = retain((row,)+image.history, image.overflow, image.history_limit)
    restored = replace(image,generation=image.generation+1,active=(),
                       history=visible,overflow=overflow)
    _commit(store,image,restored)


def _already_resolved(image, decision):
    return not image.active and any(
        row.status == 'interrupted' and json.loads(row.ticket.payload).get('resolution') == decision
        for row in image.history[:1] + image.overflow[:1])


def _preserve_receipt(doc,home,receipt,allow_absent,check,point):
    require(_manifest(doc,home,True,allow_absent) == receipt)
    if receipt and receipt[0] != receipt[1]:
        check()
        _retain_manifest(*receipt)
        archtxn._hit(point)
    if receipt:
        util._fsync_directory(str(receipt[1].parent/'archive-txns'))
        util._fsync_directory(str(receipt[1].parent))
        require(_manifest(doc,home,True,False) == (receipt[1],receipt[1],receipt[2]))
    require(archtxn.recover_pending() == [])


def _staged(ticket, home, transaction, inspected, resolving):
    doc = json.loads(ticket.payload)
    item,plan = doc['item'],doc['overwritePlan']
    target = Path(plan['target'])
    directory = target.parent
    require(ticket.kind == 'compress' and ticket.job_id == transaction[:12] == plan['job']
            and item['mode'] in ('overwrite-starting','overwrite-staging') and doc['retry'] is None
            and plan['id'] == transaction and plan['phase']=='staging' and 'moves' not in plan
            and item['outputs'] == [str(target)] and target.name not in ('','.','..')
            and directory.parent == home and re.fullmatch('output-[0-9a-f]{32}',directory.name)
            and directory.resolve() == directory and directory.lstat().st_uid == os.getuid()
            and stat.S_IMODE(directory.lstat().st_mode) == 0o700)
    parity = bool(plan['par2']['percent'])
    parent, old = archtxn.inventory(str(target),parity=parity)
    require(list(parent)==plan['parent'] and list(old)==plan['old'] and set(old)==set(plan['backups'])
            and {k:[*v[:-1],v[-1].hex()] for k,v in old.items()}==plan['identities'])
    prefix = '.'+target.name+'.arca-txn-'+transaction
    require(plan['staging']==str(directory/prefix))
    # A name by itself is never permission to clean up. The reviewer supplies
    # exact file identities even for an unreadable or incomplete archive.
    pending = []
    seen = set()
    for name,stamp in inspected.items():
        require(name.startswith(prefix) and archtxn.member_suffix(name[len(prefix):],parity))
        src = directory/name
        dst = directory/('.incomplete-'+transaction+name[len(prefix):])
        if os.path.lexists(src):
            require(not os.path.lexists(dst) and archtxn.identity(src)==stamp)
            seen.add(src)
            pending.append((src,dst,stamp))
        else:
            require(resolving and archtxn.identity(dst)==stamp)
            seen.add(dst)
    require({p for p in directory.iterdir() if transaction in p.name}==seen)
    return pending


def leave_originals(legacy, *, expected, transaction, inspected, review=None):
    """Explicit pre-switch reconciliation, only after encoder quiescence.

    Bind every reviewed partial file before renaming any; preserve all bytes.
    The caller must not infer encoder termination from a released app lock.
    """
    from .jobs import JobManager, _pack
    home = Path.home()
    require(home.parent == profile.root() and home.resolve() == home
            and re.fullmatch('run-[0-9a-f]{32}',home.name)
            and all(os.environ.get(k)==str(home) for k in ('ARCA_HOME','TMPDIR','CFFIXED_USER_HOME'))
            and type(transaction) is str and re.fullmatch('[0-9a-f]{12}-[0-9a-f]{32}',transaction))
    inspected = dict(inspected)
    decision = dict(direction='keep-originals', transaction=transaction,
                    partials={k:[*v[:-1],v[-1].hex()] for k,v in inspected.items()})
    with shared_lock(legacy) as check:
        require(_locked(legacy,check,'inspect') == ('new',0))
        binding = LeaseBinding(legacy,check)
        require(home != binding.folder)
        with closing(Store(binding)) as store:
            image = store.load_confirmed()
            JobManager._validate_image(image)
            require(image == expected)
            if _already_resolved(image, decision):
                return []
            require(len(image.active)==1)
            ticket, = image.active
            doc = json.loads(ticket.payload)
            resolving = 'resolution' in doc
            pending = _staged(ticket,home,transaction,inspected,resolving)
            plan = doc['overwritePlan']
            allow_absent = not inspected
            receipt = _manifest(doc,home,resolving,allow_absent)
            if review is not None:
                review(store, image)
                check()
            if not resolving:
                doc['resolution'] = decision
                ticket = replace(ticket,payload=_pack(doc))
                authorized = replace(image,generation=image.generation+1,active=(ticket,))
                _commit(store,image,authorized)
                image = authorized
                archtxn._hit('keep-intent')
            else:
                require(doc['resolution']==decision)
            for src,dst,stamp in pending:
                check()
                archtxn.transfer(str(src),str(dst),stamp,tuple(plan['parent']))
                archtxn._hit('keep-partial')
            util._fsync_directory(os.path.dirname(plan['target']))
            require(not _staged(ticket,home,transaction,inspected,True))
            _preserve_receipt(doc,home,receipt,allow_absent,check,'keep-receipt')
            require(not _staged(ticket,home,transaction,inspected,True))
            _finish(store,image,ticket,doc,[],'已核对原归档，暂存产物未发布，原任务中断。')
            return [transaction]


def finish_forward(legacy, export, *, expected, transaction, review=None):
    """Explicit offline decision. Bind the exact inspected image and export.

    Caller must inspect again on interruption. Never mark an interrupted worker
    successful. Never create another worker, enqueue a retry or unlink a file.
    """
    from .jobs import JobManager, _pack
    home = Path.home()
    require(home.parent == profile.root() and home.resolve() == home
            and re.fullmatch('run-[0-9a-f]{32}',home.name)
            and all(os.environ.get(k)==str(home) for k in ('ARCA_HOME','TMPDIR','CFFIXED_USER_HOME'))
            and type(transaction) is str and re.fullmatch('[0-9a-f]{12}-[0-9a-f]{32}',transaction))
    with shared_lock(legacy) as check:
        require(_locked(legacy,check,'inspect') == ('new',0))
        binding = LeaseBinding(legacy,check)
        require(home != binding.folder)
        with closing(Store(binding)) as store:
            image = store.load_confirmed()
            JobManager._validate_image(image)
            decision = dict(direction='forward',export=export.name,transaction=transaction)
            if image == expected and _already_resolved(image, decision):
                return []
            require(image == expected and len(image.active)==1)
            ticket, = image.active
            doc = json.loads(ticket.payload)
            plan = doc['overwritePlan']
            require(plan['id'] == transaction)
            members = _review(ticket,home,export)
            from . import custody
            require(not custody.affected(image, plan, verified=True))  # Includes resumed or direct decisions.
            resolving = 'resolution' in doc
            allow_absent = doc['item']['mode'] != 'overwrite-switching'
            receipt = _manifest(doc,home,resolving,allow_absent)
            if review is not None:
                review(store, image)
                check()
            if not resolving:
                doc['resolution'] = decision
                ticket = replace(ticket,payload=_pack(doc))
                authorized = replace(image,generation=image.generation+1,active=(ticket,))
                _commit(store,image,authorized)
                image = authorized
                archtxn._hit('forward-intent')
            else:
                require(doc['resolution'] == decision)
            target = Path(plan['target'])
            directory = target.parent
            installed = {}
            for group in ('old','new'):
                for src,(relative,stamp) in members.items():
                    if relative.parts[0] != group:
                        continue
                    dst = directory/relative.name
                    if group == 'old':
                        if src.parent == archive_vault.checked(plan):
                            continue  # already retained; never publish an old inode
                        dst = _kept(plan,dst)
                    else:
                        installed[str(dst)] = stamp
                    if src != dst:
                        check()
                        archtxn.transfer(str(src),str(dst),stamp,tuple(plan['parent']))
                        archtxn._hit('forward-'+group)
                util._fsync_directory(str(directory))
            require(archtxn.inventory(str(target),parity=bool(plan['par2']['percent'])) == (tuple(plan['parent']),installed))
            _review(ticket,home,export)
            _preserve_receipt(doc,home,receipt,allow_absent,check,'forward-receipt')
            _review(ticket,home,export)
            _finish(store,image,ticket,doc,installed,'已离线核对并安装新归档，原任务中断，不可重试。')
            archtxn._hit('forward-committed')
            return [transaction]


def _retain_manifest(src,dst,stamp):
    import ctypes
    import sys
    require(sys.platform == 'darwin' and src.parent.parent == dst.parent)
    rename = ctypes.CDLL(None,use_errno=True).renameatx_np
    rename.argtypes = [ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]
    rename.restype = ctypes.c_int
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    parent = os.open(dst.parent,flags)
    try:
        folder = os.open(src.parent.name,flags,dir_fd=parent)
        try:
            require(archtxn.identity(src)==stamp and not rename(
                folder,os.fsencode(src.name),parent,os.fsencode(dst.name),0x04))
            require(archtxn.identity(dst)==stamp)
        finally:
            os.close(folder)
    finally:
        os.close(parent)
