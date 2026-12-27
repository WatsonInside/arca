"""Offline metadata-only close. No replay, repair, cleanup or delivery.

The copy and the original scene are observations under a cooperative lease,
not an assertion of atomicity with SQLite. The operator must stop all writers.
"""
from contextlib import closing
from dataclasses import replace
import hashlib
import json
import os
from pathlib import Path
import re
import time

from . import archtxn, compat, layout, merge_review as review, profile
from .extract_stage import directory
from .job_sqlite import Store
from .job_state import Commit, Row, _check, retain
from .jobs import JobManager, _pack
from .merge_copy import preserve
from .merge_review import require
from .recovery_cli import space
from .shared_lock import LeaseBinding, shared_lock


def boundary(store):
    legacy = store.binding.home
    require(compat.receipt(legacy) and compat.app_home(legacy) == Path.home())
    compat.check_app(legacy)
    store._check_source()
    store.seal.verify(rows=True)
    # archtxn._root() creates directories; a missing inventory is not empty.
    root = Path.home()/profile.LEGACY_SLOT/archtxn._STATE_DIR
    with directory(root, expected=layout.private(root)) as fd:
        require(not os.listdir(fd))
        info = os.fstat(fd)
        return [info.st_dev, info.st_ino]


def proposal(store, image):
    require(not image.deliveries and not image.releases and len(image.active) == 1)
    scope = boundary(store)
    report = review.inspect_store(store, image, locate=True)
    item, plan = review.validate(image)
    require(scope == boundary(store))
    result = dict(report, job=item['id'], phase=plan['phase'], generation=image.generation,
                  next='merge-close', notice='请独立检查新旧副本并停止全部写入。确认只将原任务记为中断；目标可能混有新旧文件。不会续装、回退、交付或删除现场。')
    result['digest'] = hashlib.sha256(compat.encode(['merge-close-v1',store.binding.home.name,scope,result])).hexdigest()
    return result


def interrupted(image, decision):
    ticket, = image.active
    doc = json.loads(ticket.payload)
    item = doc['item']
    # Preserve the original plan, pending marker and both path references.
    # The payload status must agree with the new row; no retry document exists.
    item.update(status='interrupted', recoveredAt=time.time(),
                note='合并中断，已人工封存。目标可能混有新旧文件；保留全部现场，不可重试。副本编号：'+decision['copy'],
                result=dict(interrupted=True, mode=item.pop('mode'), expected=item.pop('total'),retryable=False))
    doc['mergeClosure'] = decision
    row = Row(replace(ticket, payload=_pack(doc)), 'interrupted')
    history, overflow = retain((row,)+image.history, image.overflow, image.history_limit)
    require(len(history)+len(overflow) == len(image.history)+len(image.overflow)+1)
    after = replace(image, generation=image.generation+1, active=(), history=history, overflow=overflow)
    _check(after)
    JobManager._validate_image(after)
    return after


def status(store, image, copy):
    """Readback, including after lost acknowledgement. Never resubmit."""
    JobManager._validate_image(image)
    scope = boundary(store)
    rows = [json.loads(row.ticket.payload) for row in image.history + image.overflow
            if row.status == 'interrupted' and row.ticket.kind == 'extract']
    doc, = [d for d in rows if d.get('mergeClosure',{}).get('copy') == copy]
    item,plan,decision = doc['item'],doc['exchangePlan'],doc['mergeClosure']
    require(doc['retry'] is doc['entries'] is None and item['result']['retryable'] is False
            and item['publishPending'] is True and item['exchangeStage'] == plan['stage']
            and decision['job'] == item['id'] and decision['phase'] == plan['phase']
            and image.generation > decision['generation'])
    with review.inspection(item,plan) as (snapshot,owner,members,folders):
        require(snapshot['consistent'] and len(members) == len(plan['pairs']))
        report = preserve(owner,members,folders,plan,decision['preview'],None,copy,store.binding.check)
        require(all(report[k] == decision[k] for k in ('receipt','pairs','bytes')))
        require(hashlib.sha256(compat.encode(snapshot)).hexdigest() == decision['scene'])
    require(review.scan(item,plan) == snapshot and boundary(store) == scope)
    return dict(copy=copy, job=item['id'], decision=decision['digest'], originalJob='interrupted',
                generation=decision['generation']+1, receipt=report['receipt'],
                notice='已查到中断记录，现场和副本已核对。未恢复文件或启动服务；保留全部现场，勿重试。')


def run(legacy, opts):
    writing = opts.action == 'merge-close'
    require(opts.action in ('merge-locate','merge-close','merge-status'))
    require(opts.writers_stopped is writing and (bool(re.fullmatch('[0-9a-f]{64}',opts.confirm or ''))
            if writing else opts.confirm is None))
    require(opts.copy is None if opts.action == 'merge-locate' else re.fullmatch('merge-copy-[0-9a-f]{32}',opts.copy or ''))
    with shared_lock(legacy) as check:
        binding = LeaseBinding(legacy,check)
        with closing(Store(binding,review_only=True)) as store:
            before = store.load_confirmed()
            if opts.action == 'merge-status':
                return status(store,before,opts.copy)
            decision = proposal(store,before)
            if not writing:
                return decision
            require(opts.confirm == decision['digest'] and opts.copy == decision['copy'])
        space(Path.home(),[])
        with closing(Store(binding)) as store:
            current = store.load_confirmed()
            require(current == before and proposal(store,current) == decision)
            item,plan = review.validate(current)
            scene = review.scan(item,plan)
            require(scene['consistent'])
            record = dict(decision, scene=hashlib.sha256(compat.encode(scene)).hexdigest())
            after = interrupted(current,record)
            space(Path.home(),[])
            require(proposal(store,current) == decision)
            require(store.compare_commit(current,after) is Commit.DURABLE)
        with closing(Store(binding,review_only=True)) as store:
            confirmed = store.load_confirmed()
            require(confirmed == after)
            return status(store,confirmed,opts.copy)
