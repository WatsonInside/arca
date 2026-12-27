"""Offline salvage of a held, private installation. Never open a public member.

inspect/export read only the ticket's independent copies. check can still verify
the new set against a confirmed ticket after those originals become unreadable.
No action here settles a claim, grants delivery, or changes the task database.
"""
from contextlib import closing, contextmanager
import hashlib
import os
from pathlib import Path
import re
import stat

from . import compat, install_review, layout, merge_copy, receipt
from .extract_stage import directory, _digest
from .job_sqlite import Store
from .shared_lock import LeaseBinding, shared_lock
from .recovery_cli import space

require = install_review.require


def _plan(image):
    inventory = install_review.inventory(image)
    require(len(image.active) == 1 and not image.releases and not image.deliveries)
    ticket, = image.active
    plan, = inventory['plans']
    doc = compat.decode(ticket.payload.encode('utf-8'))
    item = doc['item']
    require(plan['job'] == ticket.job_id and plan['phase'] == 'install'
            and item['mode'] == 'overwrite-install-pending' and item['status'] == 'active'
            and re.fullmatch('output-[0-9a-f]{32}', plan['folder'])
            and item['destPath'] == str(Path.home() / plan['folder']))
    if plan['kind'] == 'split':
        saved = doc['preservation']
        parent, bank = doc['volumeSet']['parent'], saved['directory']
        files, mark, optional = sorted(saved['copies'].items()), saved['receipt'], set()
    else:
        _, parent, bank, rows, files = doc['flatPlan']
        mark, optional = doc['flatReceipt'], {n for n, _ in rows}
    require(len(files) == plan['members'] and not optional.intersection({receipt.MARK, *dict(files)}))
    for name, _ in files:
        require(name not in ('', '.', '..', receipt.MARK) and Path(name).name == name and '\0' not in name)
    return plan, parent, bank, files, mark, optional


@contextmanager
def _source(owner, details):
    plan, parent, bank, files, mark, optional = details
    out, folder = plan['folder'], plan['preservation']
    # Flat originals may share an inode with a public name. They are allowed
    # directory entries, never fallbacks for a missing or damaged clone.
    expected = {receipt.MARK: mark, **dict(files)}
    with merge_copy.folder(owner, out) as dest, merge_copy.folder(dest, folder) as src:
        def snapshot():
            dirs = []
            for fd, name, child, identity in ((owner, out, dest, parent), (dest, folder, src, bank)):
                s = os.fstat(child)
                require(name in os.listdir(fd) and os.path.samestat(s, os.stat(name, dir_fd=fd, follow_symlinks=False))
                        and merge_copy.identity(s) == identity and s.st_mode == stat.S_IFDIR | 0o700
                        and s.st_uid == os.getuid())
                dirs.append((s.st_mtime_ns, s.st_ctime_ns))
            names = set(os.listdir(src))
            require(expected.keys() <= names <= expected.keys() | optional)
            seen = {}
            for name, ref in expected.items():
                info = os.stat(name, dir_fd=src, follow_symlinks=False)
                require(compat.regular(info) == ref[:2] and info.st_size == ref[2])
                seen[name] = info
            return (dirs, names, {n:merge_copy.stamp(s) for n,s in seen.items()}), seen

        initial, seen = snapshot()
        for name, ref in expected.items():
            require(_digest(src, name, seen[name], 1).hex() == ref[3])
        require(initial == snapshot()[0])
        yield src, seen
        require(initial == snapshot()[0])


def _record(root, files, token, *, sealed):
    expected = {f'part-{i}' for i in range(len(files))}
    if sealed:
        expected.add('receipt')
    require(set(os.listdir(root)) == expected)
    records = {}
    for i, (_, ref) in enumerate(files):
        name = f'part-{i}'
        s = os.stat(name, dir_fd=root, follow_symlinks=False)
        row = merge_copy.stamp(s)
        require(row[0] == ref[0] and row[1] != ref[1] and row[2:4] == [stat.S_IFREG | 0o600, ref[2]]
                and _digest(root, name, s, 1).hex() == ref[3])
        records[name] = row
    raw = compat.encode(['install-copy-v1', token, merge_copy.identity(os.fstat(root)), records])
    value = hashlib.sha256(raw).digest()
    if sealed:
        s = os.stat('receipt', dir_fd=root, follow_symlinks=False)
        require(merge_copy.stamp(s)[2:4] == [stat.S_IFREG | 0o600, len(value)]
                and _digest(root, 'receipt', s, 1) == hashlib.sha256(value).digest())
    require(set(os.listdir(root)) == expected)
    for name, row in records.items():
        require(merge_copy.stamp(os.stat(name, dir_fd=root, follow_symlinks=False)) == row)
    return value


def locator(profile, seal, payload):
    token = hashlib.sha256(compat.encode(['install-export-v1', profile, seal, payload])).hexdigest()
    return token, 'install-copy-' + hashlib.sha256(('slot:' + token).encode('ascii')).hexdigest()[:32]


def _review(store, owner, opts):
    home = Path.home()
    legacy = store.binding.home
    require(store.review_only)
    image = store.load_confirmed()
    details = _plan(image)
    plan, _, _, files, _, _ = details
    token, slot = locator(legacy.name, store.seal.value.hex(), image.active[0].payload)
    result = dict(job=plan['job'], kind=plan['kind'], members=len(files), bytes=sum(r[2] for _,r in files),
                  copy=slot, next='hold')

    def check():
        store._check_source()
        store.seal.verify(rows=True)
        compat.check_app(legacy)
        require(os.path.samestat(os.fstat(owner), layout.private(home)))

    check()
    created = None
    if opts.action == 'install-check':
        require(opts.copy == slot)
    else:
        with _source(owner, details) as (src, seen):
            check()
            if opts.action == 'install-inspect':
                return dict(result, digest=token, observed='backup-only',
                            notice='已核对独立保全件。编号只表示预定位置，不代表已另存。未检查公开文件，无法确认交付，请保留全部现场。')
            require(opts.action == 'install-export' and opts.confirm == token)
            space(home, [32, *(r[2] for _,r in files)])
            with merge_copy.folder(owner, slot, True) as root:
                for i, (name, ref) in enumerate(files):
                    row = merge_copy.stamp(seen[name])[:-1] + [ref[3]]
                    merge_copy.transfer(src, name, row, root, store.binding.check, index=i)
                created = _record(root, files, token, sealed=False)
                os.fsync(root)
                check()
                space(home, [len(created)])
                with merge_copy.fresh(root, 'receipt') as fd:
                    merge_copy.write(fd, created)
            os.fsync(owner)
    check()
    require(slot in os.listdir(owner))
    with merge_copy.folder(owner, slot) as root:
        actual = _record(root, files, token, sealed=True)
        require(created is None or actual == created)
    require(slot in os.listdir(owner))
    check()
    return dict(result, receipt=actual.hex(), observed='copy-only',
                notice='只核对另存件与已封存票据。未证明公开文件、原保全件当前状态或归档可用性。未交付、未解除挂起，请保留全部现场。')


def run(legacy, opts):
    if opts.action == 'install-export':
        require(opts.writers_stopped and opts.copy is None and opts.confirm
                and re.fullmatch('[0-9a-f]{64}', opts.confirm))
    else:
        require(not opts.writers_stopped and opts.confirm is None and (
            (opts.action == 'install-inspect' and opts.copy is None) or
            (opts.action == 'install-check' and opts.copy and re.fullmatch('install-copy-[0-9a-f]{32}', opts.copy))))
    home = Path.home()
    require(compat.receipt(legacy) and compat.app_home(legacy) == home)
    with shared_lock(legacy) as check, closing(Store(LeaseBinding(legacy, check), review_only=True)) as store:
        with directory(home, expected=layout.private(home)) as owner:
            return _review(store, owner, opts)
