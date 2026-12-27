"""Settle an interrupted install as history, not as delivery.

No public path is inspected. Keep the exact intent for permanent write claims,
and expose only a redacted card. The operator must independently stop writers.
"""
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import time

from . import compat, install_copy as copies, layout, merge_copy, profile
from .extract_stage import directory
from .install_review import require
from .job_sqlite import Store
from .job_state import Commit, Image, Row, _check, retain
from .jobs import JobManager, _pack
from .merge_close import boundary
from .recovery_cli import space
from .shared_lock import LeaseBinding, shared_lock


def _card(intent, slot, when):
    original = intent['item']
    require(type(when) is float and 0 < when < 253402300800)
    return dict(id=original['id'], kind='compress', title='归档安装中断', subtitle='',
                srcPath='', destPath='', format='', outputs=[], sizeText='',
                status='interrupted', finished=original['finished'], recoveredAt=when,
                note='安装中断，已人工封存。公开文件未核对，未交付，原目标仍受保护。保留全部现场，不可重试。副本编号：'+slot,
                result=dict(interrupted=True, mode=original['mode'], expected=original['total'], retryable=False))


def _decision(ticket, generation, details, profile_name, seal, scope, receipt):
    plan, _, _, files, _, _ = details
    preview, slot = copies.locator(profile_name, seal, ticket.payload)
    result = dict(job=ticket.job_id, generation=generation, kind=plan['kind'], members=len(files),
                  bytes=sum(ref[2] for _,ref in files), copy=slot, preview=preview, receipt=receipt,
                  next='install-close', notice='已核对原保全件与另存件。请独立核对并停止全部写入。只记录中断，原目标继续受保护；未检查公开文件，不续装、不交付、不清理。')
    raw = compat.encode(['install-close-v1', profile_name, ticket.epoch, ticket.serial, scope, result])
    result['digest'] = hashlib.sha256(raw).hexdigest()
    return result


def validate(ticket, doc, generation):
    """Rebuild the sealed intent in isolation; never follow its stored paths."""
    require(set(doc) == {'item','retry','entries','installIntent','installClosure'}
            and doc['retry'] is doc['entries'] is None and ticket.kind == 'compress')
    intent, record = doc['installIntent'], doc['installClosure']
    require(set(record) == {'profile','seal','scope','decision'} and type(intent) is dict
            and not {'installClosure','installIntent'}.intersection(intent))
    name, seal, scope, decision = (record[k] for k in ('profile','seal','scope','decision'))
    gen = decision['generation']
    require(re.fullmatch('legacy-[0-9a-f]{32}', name) and compat.app_home(profile.root()/name) == Path.home()
            and re.fullmatch('R[0-9a-f]{64}', bytes.fromhex(seal).decode('ascii'))
            and bytes.fromhex(seal).hex() == seal and re.fullmatch('[0-9a-f]{64}', decision['receipt'])
            and type(scope) is list and len(scope) == 2 and all(type(n) is int and n >= 0 for n in scope)
            and type(gen) is int and ticket.serial <= gen < generation)
    original = replace(ticket, payload=_pack(intent))
    details = copies._plan(Image(ticket.epoch, gen, active=(original,)))
    expected = _decision(original, gen, details, name, seal, scope, decision['receipt'])
    require(_pack(expected) == _pack(decision) and _pack(doc['item']) == _pack(
        _card(intent, expected['copy'], doc['item']['recoveredAt'])))
    return details


def _verify(details, token, slot):
    home = Path.home()
    with directory(home, expected=layout.private(home)) as owner, copies._source(owner, details):
        require(slot in os.listdir(owner))
        with merge_copy.folder(owner, slot) as root:
            receipt = copies._record(root, details[3], token, sealed=True)
        require(slot in os.listdir(owner) and os.path.samestat(os.fstat(owner), layout.private(home)))
        return receipt.hex()


def proposal(store, image):
    scope = boundary(store)
    details = copies._plan(image)
    ticket, = image.active
    name, seal = store.binding.home.name, store.seal.value.hex()
    token, slot = copies.locator(name, seal, ticket.payload)
    receipt = _verify(details, token, slot)
    require(boundary(store) == scope)
    decision = _decision(ticket, image.generation, details, name, seal, scope, receipt)
    return dict(profile=name, seal=seal, scope=scope, decision=decision)


def interrupted(image, record):
    ticket, = image.active
    intent = json.loads(ticket.payload)
    item = _card(intent, record['decision']['copy'], time.time())
    doc = dict(item=item, retry=None, entries=None, installIntent=intent, installClosure=record)
    row = Row(replace(ticket, payload=_pack(doc)), 'interrupted')
    history, overflow = retain((row,)+image.history, image.overflow, image.history_limit)
    require(len(history)+len(overflow) == len(image.history)+len(image.overflow)+1)
    after = replace(image, generation=image.generation+1, active=(), history=history, overflow=overflow)
    _check(after)
    JobManager._validate_image(after)
    return after


def status(store, image, slot):
    JobManager._validate_image(image)
    rows = ((row.ticket, json.loads(row.ticket.payload)) for row in image.history + image.overflow
            if row.status == 'interrupted' and row.ticket.kind == 'compress')
    (ticket, doc), = [(t,d) for t,d in rows if 'installClosure' in d
                      and d['installClosure']['decision']['copy'] == slot]
    record = doc['installClosure']
    require(record['profile'] == store.binding.home.name and boundary(store) == record['scope'])
    decision = record['decision']
    details = validate(ticket, doc, image.generation)
    require(_verify(details, decision['preview'], slot) == decision['receipt']
            and boundary(store) == record['scope'])
    return dict(job=ticket.job_id, decision=decision['digest'], generation=decision['generation']+1,
                receipt=decision['receipt'], copy=slot, originalJob='interrupted',
                notice='已查到中断记录并核对两份保全件。未检查公开文件，未交付。原目标仍受保护，请保留全部现场，勿重试。')


def run(legacy, opts):
    writing = opts.action == 'install-close'
    require(opts.action in ('install-locate','install-close','install-status'))
    require(opts.writers_stopped is writing and (bool(re.fullmatch('[0-9a-f]{64}', opts.confirm or ''))
            if writing else opts.confirm is None))
    require(opts.copy is None if opts.action == 'install-locate' else re.fullmatch('install-copy-[0-9a-f]{32}',opts.copy or ''))
    with shared_lock(legacy) as check:
        binding = LeaseBinding(legacy, check)
        with closing(Store(binding, review_only=True)) as store:
            before = store.load_confirmed()
            if opts.action == 'install-status':
                return status(store, before, opts.copy)
            record = proposal(store, before)
            decision = record['decision']
            if not writing:
                return decision
            require(opts.confirm == decision['digest'] and opts.copy == decision['copy'])
        after = interrupted(before, record)
        space(Path.home(), [])
        with closing(Store(binding)) as store:
            current = store.load_confirmed()
            require(current == before and proposal(store, current) == record)
            space(Path.home(), [])
            require(store.compare_commit(current, after) is Commit.DURABLE)
        with closing(Store(binding, review_only=True)) as store:
            confirmed = store.load_confirmed()
            require(confirmed == after)
            return status(store, confirmed, opts.copy)
