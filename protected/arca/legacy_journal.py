"""Offline review of ONE explicitly selected synthetic 1.3 pending-job file.

No startup discovery, PID signalling, worker, file consumption, or attachment
to a live legacy directory. The old file remains evidence, not an authority.
The only supported target is a pristine, selected synthetic database.
"""
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat

from . import jobs, profile, selection
from .job_sqlite import Store
from .job_state import Commit, Frozen, Row, Ticket, _check
from .shared_lock import shared_lock, LeaseBinding


def require(ok):
    if not ok:
        raise Frozen('legacy journal requires offline review')


def unique(pairs):
    result = dict(pairs)
    require(len(result) == len(pairs))
    return result


def read_snapshot(path, expected):
    home = Path.home()
    require(home.parent == profile.root() and home.resolve() == home
            and re.fullmatch('run-[a-f0-9]{32}', home.name)
            and all(os.environ.get(k) == str(home) for k in ('ARCA_HOME','TMPDIR','CFFIXED_USER_HOME'))
            and path.parents[2] == home and re.fullmatch('offline-[a-f0-9]{32}',path.parents[1].name)
            and path.parent.name == 'pending-jobs'
            and re.fullmatch(r'[A-Za-z0-9_-]{1,64}\.json',path.name))
    for folder in (home,path.parents[1],path.parent):
        info = folder.lstat()
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid()
                and stat.S_IMODE(info.st_mode) == 0o700)
    require(list(path.parent.iterdir()) == [path])
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), 'rb') as source:
        info = os.fstat(source.fileno())
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and info.st_uid == os.getuid()
                and not info.st_mode & 0o077 and 0 < info.st_size <= 262144)
        data = source.read(info.st_size + 1)
        require(len(data) == info.st_size and hashlib.sha256(data).hexdigest() == expected
                and os.path.samestat(info,path.lstat()))
    return json.loads(data.decode('utf-8'), object_pairs_hook=unique)


def decode(path, expected):
    row = read_snapshot(path, expected)
    home = path.parent.parent
    require(type(row) is dict)
    schema, kind = row.get('schema'), row.get('kind')
    require(type(schema) is int and schema in (1,2) and kind in ('compress','extract','test'))
    keys = set('id kind title subtitle pid created srcPath destPath planned format total bucket schema passwordRequired'.split())
    if schema == 2:
        keys.add('request')
    mode = row.get('mode','')
    require(set(row) in (keys, keys | {'mode'}) and row['id'] == path.stem
            and mode in (('', 'merge','fresh') if kind == 'extract' else ('',))
            and type(row['passwordRequired']) is bool and type(row['total']) is int and row['total'] >= 0
            and type(row['created']) in (int,float) and math.isfinite(row['created']) and row['created'] > 0
            # Only offline fixtures with an impossible macOS owner, never infer death from age.
            and type(row['pid']) is int and 99999 < row['pid'] < 2**31)
    def local(value):
        require(type(value) is str and '\0' not in value)
        if value:
            p = Path(value)
            require(p.is_relative_to(home) and '..' not in p.parts and p.resolve() == p)
    for key in ('planned','srcPath','destPath','bucket'):
        local(row[key])
    for key in ('title','subtitle','format'):
        require(type(row[key]) is str)
    retry = entries = None
    if schema == 2:
        req = row['request']
        require(jobs.JobManager._valid_retry_request(kind, req) and req == jobs.safe_request(kind, req))
        local(req.get('destDir',''))
        for value in (req['inputs'] if kind == 'compress' else [req['path']]):
            local(value)
        if kind == 'compress':
            require(req.get('overwrite',False) is False)
            if 'name' in req:
                name = req['name']
                require(type(name) is str and name not in ('','.','..') and Path(name).name == name)
        if kind == 'extract':
            require(req.get('overwrite','rename') in ('rename','skip'))
        entries = req.get('entries')
        retry = {k:row[k] for k in ('id','kind','request','created','schema','passwordRequired')}
    item = {k:row[k] for k in ('id','kind','title','subtitle','srcPath','destPath','format','total')}
    item.update(mode=mode,status='active',finished=row['created'],sizeText='',
                outputs=[row['planned']] if row['planned'] else [])
    return jobs._pack(dict(item=item,retry=retry,entries=entries,legacySnapshot=expected))


def recover_one(legacy, path, *, expected):
    """Publish the interrupted row and its optional retry document in ONE commit."""
    try:
        payload = decode(path, expected)
    except (OSError,ValueError,TypeError,OverflowError,RecursionError) as exc:
        raise Frozen('invalid legacy snapshot') from exc
    with shared_lock(legacy) as check:
        require(selection._locked(legacy,check,'inspect') == ('new',0))
        binding = LeaseBinding(legacy,check)
        require(binding.folder != Path.home())
        with closing(Store(binding)) as store:
            old = store.load_confirmed()
            require(not old.generation and not old.active and not old.history and not old.overflow)
            t = Ticket(old.epoch,1,path.stem,json.loads(payload)['item']['kind'],payload)
            jobs.JobManager._validate_image(replace(old,generation=1,active=(t,)))
            row = Row(replace(t,payload=jobs.JobManager._recover(t)), 'interrupted')
            new = replace(old,generation=1,history=(row,))
            _check(new)
            jobs.JobManager._validate_image(new)
            require(store.compare_commit(old,new) is Commit.DURABLE)
            return path.stem
