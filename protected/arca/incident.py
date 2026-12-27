"""Guide offline preservation, never replay, clean up or release a write claim."""
from argparse import Namespace
from pathlib import Path
import re

from . import install_close, install_copy, merge_close, merge_copy, merge_review
from .recovery_cli import require


def inspect(legacy, kind):
    if kind == 'merge':
        view = merge_review.review(legacy)
        slot = merge_copy.slot_for(view['digest'])
        if not view['consistent']:
            return dict(view, next='hold', notice='现场不一致，不能另存或封存。保留全部现场并联系维护者。')
    else:
        require(kind == 'install')
        view = install_copy.run(legacy, Namespace(action='install-inspect', copy=None,
                                                  confirm=None, writers_stopped=False))
        slot = view['copy']
    require(re.fullmatch(kind + '-copy-[0-9a-f]{32}', slot))
    # An existing name (even a dangling link) is never permission to reuse it.
    # This is a hint only; each action revalidates under its own lease.
    try:
        (Path.home() / slot).lstat()
    except FileNotFoundError:
        return dict(view, copy=slot, next='export', notice='尚未另存。确认没有其他写入后，另存独立副本；不改原件。')
    return dict(view, copy=slot, next='preview-copy',
                notice='此位置已有内容，可能只完成了部分另存。只能复核，不能覆盖、续写或删除。')


def advance(legacy, kind, step, doc):
    require(kind in ('install', 'merge'))
    if step == 'preview':
        require(doc is None)
        return inspect(legacy, kind)
    require(doc['next'] == step and re.fullmatch(kind + '-copy-[0-9a-f]{32}', doc['copy']))
    def options(action, writing, slot):
        return Namespace(action=kind + '-' + action, copy=slot, writers_stopped=writing,
                         confirm=doc['digest'] if writing else None)
    close = install_close if kind == 'install' else merge_close
    if step == 'export':
        result = (install_copy.run(legacy, options('export', True, None)) if kind == 'install'
                  else merge_review.review(legacy, confirm=doc['digest']))
        require(result['copy'] == doc['copy'])
        return dict(doc, next='preview-copy', notice='已另存。请重新核对现场和副本；尚未封存任务。')
    if step == 'preview-copy':
        proposal = close.run(legacy, options('locate', False, None))
        require(proposal['copy'] == doc['copy'] and proposal['preview'] == doc['digest']
                and proposal['job'] == doc['job'] and proposal['next'] == kind + '-close')
        return dict(proposal, next='close-record')
    require(step == 'close-record')
    result = close.run(legacy, options('close', True, doc['copy']))
    require(result['originalJob'] == 'interrupted' and result['decision'] == doc['digest']
            and result['copy'] == doc['copy'] and result['receipt'] == doc['receipt'])
    return dict(result, next='done')


def describe(kind, doc):
    lines = [doc['notice'], '任务编号：' + doc['job']]
    if kind == 'merge':
        lines.append('目标可能混有新旧文件。本工具不修复目标。')
        if 'counts' in doc:
            lines.append('原文件 {original} 对 · 已交换 {switched} 对 · 冲突 {conflict} 对'.format(**doc['counts']))
    else:
        lines.append('只核对保全件，未检查公开文件。封存后原目标仍受保护。')
    for key, label in [('copy', '副本编号'), ('members', '成员数'), ('bytes', '字节数'),
                       ('receipt', '副本收据'), ('digest', '本步核对摘要'), ('decision', '中断记录摘要')]:
        if key in doc:
            lines.append(label + '：' + str(doc[key]))
    if doc['next'] == 'close-record':
        lines.append('保全副本：' + str(Path.home() / doc['copy']))
        lines.append('仅将任务记作中断，不代表成功。请独立核对副本内容后再确认。')
    return '\n\n'.join(lines)
