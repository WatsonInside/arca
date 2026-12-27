"""Read sealed install intentions only. Stored destinations are never opened."""
from contextlib import closing
import json
from pathlib import Path
import re

from . import compat, job_state, receipt, util, volume_delivery
from .jobs import JobManager
from .job_sqlite import Store
from .shared_lock import LeaseBinding, shared_lock


def require(ok):
    if not ok:
        raise job_state.Frozen('归档安装记录不明确')


def inventory(image):
    job_state._check(image)
    JobManager._validate_image(image)
    rows = []
    for ticket in (*image.active, *image.releases):
        doc = json.loads(ticket.payload)
        item = doc['item']
        release = ticket in image.releases
        if item.get('mode') not in ('install-pending', 'overwrite-install-pending'):
            require(not release and not {'flatPlan', 'flatReceipt', 'volumeSet', 'preservation'}.intersection(doc))
            continue
        # A manifest binds the member names, not every field of the admission
        # record. Reject mixed operations and conflicting parent claims even
        # for a read-only report. Never resolve or stat a stored destination.
        require(set(item) == {'id', 'kind', 'title', 'subtitle', 'srcPath', 'destPath',
                              'format', 'total', 'mode', 'status', 'finished', 'sizeText',
                              'outputs', 'stage'})
        require(ticket.kind == 'compress' and re.fullmatch('[0-9a-f]{12}', item['id'])
                and doc['retry'] is doc['entries'] is None and type(item['outputs']) is list
                and len(item['outputs']) == 1 and type(item['outputs'][0]) is str
                and type(item['total']) is int and item['total'] >= 0)
        split = 'volumeSet' in doc
        keys = {'volumeSet', 'preservation'} if split else {'flatPlan', 'flatReceipt'}
        require(set(doc) == {'item', 'retry', 'entries'} | keys)
        if split:
            volume_delivery.validate_plan(doc)
            count = len(doc['volumeSet']['members'])
            backup = doc['preservation']['folder']
        else:
            receipt.validate_plan(doc)
            count = len(doc['flatPlan'][3])
            backup = item['stage']
        target, = item['outputs']
        path = Path(target)
        # Mirror both isolated destination roots, without opening them. A
        # fixture subtree may contain private names; report only its root.
        home = Path.home()
        require(str(path) == target and path.is_absolute() and '..' not in path.parts
                and '\0' not in target and type(item['destPath']) is str
                and Path(item['destPath']) == path.parent)
        if path.parent.is_relative_to(home / 'Fixtures'):
            folder = 'Fixtures'
        else:
            require(path.parent.parent == home and re.fullmatch('output-[a-f0-9]{32}', path.parent.name))
            folder = path.parent.name
        require(util.reviewable_archive_name(path.name))
        rows.append(dict(job=item['id'], phase='release' if release else 'install',
                         kind='split' if split else 'flat', members=count,
                         folder=folder, stage=item['stage'], preservation=backup))
    require(rows)
    return dict(generation=image.generation, plans=rows, next='hold',
                otherActive=len(image.active) + len(image.releases) - len(rows),
                notice='仅列出票据中的预定位置与件数，未检查文件或确认安装结果。保留全部现场，请勿续装、重试或清理。')


def review(legacy):
    require(compat.receipt(legacy) and compat.app_home(legacy) == Path.home())
    with shared_lock(legacy) as check, closing(Store(LeaseBinding(legacy, check), review_only=True)) as store:
        result = inventory(store.load_confirmed())
        store._check_source()
        store.seal.verify(rows=True)
        compat.check_app(legacy)
        return result
