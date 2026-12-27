"""覆盖压缩的可恢复替换（T06）。

范围刻意很小：同卷内的归档、分卷与 PAR2 sidecar 的"覆盖"提交。不建设通用
事务框架，只处理一种流程：

    staging（新集合写在目标旁边的隐藏临时名下）
      → switching（持久记录新旧身份，逐文件独占改名）
    → cleanup（持久封存后排他转存旧集合，不自动销毁旧归档）

关键约定：
* 切换前不删旧集合；压缩/校验/取消失败时旧集合原样保留。
* manifest 在切换开始前落盘（state/archive-txns/<id>.json）；进程在切换过程中
   崩溃后只盘点，不自动前滚或删除。
* 只有显式请求 PAR2 并确认完整旧集合时才接管规范命名的恢复文件。
"""
from __future__ import annotations

import ctypes
import glob
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
import uuid

from . import util
from .output_family import key as name_key

SCHEMA = 1
_STATE_DIR = "archive-txns"


class TxnError(Exception):
    pass


class SimulatedCrash(Exception):
    """测试用：在指定切换点中断，验证恢复路径。"""


def _hit(point: str) -> None:
    if os.environ.get("ARCA_TXN_FAIL_AT") == point:
        if os.environ.get("ARCA_TXN_CRASH") == "1":
            # 真实崩溃模拟：进程直接退出（用于验证重启后的前滚恢复）。
            os._exit(70)
        raise SimulatedCrash(point)


def _root() -> str:
    path = util.state_path(_STATE_DIR)
    os.makedirs(path, exist_ok=True)
    return path


def _manifest_path(txn_id: str) -> str:
    return os.path.join(_root(), txn_id + ".json")


def _journal(transaction, bind):
    # Delay import: receipt validation uses this module's identity and errors.
    from .txn_receipts import Journal
    return Journal(transaction, bind)


def _remove(path: str) -> None:
    try:
        if os.path.isdir(path) and not os.path.islink(path):
            shutil.rmtree(path, ignore_errors=True)
        elif os.path.lexists(path):
            os.remove(path)
    except OSError:
        pass


def _glob_owned(base: str) -> list[str]:
    """Find potential conflicts, not ownership. Compare actual names to the plan."""
    folder, prefix = os.path.split(base)
    folded = name_key(prefix)
    return sorted(os.path.join(folder, name) for name in os.listdir(folder)
                  if name_key(name).startswith(folded))


class ArchiveTxn:
    def __init__(self, manifest: dict):
        self.manifest = manifest
        self.id = manifest["id"]
        self.target = manifest["target"]
        self.staging = manifest["staging"]
        self.phase = manifest['phase']

    def _backup(self, path: str) -> str:
        return self.manifest["backups"][path]


def _par2_files(path: str) -> list[str]:
    try:
        from . import par2 as par2_mod
        return par2_mod.recovery_files(path)
    except Exception:
        return []


PARITY = r'(?:\.001)?(?:\.vol[0-9]+\+[0-9]+)?\.par2'


def member_suffix(suffix, parity):
    return bool(re.fullmatch(r'(?:\.[0-9]{3})?', suffix) or
                (parity and re.fullmatch(PARITY, suffix)))


def inventory(target, *, parity=False):
    folder, base = os.path.split(target)
    parent = os.lstat(folder)
    if not stat.S_ISDIR(parent.st_mode) or os.path.realpath(folder) != folder:
        raise TxnError('目标目录身份不确定')
    members = {}
    # As for delivery, folded names select conflicts, never authorize paths.
    # Overwrite also refuses unknown suffixes. Slice only the exact spelling:
    # canonical decomposition and case folding can change string length.
    folded_base = name_key(base)
    for name in sorted(os.listdir(folder)):
        folded = name_key(name)
        if folded.startswith(folded_base + '.'):
            if not name.startswith(base + '.') or not member_suffix(name[len(base):], parity):
                raise TxnError('存在未支持的同名附属文件，请另存')
        elif name != base:
            if folded == folded_base:
                raise TxnError('文件名不确定')
            continue
        path = os.path.join(folder, name)
        members[path] = identity(path)
    return (parent.st_dev, parent.st_ino), members


def begin(job_id: str, target: str, *, approval, publish_start, bind_receipt,
          par2_percent: int = 0, par2_single: bool = False) -> ArchiveTxn:
    """在目标同卷创建 staging 名并落 manifest（phase=staging）。"""
    target = os.path.abspath(target)
    folder = os.path.dirname(target)
    base = os.path.basename(target)
    txn_id = "%s-%s" % (job_id, uuid.uuid4().hex)
    staging = os.path.join(folder, ".%s.arca-txn-%s" % (base, txn_id))
    if (not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', job_id)
            or type(par2_percent) is not int or not 0 <= par2_percent <= 50
            or inventory(target, parity=par2_percent > 0) != approval or _glob_owned(staging)):
        raise TxnError('覆盖确认已变化或不支持恢复记录，请另存')
    old = approval[1]
    backups = {}
    for path in old:
        suffix = path[len(target):]
        backups[path] = os.path.join(
            folder, ".%s.arca-backup-%s%s" % (base, txn_id, suffix))
    manifest = {
        "schema": SCHEMA, "id": txn_id, "job": job_id,
        "created": time.time(), "phase": "staging",
        "target": target, "staging": staging,
        "backups": backups,
        "par2": {"percent": int(par2_percent or 0),
                 "single": bool(par2_single) and par2_percent > 0},
    }
    txn = ArchiveTxn(manifest)
    txn.old = {p: identity(p) for p in backups}
    txn.approval = approval
    if txn.old != old:
        raise TxnError('旧归档已变化')
    manifest.update(parent=list(approval[0]), old=list(old), identities={
        p: [*stamp[:-1], stamp[-1].hex()] for p, stamp in txn.old.items()})
    # The ticket identifies even a crash before the first loose file exists.
    txn.journal = _journal(txn.id, bind_receipt)
    publish_start(manifest)
    _hit('start-intent')
    txn.journal.publish(manifest)
    _hit('start-manifest')
    txn.staging_receipt = txn.journal.stamp
    return txn


def staging_plan(plan):
    initial = dict(plan, phase='staging')
    initial.pop('moves')
    initial.pop('vault', None)
    initial['identities'] = {key: plan['identities'][key] for key in plan['old']}
    return initial


def _glob_parts(entry: str) -> list[str]:
    base = entry
    if re.search(r"\.\d{3}$", base):
        base = base[:-4]
    return sorted(glob.glob(glob.escape(base) + ".[0-9][0-9][0-9]"))


def _staging_parts(txn: ArchiveTxn) -> list[str]:
    return _glob_parts(txn.staging)


def verify(engine, files: list[str], password: str = "", fmt: str = "") -> None:
    """切换前的回读校验（7zz t / zstd -t）；失败抛 TxnError，旧集合不会被碰。"""
    files = [f for f in files if os.path.exists(f)]
    if not files:
        raise TxnError("新归档不存在")
    entry = files[0]
    zz = getattr(engine, "zz", "")
    zstd = getattr(engine, "zstd", "")
    if (fmt or "").lower() == "tar.zst" or entry.lower().endswith(".tar.zst"):
        if not zstd:
            raise TxnError("缺少 zstd 组件，无法回读校验新归档")
        cmd = [zstd, "-t", "-q", entry]
    else:
        if not zz:
            raise TxnError("缺少 7-Zip 组件，无法回读校验新归档")
        cmd = [zz, "t", entry, "-bso0", "-bsp0", "-bse0"]
        if password:
            cmd.insert(1, "-p" + password)
    try:
        proc = subprocess.run(cmd, stdout=subprocess.DEVNULL,
                              stderr=subprocess.PIPE, timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise TxnError("新归档回读校验失败：%s" % (exc,))
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", "replace").strip()
        raise TxnError("新归档回读校验失败：%s"
                       % (detail[-300:] if detail else "返回码 %d" % proc.returncode))


def abort(txn: ArchiveTxn) -> None:
    # Never infer ownership from a filename prefix, even before switching.
    if txn.phase != 'done':
        raise RecoveryHold('覆盖事务未完成，已保留现场并暂停任务。')


def abort_empty(txn):
    """Live encoder failed without output. Only retire our own staging record.

    Never use this on restart, after a switch, or to remove any output files.
    The durable active ticket still fences startup until the job is retired.
    """
    folder = os.path.dirname(txn.target)
    if (txn.phase != 'staging' or inventory(txn.target, parity=bool(txn.manifest['par2']['percent'])) != txn.approval
            or any(txn.id in name for name in os.listdir(folder))
            or _load_pending() != [txn.manifest]):
        return False
    path = _manifest_path(txn.id)
    if identity(path) != txn.staging_receipt:
        return False
    # Retire the staging receipt without deleting even a raced replacement.
    txn.journal.retire('staging')
    txn.phase = 'aborted-empty'
    return True


def identity(path):
    st = os.lstat(path)
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise RecoveryHold('覆盖对象不是独立普通文件。')
    import hashlib
    def stamp(s):
        return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_nlink
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        if stamp(os.fstat(fd)) != stamp(st):
            raise RecoveryHold('读取前文件已变化，请另存。')
        digest = hashlib.sha256()
        remaining = st.st_size
        while remaining:
            chunk = os.read(fd, min(1048576, remaining))
            if not chunk:
                raise RecoveryHold('文件读取不完整，请另存。')
            digest.update(chunk)
            remaining -= len(chunk)
        if (os.read(fd, 1) or stamp(os.fstat(fd)) != stamp(st)
                or stamp(os.lstat(path)) != stamp(st)):
            raise RecoveryHold('读取期间文件已变化，请另存。')
        # Rename changes ctime. Compare it within a read, not across transfer.
        return stamp(st)[:4] + (digest.digest(),)
    finally:
        os.close(fd)


def transfer(src, dst, expected, parent):
    # One name change per member, never link/unlink or replace an existing name.
    # This pins the approved folder, not a lock against concurrent same-UID writes.
    folder, source = os.path.split(src)
    dest_folder, dest = os.path.split(dst)
    if (sys.platform != 'darwin' or folder != dest_folder or
            source in ('', '.', '..') or dest in ('', '.', '..')):
        raise RecoveryHold('不支持安全切换。')
    rename = ctypes.CDLL(None, use_errno=True).renameatx_np
    rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_uint]
    rename.restype = ctypes.c_int
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        s = os.fstat(fd)
        if (s.st_dev, s.st_ino) != parent or identity(src) != expected:
            raise RecoveryHold('覆盖源或目录已变化。')
        if rename(fd, os.fsencode(source), fd, os.fsencode(dest), 0x04):  # Darwin RENAME_EXCL
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))
    finally:
        os.close(fd)
    if identity(dst) != expected:
        raise RecoveryHold('覆盖结果已变化。')


def _map_moves(txn: ArchiveTxn, new_files: list[str]) -> list[dict]:
    moves = []
    staging = txn.staging
    for path in new_files:
        if path == staging:
            suffix = ""
        elif path.startswith(staging + ".") and re.fullmatch(r"\.\d{3}", path[len(staging):]):
            suffix = path[len(staging):]
        else:
            continue
        moves.append({"src": path, "dst": txn.target + suffix})
    if not moves:
        raise TxnError("新归档文件不可识别")
    return moves


def _prepare_parity(txn, engine, moves, cancel):
    """Generate with final basenames but without access to the old set via cwd.

    Keep the independent work copy for I01 inspection. A helper failure can
    only degrade to an archive-only result BEFORE importing any sidecar.
    """
    from pathlib import Path
    from . import par2, overwrite_recovery
    conf = txn.manifest['par2']
    if not conf['percent']:
        return {}, ''
    binary = getattr(engine, 'par2', None)
    error = '恢复记录生成或校验失败，未安装 PAR2。'
    if not binary or not os.path.isfile(binary) or not os.access(binary, os.X_OK):
        return {}, error
    folder = Path(txn.target).parent
    work = folder.parent / ('parity-' + txn.id)
    work.mkdir(mode=0o700)
    paths = []
    for move in moves:
        dest = work / Path(move['dst']).name
        if dest.name.startswith('-'):
            raise TxnError('不支持此恢复文件名')
        overwrite_recovery.copy_member(move['src'], dest, txn.verified[move['src']])
        paths.append(str(dest))
    first = paths[0]
    try:
        rec = par2.create(binary, paths, conf['percent'], single=conf['single'], cancel=cancel)
        made = rec['made']
        if (len(made) < 2 or made[0] != first + '.par2'
                or any(not re.fullmatch(re.escape(first)+r'\.vol[0-9]+\+[0-9]+\.par2',p) for p in made[1:])
                or len(set(made)) != len(made) or set(map(str,work.iterdir())) != set(paths + made)):
            return {}, error
        stamps = {p:identity(p) for p in made}
        report = par2.verify(binary, made[0], cancel=cancel)
        if (report['code'] or not report['ok'] or report['damagedCount'] or report['missingCount']
                or any(not stamp[2] or identity(p) != stamp for p,stamp in stamps.items())):
            return {}, error
    except (OSError, par2.Par2Error):
        return {}, error
    for p,move in zip(paths,moves,strict=True):
        if identity(p)[-1] != txn.verified[move['src']][-1]:
            raise RecoveryHold('恢复记录输入已变化。')
    staged = {}
    for p,stamp in stamps.items():
        suffix = p[len(str(work / Path(txn.target).name)):]
        dst = txn.staging + suffix
        overwrite_recovery.copy_member(p, Path(dst), stamp)
        staged[dst] = identity(dst)
        _hit('parity-staged')
    return staged, ''


def commit(txn: ArchiveTxn, engine, new_files: list[str], *,
           publish_plan, seal, cancel=None) -> dict:
    """把 staging 切换成正式名；返回 {"files": [...], "par2": {...}|None,
    "par2Error": str}。调用前应已完成回读校验。"""
    if cancel is not None and cancel.is_set():
        raise RuntimeError("已取消")
    manifest = dict(txn.manifest)
    moves = _map_moves(txn, new_files)
    expected = txn.verified
    if (txn.phase != 'staging' or len(moves) != len(new_files)
            or len(expected) != len(moves) or set(expected) != set(new_files)
            or set(_glob_owned(txn.staging)) != set(expected)
            or len(set(manifest['backups'].values())) != len(txn.old)):
        raise RecoveryHold('覆盖集合不完整或存在重复。')
    if new_files != [txn.staging] and sorted(new_files) != [
            txn.staging + '.%03d' % i for i in range(1, len(new_files) + 1)]:
        raise RecoveryHold('分卷编号不连续。')
    parity = bool(manifest['par2']['percent'])
    moves.sort(key=lambda m:m['src'])
    archives = [m['dst'] for m in moves]
    staged, parity_error = _prepare_parity(txn, engine, moves, cancel)
    expected = {**expected, **staged}
    if set(_glob_owned(txn.staging)) != set(expected):
        raise RecoveryHold('暂存恢复记录集合已变化。')
    made = [txn.target + p[len(txn.staging):] for p in staged]
    moves.extend({'src':src,'dst':dst} for src,dst in zip(staged,made,strict=True))
    installed = {m['dst']: expected[m['src']] for m in moves}

    def check():
        if cancel is not None and cancel.is_set():
            raise RecoveryHold('覆盖中断，请核实文件。')

    def confirm():
        check()
        if inventory(txn.target, parity=parity) != (txn.approval[0], installed):
            raise RecoveryHold('完整集合或目录已变化。')
        for path, stamp in installed.items():
            if identity(path) != stamp:
                raise RecoveryHold('安装集合已变化。')

    for path, stamp in {**expected, **txn.old}.items():
        if identity(path) != stamp:
            raise RecoveryHold('切换前文件已变化。')
    if inventory(txn.target, parity=parity) != txn.approval:
        raise RecoveryHold('授权对象已变化')
    from . import archive_vault
    manifest['vault'] = archive_vault.reserve(manifest, txn.approval[0])
    txn.phase = manifest['phase'] = 'switching'
    manifest["moves"] = moves
    manifest['old'] = list(txn.old)
    # Preserve evidence for offline reconciliation. Never trust paths in a
    # loose manifest as authorization to resume or unlink on restart.
    manifest['parent'] = list(txn.approval[0])
    manifest['identities'] = {p: [*stamp[:-1], stamp[-1].hex()]
                              for p, stamp in {**txn.old, **expected}.items()}
    # The durable task ticket is the independent authority for recovery.
    # Before publishing it, flush the encoder's output (readback is not fsync).
    for path, stamp in expected.items():
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            s = os.fstat(fd)
            if (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns) != stamp[:4] or s.st_nlink != 1:
                raise RecoveryHold('新归档身份已变化。')
            os.fsync(fd)
        finally:
            os.close(fd)
    util._fsync_directory(os.path.dirname(txn.target))
    publish_plan(manifest)
    _hit('switch-intent')
    txn.journal.publish(manifest)
    _hit("switch-manifest")
    for path, stamp in txn.old.items():
        check()
        _hit('switch-old')
        transfer(path, manifest['backups'][path], stamp, txn.approval[0])
        _hit('moved-old-member')
    _hit('switch-new')
    for move in moves:
        check()
        transfer(move['src'], move['dst'], expected[move['src']], txn.approval[0])
        if move['src'] in staged:
            _hit('parity-installed')
        _hit('moved-new-member')
    confirm()
    util._fsync_directory(os.path.dirname(txn.target))
    txn.phase = manifest['phase'] = 'cleanup'
    txn.journal.publish(manifest)
    _hit("switch-cleanup")
    confirm()
    seal()
    _hit('sealed')
    for path, backup in manifest['backups'].items():
        confirm()
        archive_vault.keep(manifest, path, backup, txn.old[path])
        _hit('vault-member')
    archive_vault.verify(manifest, txn.old)
    _hit('vault-complete')
    result = {'files': archives, 'par2': None, 'par2Error': parity_error}
    if made:
        size = sum(s[2] for s in staged.values())
        result['par2'] = dict(manifest['par2'], files=len(made), made=made, bytes=size,
                              sizeText=util.human_size(size), index=made[0])
    confirm()
    util._fsync_directory(os.path.dirname(txn.target))
    archive_vault.verify(manifest, txn.old)
    txn.journal.retire('cleanup')
    _hit('cleaned')
    txn.phase = 'done'
    return result


# --------------------------------------------------------------- recovery
class RecoveryHold(TxnError):
    """Only fixed, path-free diagnostics may be shown at startup."""


def _load_pending() -> list[dict]:
    import stat
    root = os.open(_root(), os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        names = os.listdir(root)
        if not names:
            return []
        if len(names) != 1:
            raise RecoveryHold('覆盖事务目录有多个待核实条目。')
        name = names[0]
        if name.startswith('.') or not name.endswith('.json'):
            raise RecoveryHold('覆盖事务目录含未知条目。')
        before = os.stat(name, dir_fd=root, follow_symlinks=False)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise RecoveryHold('覆盖事务清单不是独立普通文件。')
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=root)
        try:
            if not os.path.samestat(before, os.fstat(fd)):
                raise RecoveryHold('覆盖事务清单已变化。')
            with open(fd, 'rb', closefd=False) as stream:
                raw = stream.read(1048577)
        finally:
            os.close(fd)
        if len(raw) > 1048576:
            raise RecoveryHold('覆盖事务清单过大。')
        data = json.loads(raw.decode('utf-8'))
        if (type(data) is not dict or type(data.get('schema')) is not int
                or data['schema'] != SCHEMA or data.get('id') != name[:-5]):
            raise RecoveryHold('覆盖事务清单身份异常。')
        return [data]
    finally:
        os.close(root)


def recover_pending(engine=None) -> list[str]:
    """Only a confirmed empty inventory permits startup."""
    try:
        pending = _load_pending()
    except RecoveryHold:
        raise
    except Exception as exc:
        raise RecoveryHold('无法完整检查覆盖事务目录或读取清单。') from exc
    if pending:
        phase = pending[0].get('phase')
        if phase == 'cleanup':
            raise RecoveryHold('覆盖清理未确认，请核实正式归档及备份。')
        if phase == 'switching':
            raise RecoveryHold('归档切换未确认，请保留新旧文件。')
        if phase == 'staging':
            raise RecoveryHold('暂存文件归属待核实。')
        raise RecoveryHold('无法识别覆盖事务阶段。')
    return []
