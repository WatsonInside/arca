"""Read-only accounting for an interrupted private merge. Never issue a decision.

Discover relative paths solely in the bound staging tree. No recursion through
unrelated destination entries, no caller-supplied paths, no plaintext names in
the report. A snapshot is not proof of exclusion against same-uid writers.
"""
from contextlib import closing, contextmanager, ExitStack
import hashlib
import json
import os
from pathlib import Path
import re
import stat

from . import compat, layout, profile
from .extract_stage import directory, _digest
from .job_sqlite import Store
from .jobs import JobManager
from .shared_lock import LeaseBinding, shared_lock


def require(ok):
    if not ok:
        raise ValueError('合并清册无法核实')


def key(path):
    return hashlib.sha256(os.fsencode(path)).hexdigest()


def validate(image):
    JobManager._validate_image(image)
    require(len(image.active) == 1 and not image.releases)
    ticket, = image.active
    doc = json.loads(ticket.payload)
    require(set(doc) == {'item','entries','retry','exchangePlan'} and doc['retry'] is doc['entries'] is None)
    item, plan = doc['item'], doc['exchangePlan']
    require(ticket.kind == 'extract' and re.fullmatch('[0-9a-f]{12}',ticket.job_id)
            and item['mode'] == 'merge' and item['publishPending'] is True
            and item['outputs'] == [item['destPath']] and item['exchangeStage'] == plan['stage'])
    require(set(plan) == {'phase','stage','source','folders','pairs'}
            and plan['phase'] in ('switching','cleanup-pending')
            and re.fullmatch(r'extract-[a-z0-9_]{8}',plan['stage']))
    pairs, folders = plan['pairs'], plan['folders']
    require(1 <= len(pairs) <= 128 and 1 <= len(folders) <= 64 and key('.') in folders
            and not pairs.keys() & folders.keys())
    seen = set()
    def register(row, width):
        require(type(row) is list and len(row) == width and all(type(x) is int for x in row[:2]))
        require(row[0] == Path.home().stat().st_dev and row[1] > 0 and tuple(row[:2]) not in seen)
        seen.add(tuple(row[:2]))
        if width > 2:
            require(all(type(x) is int for x in row[2:-1]) and row[-3] >= 0
                    and re.fullmatch('[a-f0-9]{64}',row[-1]) and (width == 5 or stat.S_ISREG(row[2])))
    register(plan['source'],5)
    for group,width in ((folders,2),(pairs,6)):
        for token,rows in group.items():
            require(re.fullmatch('[a-f0-9]{64}',token) and type(rows) is list and len(rows) == 2)
            for row in rows:
                register(row,width)
    return item,plan


def at(fd, name):
    try:
        return os.stat(name,dir_fd=fd,follow_symlinks=False)
    except FileNotFoundError:
        return None


def identify(fd,name,expected):
    info = at(fd,name)
    if info is None:
        return 'missing'
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
        return 'unsafe'
    for label,row in expected:
        if [info.st_dev,info.st_ino] != row[:2]:
            continue
        meta = [info.st_size,info.st_mtime_ns]
        if len(row) == 6:
            meta.insert(0,info.st_mode)
        if meta == row[2:-1] and _digest(fd,name,info,1).hex() == row[-1]:
            return label
        return 'changed'
    return 'foreign'


@contextmanager
def inspection(item, plan):
    home = Path.home()
    paths = []
    for name in ('srcPath','destPath'):
        p = Path(item[name]); rel = p.relative_to(home)
        require(str(p) == item[name] and '..' not in rel.parts and len(rel.parts) >= 2
                and re.fullmatch('output-[0-9a-f]{32}',rel.parts[0]))
        paths.append(rel)
    src,dest = paths
    require(src.parts[0] == dest.parts[0] and not src.is_relative_to(dest) and src.suffix.lower() in ('.zip','.7z'))
    folders,pairs = plan['folders'],plan['pairs']
    observed = {}
    members = {}
    paths_by_key = {}
    visited = set()
    with ExitStack() as stack:
        def open_dir(parent,name,expected=None):
            fd = stack.enter_context(directory(name,parent))
            info = os.fstat(fd)
            require(info.st_uid == os.getuid() and info.st_dev == home.stat().st_dev)
            if expected is not None:
                require([info.st_dev,info.st_ino] == expected)
            return fd
        def walk(fd,parts):
            for part in parts:
                fd = open_dir(fd,part)
            return fd
        owner = stack.enter_context(directory(home,expected=layout.private(home)))
        area = profile.root()/'cleanup-private'
        private = stack.enter_context(directory(area,expected=layout.private(area)))
        out = stack.enter_context(directory(src.parts[0],owner,layout.private(home/src.parts[0])))
        archive = identify(walk(out,src.parts[1:-1]),src.name,[('matched',plan['source'])])
        target = walk(out,dest.parts[1:])
        roots = {}
        for label,parent,name in [('stage',private,plan['stage']),('vault',owner,'merge-vault-'+plan['stage'])]:
            info = at(parent,name)
            if info is None:
                roots[label] = 'absent'
            elif (stat.S_ISDIR(info.st_mode) and stat.S_IMODE(info.st_mode) == 0o700
                  and [info.st_dev,info.st_ino] == folders[key('.')][1]):
                roots[label] = 'bound'
                saved = open_dir(parent,name,folders[key('.')][1])
            else:
                roots[label] = 'occupied'
        require(list(roots.values()).count('bound') == 1)
        def visit(path, left, right):
            token = key(path)
            require(token not in visited and token in folders)
            visited.add(token)
            paths_by_key[token] = path
            for fd,identity in zip((left,right),folders[token],strict=True):
                info = os.fstat(fd)
                require([info.st_dev,info.st_ino] == identity)
            with os.scandir(right) as entries:
                for entry in entries:
                    child = path/entry.name
                    require(len(child.parts) <= 8 and entry.name.isprintable() and not set(':\\') & set(entry.name))
                    ref = key(child)
                    if ref in folders:
                        visit(child,open_dir(left,entry.name),open_dir(right,entry.name))
                    else:
                        require(ref in pairs and ref not in observed)
                        choices = list(zip(('old','new'),pairs[ref],strict=True))
                        a,b = (identify(fd,entry.name,choices) for fd in (left,right))
                        state = {('old','new'):'original',('new','old'):'switched'}.get((a,b),'conflict')
                        if state != 'conflict':
                            members[child] = (left,right) if a == 'old' else (right,left)
                        observed[ref] = dict(target=a,retained=b,state=state,
                                             oldBytes=pairs[ref][0][3],newBytes=pairs[ref][1][3])
        visit(Path('.'),target,saved)
        require(visited == folders.keys() and observed.keys() == pairs.keys())
        counts = {s:sum(row['state']==s for row in observed.values()) for s in ('original','switched','conflict')}
        consistent = (archive == 'matched' and 'occupied' not in roots.values() and not counts['conflict']
                      and (roots['stage']=='bound' if plan['phase']=='switching' else not counts['original']))
        snapshot = dict(roots=roots,archive=archive,counts=counts,pairs=observed,consistent=consistent)
        yield snapshot, owner, members, set(paths_by_key.values())


def scan(item, plan):
    with inspection(item, plan) as (snapshot, *_):
        return snapshot


def inspect_store(store, image, *, confirm=None, copy=None, locate=False):
    legacy, check = store.binding.home, store.binding.check
    require(compat.receipt(legacy) and compat.app_home(legacy) == Path.home())
    require(store.current is image and (confirm is None or store.review_only))
    item,plan = validate(image)

    def recheck():
        store._check_source()
        store.seal.verify(rows=True)
        compat.check_app(legacy)

    with inspection(item,plan) as (snapshot,owner,members,folders):
        recheck()
        result = dict(snapshot,job=item['id'],phase=plan['phase'],generation=image.generation,next='hold',
                      notice='仅为逐件观察，未恢复或授权任何操作。保留全部现场，禁止续装、重试或清理。')
        result['digest'] = hashlib.sha256(compat.encode(['merge-review-v1',store.seal.value.hex(),result])).hexdigest()
        if confirm is None and copy is None and not locate:
            return result
        require(result['consistent'] and len(members) == len(plan['pairs']))
        from .merge_copy import preserve, slot_for
        if locate:
            require(confirm is copy is None)
            copy = slot_for(result['digest'])
        report = preserve(owner, members, folders, plan, result['digest'], confirm, copy, check)
    # Reopen from the verified roots; retained FDs alone cannot detect a moved tree.
    require(scan(item,plan) == snapshot)
    recheck()
    return report


def review(legacy, *, confirm=None, copy=None):
    require(compat.receipt(legacy) and compat.app_home(legacy) == Path.home())
    with shared_lock(legacy) as check, closing(Store(LeaseBinding(legacy,check),review_only=True)) as store:
        return inspect_store(store,store.load_confirmed(),confirm=confirm,copy=copy)
