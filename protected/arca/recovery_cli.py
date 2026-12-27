"""Offline I01 recovery. No service, helper, password, path argument or default decision."""
from contextlib import closing
from dataclasses import asdict
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
import uuid

from . import archive_vault, archtxn, compat, overwrite_recovery as rec, util
from .job_sqlite import Store
from .jobs import JobManager
from .shared_lock import LeaseBinding, shared_lock
from .txn_receipts import encoded

require = rec.require


def options(parser):
    parser.description = ('仅限隔离资料。先停止写入，preview 核对，export 独立保全，再用 preview --copy 核对副本。'
                          '无法确认归属或写入是否停止时，保留完整现场并联系维护者。')
    parser.add_argument('action', choices=['preview', 'export', 'keep-originals', 'forward', 'panel',
                                          'history-preview', 'history-keep-new', 'merge-preview', 'copy-preview',
                                          'merge-panel', 'install-panel',
                                          'install-preview', 'install-inspect', 'install-export', 'install-check',
                                          'install-locate', 'install-close', 'install-status',
                                          'merge-export', 'merge-check', 'merge-locate', 'merge-close', 'merge-status'],
                        help='合并或安装中断可用 merge-panel 或 install-panel 人工核对和封存。安装中断用 install-preview 只读清点票据，不核实文件。独立保全件用 install-inspect 核对，停写确认后用 install-export 另存，install-check 只核对另存件；均不解除挂起。'
                             'install-locate 核对两份保全件，预览封存；停写并人工确认后 install-close 只记中断，保留写保护。结果不明用 install-status 核对，勿重复提交。'
                             '合并中断先 merge-preview 清点；停写后用 merge-export 另存新旧文件，merge-check 核对副本。merge-locate 只读定位并预览封存；人工核对后 merge-close 仅记为中断，不改文件。结果不明用 merge-status 查询，不重复提交。历史冲突单独用 history-preview 核对；history-keep-new 只保留新库，不合并或删除旧记录。')
    parser.add_argument('--copy', help='install-check/close/status 使用 install-copy 编号；merge-check/close/status 使用 merge-copy 编号；copy-preview 使用私有输出保全核对码；其他操作使用 salvage 编号。不接受路径。')
    parser.add_argument('--confirm', help='对应上次预览的核对摘要；只适用于所列操作')
    parser.add_argument('--writers-stopped', action='store_true', help='已独立确认应用、编码器和其他写者停止')


def space(home, sizes):
    from .capacity import available
    fs = os.statvfs(home)
    block = max(4096, fs.f_frsize)
    need = sum(((n + block - 1) // block + 1) * block for n in sizes) + 16 * 1024 ** 2
    if available(home) < need:
        raise OSError(errno.ENOSPC, 'reserve')


def staged(ticket, plan, home, prior):
    target = Path(plan['target'])
    directory = target.parent
    archive_vault.location(plan, plan['parent'])
    prefix = '.' + target.name + '.arca-txn-' + plan['id']
    kept = '.incomplete-' + plan['id']
    partials = {}
    members = {}
    for path in directory.iterdir():
        if path.name.startswith(prefix):
            name = path.name
        elif prior and path.name.startswith(kept):
            name = prefix + path.name[len(kept):]
        else:
            continue
        require(name not in partials and archtxn.member_suffix(name[len(prefix):], bool(plan['par2']['percent'])))
        stamp = partials[name] = archtxn.identity(path)
        members[path] = (Path('partial') / name, stamp)
    rec._staged(ticket, home, plan['id'], partials, bool(prior))
    if prior:
        require(prior == dict(direction='keep-originals', transaction=plan['id'],
                              partials={k: encoded(v) for k, v in partials.items()}))
    for key in plan['old']:
        src = Path(key)
        stamp = archtxn.identity(src)
        require(encoded(stamp) == plan['identities'][key])
        members[src] = (Path('old') / src.name, stamp)
    return members, partials


def checked_copies(folder, groups, members):
    archive_vault.directory(folder)
    require(set(folder.iterdir()) == {folder / name for name in groups})
    for name in groups:
        archive_vault.directory(folder / name)
    require({p.relative_to(folder) for name in groups for p in (folder / name).iterdir()}
            == {dest for dest, _ in members.values()})
    copies = {}
    for dest, stamp in members.values():
        info = (folder / dest).lstat()
        require(info.st_uid == os.getuid() and stat.S_IMODE(info.st_mode) == 0o600)
        copied = archtxn.identity(folder / dest)
        require(copied[0] == stamp[0] and copied[1] != stamp[1] and copied[2] == stamp[2] and copied[-1] == stamp[-1])
        copies[str(dest)] = encoded(copied)
    return copies


def inspect(store, image, folder):
    home = Path.home()
    legacy = store.binding.home
    require(compat.receipt(legacy) and home == compat.app_home(legacy))
    compat.check_app(legacy)
    JobManager._validate_image(image)
    require(len(image.active) == 1 and not image.releases)
    ticket, = image.active
    doc = json.loads(ticket.payload)
    plan, mode = doc['overwritePlan'], doc['item']['mode']
    tx = plan['id']
    require(re.fullmatch('[a-f0-9]{12}-[a-f0-9]{32}', tx) and ticket.job_id == tx[:12])
    prior = doc.get('resolution')
    require('resolution' not in doc or type(prior) is dict and bool(prior))
    if plan['phase'] == 'staging':
        action, groups = 'keep-originals', ('old', 'partial')
        members, partials = staged(ticket, plan, home, prior)
        absent = not partials
    else:
        action, groups = 'forward', ('old', 'new')
        members, partials = rec._files(ticket, home), {}
        absent = mode != 'overwrite-switching'
        if prior:
            require(prior == dict(direction=action, transaction=tx, export=prior['export'])
                    and re.fullmatch('salvage-[a-f0-9]{32}', prior['export']))
            require(folder is None or folder.name == prior['export'])
    receipt = rec._manifest(doc, home, bool(prior), absent)
    listing = {str(src.relative_to(home)): [str(dest), encoded(stamp)] for src, (dest, stamp) in members.items()}
    require(len({d for d, _ in members.values()}) == len(members))
    summary = dict(profile=legacy.name, transaction=tx, phase=mode, generation=image.generation,
                   target=str(Path(plan['target']).relative_to(home)), members=listing,
                   receipt=receipt[0].name if receipt else None, resume=bool(prior),
                   bytes=sum(s[2] for _, s in members.values()))
    if folder is not None:
        summary.update(copy=folder.name, copies=checked_copies(folder, groups, members), next=action)
    elif prior and action == 'forward':
        summary.update(copy=prior['export'], next='preview-copy')
    else:
        summary.update(next='export')
    from . import custody
    pending = custody.reservations(image)
    blocked = custody.conflicts(pending, plan['target'], plan['parent'], plan['identities'], verified=True)
    if blocked:
        summary['pendingDeliveries'] = blocked
        state = custody.reason(pending, {row['id'] for row in blocked})
        summary['warning'] = {'closed': '中断安装已封存，原输出位置仍受保护。',
                              'installing': '归档安装尚未结束，目标受保护。',
                              'pending': '涉及待接管归档。'}[state] + '禁止续装；保留票据、原件和副本，请联系维护者核对。'
        if summary['next'] == 'forward':
            summary['next'] = 'hold'
    store.binding.check()
    digest = hashlib.sha256(compat.encode(['offline-v1', asdict(image), summary])).hexdigest()
    summary.update(digest=digest, notice='只核对文件身份与字节，不证明归档可用。原任务不会重试或计为成功。')
    return summary, groups, members, partials


def history_summary(legacy, db, ticket, accepted):
    """Only called inside the pending-decision transaction, not normal admission."""
    from . import profile
    require(db.in_transaction and compat.receipt(legacy))
    compat.check_app(legacy)
    root = Path.home()/profile.LEGACY_SLOT/archtxn._STATE_DIR
    try:
        info = root.lstat()
    except FileNotFoundError:
        pass  # Do not create a transaction directory on preview.
    else:
        require(stat.S_ISDIR(info.st_mode) and info.st_uid == os.getuid() and not info.st_mode & 0o077
                and root.resolve() == root and not any(root.iterdir()))
    require(db.execute('select bound from policy').fetchall() == [(2,)])
    header, image, _, _ = Store.decode_snapshot(db)
    require(not header[3].startswith('retired-') and not image.active and not image.releases and not image.deliveries)
    JobManager._validate_image(image)
    stamp, checksum = json.loads(accepted)
    path = legacy/profile.SNAPSHOT/'history.json'
    require(stat.S_IMODE(path.lstat().st_mode) == 0o400 and not os.access(path, os.W_OK))
    summary = dict(profile=legacy.name, generation=image.generation, historyLimit=image.history_limit,
                   historyRows=len(image.history), overflowRows=len(image.overflow),
                   snapshotBytes=stamp[2], snapshotSHA256=checksum, next='history-keep-new',
                   notice='仅核对隔离快照，不代表旧版最新状态。确认后只用新库，保留冲突文件，不导入、不重放。')
    summary['digest'] = hashlib.sha256(compat.encode(['history-keep-new-v1', ticket, summary])).hexdigest()
    return summary


def history(legacy, opts):
    from .selection import _locked
    preview = opts.action == 'history-preview'
    require(opts.copy is None and ((preview and opts.confirm is None and not opts.writers_stopped)
            or (opts.action == 'history-keep-new' and opts.writers_stopped and opts.confirm
                and re.fullmatch('[a-f0-9]{64}', opts.confirm))))
    with shared_lock(legacy) as check:
        if not preview:
            space(Path.home(), [])
        result = _locked(legacy, check, opts.action, expect=opts.confirm)
        if preview:
            return result
        require(result == 'accepted')
        return dict(profile=legacy.name, decision=opts.action, digest=opts.confirm,
                    notice='已记录保留新库的决定，未启动服务、合并或删除历史。下次启动仍需检查。')


def execute(legacy, opts):
    home = Path.home()
    preview = opts.action == 'preview'
    require((preview and opts.confirm is None) or (not preview and opts.writers_stopped and opts.confirm
            and re.fullmatch('[a-f0-9]{64}', opts.confirm)))
    require(opts.copy is None or re.fullmatch('salvage-[a-f0-9]{32}', opts.copy))
    folder = home / opts.copy if opts.copy else None
    with shared_lock(legacy) as check:
        with closing(Store(LeaseBinding(legacy, check))) as store:
            image = store.load_confirmed()
            summary, groups, members, partials = inspect(store, image, folder)
            if preview:
                return summary
            require(opts.action == summary['next'] and opts.confirm == summary['digest'])
            tx = summary['transaction']
            if opts.action == 'export':
                space(home, [stamp[2] for _, stamp in members.values()])
                dest = home / ('salvage-' + uuid.uuid4().hex)
                dest.mkdir(mode=0o700)
                for name in groups:
                    (dest / name).mkdir(mode=0o700)
                for src, (relative, stamp) in members.items():
                    check()
                    rec.copy_member(src, dest / relative, stamp)
                for directory in [*(dest / name for name in groups), dest, home]:
                    util._fsync_directory(str(directory))
                checked_copies(dest, groups, members)
                require(inspect(store, image, None)[0] == summary)
                return dict(transaction=tx, copy=dest.name, next='preview-copy', notice='保全副本已核对，未安装。请另行检查内容。')
    # The decision engine acquires its own lease and checks the exact image.
    # Repeat the full review under that lease *before* recording any intent.
    def verify(store, current):
        require(inspect(store, current, folder)[0] == summary)
        space(home, [])
    args = dict(expected=image, transaction=tx, review=verify)
    if opts.action == 'keep-originals':
        changed = rec.leave_originals(legacy, inspected=partials, **args)
    else:
        require(opts.action == 'forward')
        changed = rec.finish_forward(legacy, folder, **args)
    require(changed == [tx])
    return dict(transaction=tx, decision=opts.action, copy=folder.name, originalJob='interrupted',
                notice='已记录人工决定，保留副本及原件，原任务中断，不自动重试。')


def failure(error):
    code, reason = 5, '无法确认资料、收据、文件或决定一致。'
    if isinstance(error, BlockingIOError):
        code, reason = 3, '资料正在使用。'
    elif isinstance(error, OSError) and error.errno in (errno.ENOSPC, errno.EDQUOT):
        code, reason = 6, '可用空间不足或无法满足保留空间。'
    return code, reason + '请保留全部现场和部分副本，勿删除、重试任务或假定恢复完成。停止写入后重新预览，仍不确定请联系维护者。'


def run(legacy, opts):
    try:
        if opts.action in ('panel', 'install-panel', 'merge-panel'):
            require(opts.confirm is None and not opts.writers_stopped and opts.copy is None)
            from .recovery_panel import present
            return present(legacy) if opts.action == 'panel' else present(legacy, opts.action.split('-')[0])
        if opts.action == 'install-preview':
            require(opts.confirm is None and not opts.writers_stopped and opts.copy is None)
            from .install_review import review
            result = review(legacy)
        elif opts.action in ('install-inspect', 'install-export', 'install-check'):
            from . import install_copy
            result = install_copy.run(legacy, opts)
        elif opts.action in ('install-locate', 'install-close', 'install-status'):
            from . import install_close
            result = install_close.run(legacy, opts)
        elif opts.action == 'copy-preview':
            require(opts.confirm is None and not opts.writers_stopped and opts.copy)
            from .copy_review import review
            result = review(legacy, opts.copy)
        elif opts.action in ('merge-locate','merge-close','merge-status'):
            from . import merge_close
            result = merge_close.run(legacy,opts)
        elif opts.action in ('merge-preview','merge-export','merge-check'):
            if opts.action == 'merge-export':
                require(opts.writers_stopped and opts.confirm and re.fullmatch('[0-9a-f]{64}',opts.confirm)
                        and opts.copy is None)
            else:
                require(opts.confirm is None and not opts.writers_stopped)
                require(opts.copy is None if opts.action == 'merge-preview' else bool(opts.copy))
            from .merge_review import review
            result = review(legacy, confirm=opts.confirm, copy=opts.copy)
        else:
            result = history(legacy, opts) if opts.action in ('history-preview','history-keep-new') else execute(legacy, opts)
    except Exception as error:
        code, reason = failure(error)
        if opts.action == 'merge-close':
            reason += '封存可能已落盘，勿重复提交；先用 merge-status --copy 副本编号只读查询。'
        if opts.action == 'install-export':
            reason += '另存可能只完成一部分。勿复用该位置，用 install-check --copy 预览中的编号单独核对。'
        if opts.action == 'install-close':
            reason += '封存可能已落盘，勿重复提交；用 install-status --copy 副本编号只读核对。'
        print(reason, file=sys.stderr)
        raise SystemExit(code) from None
    print(json.dumps(result, sort_keys=True, ensure_ascii=True), flush=True)
