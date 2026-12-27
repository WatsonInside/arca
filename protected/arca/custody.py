"""Outstanding delivery tickets reserve names AND objects until explicit handoff.

Never traverse a claim to decide whether its owner still exists: a missing or
renamed result is still claimed. Only inspect a separately authorized destination.
"""
from pathlib import Path
from dataclasses import dataclass, replace
import json
import os
import re

from . import delivery
from .output_family import key as _key, related
from .job_state import Refused


def conflicts(tickets, target, parent, identities, *, verified=False):
    """Compare bound evidence, including absent names, without opening claims.

    Set verified only after authorizing the actual output directory. This also
    checks live ancestor identities, e.g. a renamed preservation directory.
    """
    path = Path(target)
    guard = Guard(tickets)
    owner = tuple(parent)
    found = guard.matches(path, owner)
    if verified:
        if path.parent.resolve(strict=True) != path.parent or _id(path.parent.stat()) != owner:
            raise Refused('输出目录已变化')
        found.update(guard.directory(path.parent))
    else:
        for ancestor in path.parents:
            if ancestor.name:
                found.update(guard.matches(ancestor, None))
    for stamp in identities.values():
        obj = tuple(stamp[:2])
        found.update(guard.objects.get(obj, ()))
        found.update(guard.folders.get(obj, ()))
    return [dict(id=i, kind=k) for i,k in guard.order if (i,k) in found]


def affected(image, plan, *, verified=False):
    return conflicts(claims(image), plan['target'], plan['parent'], plan['identities'], verified=verified)


def claims(image):
    # A sealed installation owns the same names before and after generated().
    # Use the durable plan, not the job card or a speculative filesystem scan.
    result = []

    def reserve(ticket, doc):
        item = doc['item']
        plan = {k: doc[k] for k in (('volumeSet','preservation') if 'volumeSet' in doc
                                  else ('flatPlan','flatReceipt'))}
        plan['item'] = dict(id=ticket.job_id, outputs=item['outputs'], stage=item['stage'], status='generated')
        result.append(replace(ticket, payload=json.dumps(plan)))

    for ticket in image.active:
        if ticket.kind == 'compress':
            doc = json.loads(ticket.payload)
            if doc['item']['mode'] in ('install-pending', 'overwrite-install-pending'):
                reserve(ticket, doc)
    # Only the normalized in-memory claim is shared with Guard. The retained
    # original is never in deliveries and cannot be handed off as generated.
    for row in image.history + image.overflow:
        if row.status == 'interrupted' and row.ticket.kind == 'compress':
            doc = json.loads(row.ticket.payload)
            if 'installClosure' in doc:
                reserve(row.ticket, doc['installIntent'])
    return image.deliveries + tuple(result) if result else image.deliveries


@dataclass(frozen=True, slots=True)
class Reservations:
    # Display provenance stays outside the normalized tickets. Never change
    # the storage schema or the set of names/inodes reserved across closure.
    tickets: tuple
    closed: frozenset
    installing: frozenset

    def __iter__(self):
        return iter(self.tickets)


def reservations(image):
    held = claims(image)
    if held is image.deliveries:
        return held  # Preserve snapshot identity for delivery-only previews.
    active = {t.serial for t in image.active}
    live = active | {t.serial for t in image.deliveries}
    # The validated image has unique serials and unambiguous visible IDs.
    return Reservations(held, frozenset(t.job_id for t in held if t.serial not in live),
                        frozenset(t.job_id for t in held if t.serial in active))


def reason(tickets, ids):
    if isinstance(tickets, Reservations):
        if not tickets.closed.isdisjoint(ids):
            return 'closed'
        if not tickets.installing.isdisjoint(ids):
            return 'installing'
    return 'pending'


def message(tickets, ids):
    return {'closed': '中断安装已封存，原输出位置仍受保护。不能覆盖，请另选位置。',
            'installing': '归档安装尚未结束，目标受保护。请稍后重新核对或另选位置。',
            'pending': '目标涉及待接管归档。请先核对交付票据或另存，不能覆盖。'}[reason(tickets, ids)]


def repair_block(image):
    """Classify only after the full write barrier, from the same immutable image."""
    held = reservations(image)
    if not held:
        return None
    # A closure survives handoff of every unrelated delivery. Never suggest
    # that accepting a different file will unlock in-place PAR2 writes.
    state = reason(held, {t.job_id for t in held})
    if state == 'closed':
        return '中断安装已封存，原输出位置仍受保护。无法确认修复范围，只能校验，不能原地修复。'
    if state == 'installing':
        return '归档安装尚未结束。无法确认修复范围，只能校验，不能原地修复。'
    return '存在待接管归档，无法确认修复范围，请先核对交付票据。'


def _id(st):
    return st.st_dev, st.st_ino


def _bases(name):
    yield name
    for i, c in enumerate(name):
        if c == '.' and i and related(name[i:]):
            yield name[:i]


class Guard:
    """Index a fixed set of claims once, including missing names and renamed objects."""
    def __init__(self, tickets):
        self.tickets = tickets
        self.order = []
        self.names, self.objects, self.folders, self.bases = {}, {}, {}, {}
        for ticket in tickets:
            d = delivery.validate(ticket)
            p = Path(d['item']['outputs'][0])
            split = 'volumeSet' in d
            if split:
                v, b = d['volumeSet'], d['preservation']
                parent, name, backup = v['parent'], p.name[:-6], b['folder']
                folders = (b['directory'], v['directory'])
                stamps = (*v['members'].values(), *b['copies'].values(), b['receipt'])
                members = (p.name,)
            else:
                _, parent, folder, rows, copies = d['flatPlan']
                name, backup = p.name, d['item']['stage']
                folders = (folder,)
                stamps = (*(s for _, s in rows + copies), d['flatReceipt'])
                members = tuple(n for n, _ in rows)
            key = ticket.job_id, 'volumes' if split else 'archive'
            self.order.append(key)
            for root in (tuple(parent), _key(str(p.parent))):
                # The split rename can leave the original stage absent. Keep
                # that spelling bound to its owner as well as the moved inode.
                for n in (name, backup, name + '.parts', d['item']['stage'], *members):
                    folded = _key(n)
                    self.names.setdefault((root, folded), set()).add(key)
                    # Also block a proposed base that would own a claimed
                    # member. Do not transitively merge independent siblings.
                    for base in _bases(folded):
                        self.bases.setdefault((root, base), set()).add(key)
            for folder in folders:
                self.folders.setdefault(tuple(folder), set()).add(key)
            for stamp in stamps:
                self.objects.setdefault(tuple(stamp[:2]), set()).add(key)

    def matches(self, path, parent, identity=None):
        # Also reserve potential sidecars not listed in an earlier generation.
        name = _key(path.name)
        bases = tuple(_bases(name))
        found = set(self.folders.get(parent, ()))
        for root in (parent, _key(str(path.parent))):
            found.update(self.bases.get((root, name), ()))
            for base in bases:
                found.update(self.names.get((root, base), ()))
        found.update(self.objects.get(identity, ()))
        found.update(self.folders.get(identity, ()))
        if not found and re.fullmatch(r'\.arca-(?:new-[a-z0-9_]{8}|preserved-[a-f0-9]{32})', name):
            # Private staging can exist before the first durable receipt.
            # Never adopt this namespace as an output, even after handoff.
            raise Refused('不能向归档保全目录写入')
        return found

    def directory(self, path):
        # Only follow the selected, canonical output. Never open a stored path.
        path = Path(path).resolve(strict=True)
        found = set()
        ident = _id(path.stat())
        while path.name:
            parent = _id(path.parent.stat())
            found.update(self.matches(path, parent, ident))
            ident, path = parent, path.parent
        return found

    def prospective(self, path):
        p = Path(path).absolute()
        if '..' in p.parts:
            raise Refused('解压位置不明确')
        missing = []
        while not p.exists():
            if p.is_symlink() or not p.name:
                raise Refused('解压位置不可核对')
            missing.append(p.name)
            p = p.parent
        p = p.resolve(strict=True)
        found = self.directory(p)
        ident = _id(p.stat())
        for name in reversed(missing):
            p = p / name
            found.update(self.matches(p, ident))
            ident = None
        return found

    def archive(self, path):
        p = Path(path)
        parent = p.parent.resolve(strict=True)
        return self.directory(parent) | self.matches(parent / p.name, _id(parent.stat()))

    def exchange(self, plan):
        found = self.directory(plan.dest)
        for path, stamp in plan.files.items():
            found.update(self.matches(plan.dest / path, plan.folders[path.parent], stamp[:2]))
        for path, identity in plan.folders.items():
            if path.name:
                found.update(self.matches(plan.dest / path, plan.folders[path.parent], identity))
        return found

    def require(self, path, fd, name):
        self.reject(self.matches(path / name, _id(os.fstat(fd))))

    def reject(self, found):
        if found:
            raise Refused(message(self.tickets, {i for i, _ in found}))

    def warning(self, found):
        return warning(self.tickets, [dict(id=i, kind=k) for i, k in sorted(found)])


def warning(tickets, blocked):
    # pendingDeliveries is the legacy conflict list, not a handoff grant.
    ids = {row['id'] for row in blocked}
    return dict(ok=False, error=message(tickets, ids), protection=reason(tickets, ids),
                pendingDeliveries=blocked)
