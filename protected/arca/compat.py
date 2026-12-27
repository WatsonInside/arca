"""Offline 1.3 fixture import. A donor name selects exactly one fresh destination.

The old lock coordinates participating writers, not hostile processes. The
new databases never read mutable JSON on reopen. No auto-resume of a partial
import and no copying opaque files, credentials, requests or diagnostic text.
"""
from contextlib import contextmanager
import fcntl
import hashlib
import json
import math
import os
from pathlib import Path
import re
import stat
import uuid

from . import profile
from .job_state import Frozen, LIMIT
from .rollback_ticket import save, sync_dir


def require(ok):
    if not ok:
        raise Frozen('incompatible or incomplete synthetic import')


def encode(obj):
    return json.dumps(obj, allow_nan=False, sort_keys=True, separators=(',', ':')).encode('ascii')


def unique(pairs):
    value = dict(pairs)
    require(len(value) == len(pairs))
    return value


def decode(raw):
    try:
        return json.loads(raw.decode('utf-8'), object_pairs_hook=unique,
                          parse_constant=lambda _: require(False))
    except (ValueError, RecursionError):
        raise Frozen('invalid fixture JSON') from None


def dirs(root):
    paths = (root, root/'Library', root/profile.LEGACY_SLOT.parent, root/profile.LEGACY_SLOT)
    keys = []
    for path in paths:
        s = path.lstat()
        require(stat.S_ISDIR(s.st_mode) and s.st_uid == os.getuid() and not s.st_mode & 0o077)
        keys.append([s.st_dev, s.st_ino])
    return keys


def regular(s):
    require(stat.S_ISREG(s.st_mode) and s.st_nlink == 1 and s.st_uid == os.getuid()
            and not s.st_mode & 0o077)
    return [s.st_dev, s.st_ino]


def read(path, bound):
    with open(path, 'rb', opener=lambda p,f: os.open(p,f|os.O_NOFOLLOW|os.O_NONBLOCK)) as stream:
        def stamp(s):
            return regular(s) + [s.st_size, s.st_mtime_ns, s.st_ctime_ns]
        key = stamp(os.fstat(stream.fileno()))
        require(key[2] <= bound)
        raw = stream.read(bound+1)
        require(len(raw) == key[2] and stamp(os.fstat(stream.fileno())) == key == stamp(path.lstat()))
        return raw


@contextmanager
def donor_lock(home):
    profile.require_home(home)
    donor = home.with_name('donor-' + home.name[7:])
    keys = dirs(donor)
    lock = donor/profile.LEGACY_SLOT/'instance.lock'
    # Missing or inaccessible old locks are a refusal, never permission to
    # create them. No announcement or permission change on the donor.
    fd = os.open(lock, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    owner = os.getpid()
    acquired = False
    try:
        token = keys + [regular(os.fstat(fd))]
        def check():
            require(dirs(donor) + [regular(lock.lstat())] == token and regular(os.fstat(fd)) == token[-1])
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        acquired = True
        check()
        yield token, check
        check()
    finally:
        try:
            if acquired and os.getpid() == owner:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def app_home(home):
    profile.require_home(home)
    return home.with_name('run-' + uuid.uuid5(uuid.NAMESPACE_URL, 'i01:settings:' + home.name).hex)


def receipt(home):
    data = read(home/profile.SNAPSHOT/'source.json', 16384)
    if data == b'[]\n':
        return None
    value = decode(data)
    require(type(value) is dict and value.get('profile') == home.name)
    if value.get('schema') == 'synthetic-empty-v1':
        from .layout import PACKAGED
        require(PACKAGED and value == empty_receipt(home))
    elif value.get('schema') == 'synthetic-restore-v1':
        from .layout import PACKAGED
        require(PACKAGED and value['app'] == dirs(app_home(home))
                and re.fullmatch('[0-9a-f]{64}', value['checkpoint'])
                and set(value) == {'schema','profile','app','checkpoint','rows','skipped_settings','unread_entries'}
                and type(value['rows']) is int and 0 <= value['rows'] <= LIMIT
                and value['skipped_settings'] == value['unread_entries'] == 0)
    else:
        require(value.get('schema') == 'synthetic-copy-v1')
    return value


def empty_receipt(home):
    return dict(schema='synthetic-empty-v1', profile=home.name, app=dirs(app_home(home)),
                rows=0, skipped_settings=0, unread_entries=0)


def prepare_settings(app, prefs):
    for directory in (app,app/'Library',app/profile.LEGACY_SLOT.parent,app/profile.LEGACY_SLOT):
        directory.mkdir(mode=0o700)
        sync_dir(directory.parent)
    settings = app/profile.LEGACY_SLOT/'settings.json'
    save(settings, encode(prefs))
    return settings


def check_app(home):
    info = receipt(home)
    if info is not None:
        app = app_home(home)
        require(Path.home() == app and dirs(app) == info['app'] and all(
            os.environ.get(k) == str(app) for k in ('HOME','ARCA_HOME','TMPDIR','CFFIXED_USER_HOME')))
        prefs = decode(read(app/profile.LEGACY_SLOT/'settings.json', 262144))
        require(type(prefs) is dict and prefs.get('passwordAuth') in ('off','touchid'))


def preferences(raw):
    from .engine import CREATE_FORMATS, SPLIT_PRESETS, METHOD_LABELS
    from .settings import DEFAULTS
    require(type(raw) is dict)
    out = dict(DEFAULTS)
    # Never enable unattended work, overwrite, telemetry or remote checks from a copy.
    out.update(anonymousStats=False, statsPrompted=False, checkEngineUpdates=False, checkAppUpdates=False)
    choices = {'format': CREATE_FORMATS, 'level': range(6), 'method': METHOD_LABELS,
               'appearance': ('system','light','dark'), 'overwrite': ('rename','skip'),
               'serviceFormat': ('', *CREATE_FORMATS), 'passwordAuth': ('off','touchid'),
               'threads': range(257), 'par2Percent': range(101)}
    skipped = 0
    for key, value in raw.items():
        if key in ('splitId','splitBytes'):
            continue
        if key in ('excludeMeta','encryptNames','suppressSound','autoFolder') and type(value) is bool:
            out[key] = value
        elif key in choices and type(value) is type(DEFAULTS[key]) and value in choices[key]:
            out[key] = value
        elif key == 'passwordAuth':
            raise Frozen('invalid credential protection setting')
        # Compare with what will actually be saved: offline defaults differ
        # from the donor's update and telemetry defaults.
        elif key not in out or type(value) is not type(out[key]) or value != out[key]:
            skipped += 1
    preset = raw.get('splitId', 'none')
    sizes = {p['id']:p['bytes'] for p in SPLIT_PRESETS if p['bytes'] >= 0}
    if type(preset) is str and preset in sizes and type(raw.get('splitBytes',0)) is int and raw.get('splitBytes',0) in (0,sizes[preset]):
        out.update(splitId=preset, splitBytes=sizes[preset])
    else:
        skipped += 1
    return out, skipped


def row(item):
    from .jobs import _pack
    fields = {'id','kind','title','subtitle','finished','outputs','srcPath','destPath','format','sizeText','status','result'}
    require(type(item) is dict)
    interrupted = item.get('status') == 'interrupted'
    require(set(item) == (fields | {'note','recoveredAt'} if interrupted else fields))
    def text(s):
        return type(s) is str and len(s) <= 4096 and '\0' not in s and not re.search('[\ud800-\udfff]',s)
    def timestamp(v):
        return type(v) in (int,float) and 0 < v < 253402300800 and math.isfinite(v)
    require(all(text(item[k]) for k in fields - {'finished','outputs','result'}))
    require(re.fullmatch('[a-f0-9]{12}',item['id']) and item['kind'] in ('test','compress','extract','par2'))
    require(timestamp(item['finished']) and type(item['outputs']) is list and all(map(text,item['outputs'])))
    result = item['result']
    require(type(result) is dict)
    clean = dict(item, result={})
    if interrupted:
        require(timestamp(item['recoveredAt']) and result.get('interrupted') is True)
        clean.update(note='旧版中断任务，结果未核对；请检查产物后手动重新选择，不能直接重试。',
                     result=dict(interrupted=True, mode='legacy', expected=0, retryable=False))
    else:
        require(item['status'] == 'done')
        if type(result.get('parts')) is int and 0 < result['parts'] <= 1000000:
            clean['result']['parts'] = result['parts']
    return clean, _pack(dict(item=clean,retry=None,entries=None))


def snapshot(folder):
    names = {p.name for p in folder.iterdir()}
    require('instance.lock' in names)
    # 1.3 opens these literal paths. A different directory spelling can still
    # resolve on APFS: never turn that into empty history or protection off.
    limits = {'settings.json': 262144, 'history.json': 4194304}
    pending = 'settings.json.auth-pending'
    reserved = {*limits, pending, 'instance.lock'}
    require(all(n.casefold() not in reserved or n in reserved for n in names))
    require(pending not in names)
    # Only ENOENT means absent. lstat also detects dangling links and volume
    # aliases not covered by Unicode case folding, without reading their data.
    for name in reserved - names:
        try:
            (folder/name).lstat()
        except FileNotFoundError:
            continue
        raise Frozen('ambiguous synthetic import entry')
    blobs = {n:read(folder/n,b) for n,b in limits.items() if n in names}
    return blobs, len(names) - len(blobs) - 1


def _plan(folder, key):
    blobs, unknown = snapshot(folder)
    prefs, skipped = preferences(decode(blobs.get('settings.json',b'{}')))
    history = decode(blobs.get('history.json',b'[]'))
    require(type(history) is list and len(history) <= LIMIT)
    rows = tuple(map(row,history))
    require(len({r[0]['id'] for r in rows}) == len(rows))
    summary = dict(donor=key, fingerprints={n:hashlib.sha256(v).hexdigest() for n,v in blobs.items()},
                   rows=len(rows),skipped_settings=skipped,unread_entries=unknown)
    return summary, blobs, prefs, rows


def preview(donor):
    require(donor.parent == profile.root() and re.fullmatch('donor-[0-9a-f]{32}',donor.name))
    home = donor.with_name('legacy-' + donor.name[6:])
    with donor_lock(home) as (key, check):
        summary, *_ = _plan(donor/profile.LEGACY_SLOT, key)
        check()
        return summary


def import_once(donor, *, barrier=lambda step: None, reviewed=None):
    require(donor.parent == profile.root() and re.fullmatch('donor-[0-9a-f]{32}',donor.name))
    home = donor.with_name('legacy-' + donor.name[6:])
    app = app_home(home)
    with donor_lock(home) as (key, check):
        if os.path.lexists(home):
            # Never seed again, including after history was cleared or after a crash.
            profile.boundary(home)
            profile.published(home)
            info = receipt(home)
            require(info and info['donor'] == key and dirs(app) == info['app'])
            return home, 'existing'
        folder = donor/profile.LEGACY_SLOT
        summary, blobs, prefs, rows = _plan(folder, key)
        # Bind consent to the bytes actually used, not an earlier unlocked read.
        if reviewed is not None:
            require(encode(summary) == reviewed)
        barrier('validated')
        require(not os.path.lexists(home.with_name('run-'+home.name[7:])))
        settings = prepare_settings(app, prefs)
        info = dict(schema='synthetic-copy-v1',profile=home.name,app=dirs(app),**summary)
        barrier('settings')
        profile._prepare(home, encode(info), rows=rows)
        barrier('staged')
        check()
        require(receipt(home) == info and dirs(app) == info['app'] and read(settings,262144) == encode(prefs))
        require(snapshot(folder) == (blobs,summary['unread_entries']))
        profile._publish(home)
        barrier('published')
        profile.published(home)
        return home, 'imported'
