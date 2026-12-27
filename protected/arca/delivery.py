"""Generated archives: explicit snapshot review, never automatic disposal."""
from pathlib import Path
import json
import os
import stat
from . import receipt, volume_delivery
from .output_family import public_names
from .job_state import Frozen, Refused


def validate(ticket):
    doc = json.loads(ticket.payload)
    split = 'volumeSet' in doc
    if split:
        volume_delivery.validate_plan(doc)
    else:
        receipt.validate_plan(doc)
    item = doc['item']
    keys = {'item', 'volumeSet', 'preservation'} if split else {'item', 'flatReceipt', 'flatPlan'}
    if doc.get('privatePath') is True:
        keys.add('privatePath')  # display policy, never a replacement for the bound path
    if (set(doc) != keys or
            set(item) != {'id', 'outputs', 'stage', 'status'} or item['id'] != ticket.job_id or
            item['status'] != 'generated' or type(item['outputs']) is not list or
            '..' in Path(item['outputs'][0]).parts):
        raise Frozen('交付票据不一致')
    return doc


def _locations(ticket, doc):
    path = Path(doc['item']['outputs'][0])
    if 'volumeSet' in doc:
        backup = doc['preservation']
        return dict(id=ticket.job_id, target=str(path), folder=str(path.parent / backup['folder']),
                    count=len(backup['copies']), bytes=sum(s[2] for s in backup['copies'].values()))
    copies = doc['flatPlan'][4]
    return dict(id=ticket.job_id, target=str(path), folder=str(path.parent / doc['item']['stage']),
                count=len(copies), bytes=sum(stamp[2] for _, stamp in copies))


def describe(ticket):
    doc = validate(ticket)
    info = _locations(ticket, doc)
    if doc.get('privatePath'):
        info.update(privatePath=True, target='', folder=Path(info['folder']).name)
    return info


def _report(doc, info, same, members):
    if doc.get('privatePath'):
        # The caller identified the target independently. Report only the
        # exact structural suffixes verified by validate_plan and copy aliases.
        split = 'volumeSet' in doc
        leaf = Path(info['target']).name
        stem = leaf[:-6] if split else leaf
        if split and stem.endswith('.rar'):
            stem = stem[:-4]
        for member in members:
            name = member.pop('name')
            if not name.startswith(stem):
                raise Refused('无法核对成员名')
            member['suffix'] = name[len(stem):]
            if split:
                del member['copy']
        info.update(privatePath=True, target='', folder=Path(info['folder']).name)
    return dict(**info, matched=same, members=members)


def inspect(ticket):
    """Only inspect the exact approved paths on explicit request. No file writes."""
    doc = validate(ticket)
    from .copy_review import locator
    info = _locations(ticket, doc)
    info['copyCode'] = locator(Path(info['folder']), doc)
    if 'volumeSet' in doc:
        backup = doc['preservation']
        same = volume_delivery.check(Path(info['target']), doc['volumeSet'], backup)
        return _report(doc, info, same, [dict(name=n, copy=n, sha256=s[3])
                    for n, s in sorted(backup['copies'].items())])
    _, parent, own, rows, copies = doc['flatPlan']
    folder = Path(info['folder'])
    def intact():
        s = folder.lstat()
        return (folder.resolve(strict=True) == folder and receipt.identity(folder.parent) == parent
                and receipt.identity(folder) == own and stat.S_IMODE(s.st_mode) == 0o700
                and s.st_uid == os.getuid() and set(os.listdir(folder)) == {receipt.MARK, *(n for n,_ in copies)}
                and (folder / receipt.MARK).lstat().st_nlink == 1
                and receipt.fingerprint(folder / receipt.MARK) == doc['flatReceipt']
                and all((folder / n).lstat().st_nlink == 1 and receipt.fingerprint(folder/n) == stamp
                        for n, stamp in copies))
    try:
        if not intact():
            raise Refused('保全副本变化，禁止移除票据')
    except (OSError, ValueError) as exc:
        raise Refused('保全副本不可核对') from exc
    try:
        same = (public_names(info['target']) == {n for n,_ in rows}
                and all((folder.parent / n).lstat().st_nlink == 1
                        and receipt.fingerprint(folder.parent/n) == stamp for n,stamp in rows))
    except (OSError, ValueError):
        same = False
    return _report(doc, info, same, [dict(name=n, copy=c, sha256=s[3])
                for (n,_),(c,s) in zip(rows,copies,strict=True)])


# Appended to delivery.py in the Beacon build. Evidence is never a job or
# permission to touch a target. Keep the original manifest bytes on restore.
def _review_file(folder):
    import re
    from .layout import require
    require(re.fullmatch(r'\.arca-(new-[a-z0-9_]{8}|preserved-[0-9a-f]{32})', folder))
    return '.arca-reviewed-' + folder[6:]


def record_review(ticket):
    from . import compat, layout
    from .first_preserve import directory, load, save, Hold
    import re
    doc = validate(ticket)
    folder = Path(_locations(ticket, doc)['folder'])
    out = folder.parent
    name = _review_file(folder.name)
    stamp = doc['preservation']['receipt'] if 'volumeSet' in doc else doc['flatReceipt']
    raw = compat.encode(['beacon-review-v1', folder.name, stamp])
    try:
        home = Path.home()
        layout.require(home.parent == layout.DATA and out.parent == home and re.fullmatch('output-[0-9a-f]{32}', out.name))
        root = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            layout.require(os.path.samestat(layout.private(home), os.fstat(root)))
            with directory(root, out.name) as fd:
                outer = doc['volumeSet']['parent'] if 'volumeSet' in doc else doc['flatPlan'][1]
                layout.require([os.fstat(fd).st_dev, os.fstat(fd).st_ino] == outer)
                # Before committing custody, sync a review intent. A crash with
                # both ticket and intent blocks backup; a fresh review may retry.
                try:
                    save(fd, name, raw, 0o600)
                except FileExistsError:
                    pass
                found, st = load(fd, name, 512)
                layout.require(found == raw and stat.S_IMODE(st.st_mode) == 0o600)
                os.fsync(fd)
                layout.require(inspect(ticket)['matched'])
        finally:
            os.close(root)
    except (OSError, Hold, ValueError) as exc:
        raise Refused('无法保存或复核接管记录，保留票据') from exc


def audit_kept(content, folder, *, fingerprint=None):
    # Closed-world comparison against the bounded snapshot only. Never open
    # an old path, infer handoff from a manifest alone, or schedule a replay.
    from . import compat
    from .layout import require
    import hashlib
    name = folder.name
    side = str(folder.parent / _review_file(name))
    raw = content[side]
    require(type(raw) is bytes and len(raw) <= 512)
    schema, tag, stamp = compat.decode(raw)
    require(schema == 'beacon-review-v1' and tag == name and raw == compat.encode([schema, tag, stamp]))
    body = content[str(folder / receipt.MARK)]
    require(type(body) is bytes and len(body) <= 8388608 and type(stamp) is list
            and stamp[2:] == [len(body), hashlib.sha256(body).hexdigest()])
    doc = compat.decode(body)
    if name.startswith('.arca-new-'):
        target = doc[3][0][0]
        require(Path(target).name == target and '\0' not in target and body == json.dumps(doc).encode('ascii'))
        receipt.validate_plan(dict(item=dict(outputs=['/' + target], stage=name), flatPlan=doc, flatReceipt=stamp))
        copies = dict(doc[4])
    else:
        target, plan, backup = doc['target'], doc['volumeSet'], doc['preservation']
        require(Path(target).name == target and backup['folder'] == name and 'receipt' not in backup)
        backup['receipt'] = stamp
        volume_delivery.validate_manifest('/'+target, plan, backup)
        require(body == volume_delivery._manifest(Path(target), plan, backup))
        copies = backup['copies']
    expected = {str(folder / receipt.MARK)}
    for member, original in copies.items():
        require(member not in ('', '.', '..') and Path(member).name == member)
        key = str(folder / member)
        data = content[key]
        actual = fingerprint(data) if fingerprint else [len(data), hashlib.sha256(data).hexdigest()]
        require(original[2:] == actual)
        expected.add(key)
    require({k for k in content if k.startswith(str(folder) + '/')} == expected)
    return side
