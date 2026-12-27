"""覆盖压缩的可恢复替换（T06）。

范围刻意很小：同卷内的归档、分卷与 PAR2 sidecar 的"覆盖"提交。不建设通用
事务框架，只处理一种流程：

    staging（新集合写在目标旁边的隐藏临时名下）
      → switching（旧集合 rename 到备份名，新集合 rename 到正式名）
      → cleanup（删除旧备份、生成 PAR2，删除 manifest）

关键约定：
* 切换前不删旧集合；压缩/校验/取消失败时旧集合原样保留。
* manifest 在切换开始前落盘（state/archive-txns/<id>.json）；进程在切换过程中
  崩溃，启动时 recover_pending() 按 manifest 幂等"向前滚"：把 staging 补成正式
  名、删除旧备份、清理 manifest。manifest 仍处于 staging 阶段则说明压缩尚未
  完成，直接丢弃 staging（旧集合没有被碰过）。
* PAR2 默认 best-effort：归档切换成功即算成功；PAR2 失败保留新归档、不恢复
  旧 PAR2（避免新旧混用），结果带 par2Error。
* 多文件集合不是单次原子操作。只在新旧身份和每个名字的归属明确时前滚；
  旧版无身份凭据的事务或冲突残件保留现场，不做推断性删除。
"""
from __future__ import annotations

import ctypes
import glob
import json
import os
import re
import stat
import subprocess
import sys
import time
import uuid

from . import util

SCHEMA = 2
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


def _save(manifest: dict) -> None:
    path = _manifest_path(manifest["id"])
    util.write_json(path, manifest, strict=True)


def _remove(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _glob_owned(base: str) -> list[str]:
    """只处理确切的暂存名及其数字分卷，不靠前缀猜测归属。"""
    found = _glob_parts(base)
    if os.path.lexists(base):
        found.append(base)
    return sorted(set(found))


def output_exists(target):
    return bool(os.path.lexists(target) or os.path.lexists(target + '.1000') or _glob_parts(target)
                or _par2_files(target) or _par2_files(target + '.001'))


def _stamp(path):
    """Cheap rename-stable identity, not proof against in-place edits."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise TxnError('覆盖对象不是独立普通文件，请另存。')
    return [st.st_dev, st.st_ino, st.st_size, st.st_mtime_ns]


def _require(condition):
    if not condition:
        raise TxnError('覆盖事务的文件或目录已变化，已停止切换。请保留现场并核对。')


def _transfer(src, dst, expected, parent):
    # As in protected mode, bind both names to one descriptor and let the
    # filesystem refuse an occupied destination. No check-then-replace fallback.
    folder, name = os.path.split(src)
    directory, target = os.path.split(dst)
    _require(folder == directory and name and target and expected)
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
    try:
        st = os.fstat(fd)
        _require([st.st_dev, st.st_ino] == parent and _stamp(src) == expected)
        rename = ctypes.CDLL(None, use_errno=True).renameatx_np
        rename.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int,
                           ctypes.c_char_p, ctypes.c_uint]
        rename.restype = ctypes.c_int
        if rename(fd, os.fsencode(name), fd, os.fsencode(target), 0x04):  # RENAME_EXCL
            error = ctypes.get_errno()
            raise OSError(error, os.strerror(error), dst)
    finally:
        os.close(fd)
    _require(_stamp(dst) == expected)


class ArchiveTxn:
    def __init__(self, manifest: dict):
        self.manifest = manifest
        self.id = manifest["id"]
        self.target = manifest["target"]
        self.staging = manifest["staging"]
        self.verified = None

    def _backup(self, path: str) -> str:
        return self.manifest["backups"][path]


def _par2_files(path: str) -> list[str]:
    from . import par2 as par2_mod
    return [p for p in par2_mod.recovery_files(path)
            if p.startswith(path) and re.fullmatch(
                r'(?:\.vol[0-9]+[+-][0-9]+)?\.par2', p[len(path):], re.I)]


def _members(target):
    _require(not os.path.lexists(target + '.1000'))
    return inventory(set(_glob_owned(target) + _par2_files(target)
                         + _par2_files(target + '.001')))


def inventory(paths):
    stamps = {p: _stamp(p) for p in paths}
    _require(all(stamps.values()))
    return stamps


def begin(job_id: str, target: str, *, par2_percent: int = 0,
          par2_single: bool = False) -> ArchiveTxn:
    """在目标同卷创建 staging 名并落 manifest（phase=staging）。"""
    target = os.path.abspath(target)
    folder = os.path.dirname(target)
    base = os.path.basename(target)
    txn_id = "%s-%s" % (job_id, uuid.uuid4().hex[:8])
    staging = os.path.join(folder, ".%s.arca-txn-%s" % (base, txn_id))
    old = _members(target)
    _require(not _glob_owned(staging))
    backups = {}
    for index, path in enumerate(sorted(old)):
        backups[path] = os.path.join(
            folder, ".%s.arca-backup-%s-%d" % (base, txn_id, index))
    manifest = {
        "schema": SCHEMA, "id": txn_id, "job": job_id,
        "created": time.time(), "phase": "staging",
        "target": target, "staging": staging,
        "backups": backups, "originals": old, "parent": list(util.directory_identity(folder)),
        "par2": {"percent": int(par2_percent or 0),
                 "single": bool(par2_single) and par2_percent > 0},
    }
    _save(manifest)
    return ArchiveTxn(manifest)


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
    """切换前失败/取消：只清理 staging 与 manifest，旧集合不动。"""
    if txn.manifest['phase'] != 'staging':
        return  # Never discard recovery material after the first durable intent.
    _check_location(txn)
    files = inventory(_glob_owned(txn.staging))
    if txn.verified is not None and files != txn.verified:
        _save(dict(txn.manifest, phase='hold'))
        raise TxnError('回读期间暂存文件变化，已保留现场。请核对输出目录。')
    for path, stamp in files.items():
        _require(_stamp(path) == stamp)
        _remove(path)
    _remove(_manifest_path(txn.id))


def _map_moves(txn: ArchiveTxn, new_files: list[str]) -> list[dict]:
    moves = []
    staging = txn.staging
    for path in new_files:
        if path == staging:
            suffix = ""
        elif path.startswith(staging + ".") and re.fullmatch(r"\.\d{3}", path[len(staging):]):
            suffix = path[len(staging):]
        else:
            raise TxnError('新归档文件不可识别')
        moves.append({"src": path, "dst": txn.target + suffix})
    if not moves:
        raise TxnError("新归档文件不可识别")
    if list(new_files) != [staging]:
        _require(list(new_files) == ['%s.%03d' % (staging, i + 1) for i in range(len(moves))])
        _require(not os.path.lexists(staging + '.1000'))
    return moves


def _check_location(txn):
    folder, name = os.path.split(txn.target)
    _require(os.path.isabs(folder) and name not in ('', '.', '..')
             and re.fullmatch(r'[A-Za-z0-9_-]+-[0-9a-f]{8}', txn.id)
             and list(util.directory_identity(folder)) == txn.manifest['parent']
             and txn.staging == os.path.join(folder, '.%s.arca-txn-%s' % (name, txn.id)))


def _switch(txn):
    """Validate the complete state before replaying even one rename."""
    _check_location(txn)
    m = txn.manifest
    old, backups, moves = m['originals'], m['backups'], m['moves']
    folder, name = os.path.split(txn.target)
    _require(set(old) == set(backups) and m['phase'] in ('switching', 'cleanup'))
    for index, path in enumerate(sorted(old)):
        _require(path.startswith(txn.target) and os.path.dirname(path) == folder
                 and re.fullmatch(r'(?:\.[0-9]{3})?(?:(?:\.vol[0-9]+[+-][0-9]+)?\.par2)?',
                                  path[len(txn.target):], re.I)
                 and backups[path] == os.path.join(folder, '.%s.arca-backup-%s-%d' %
                                                    (name, txn.id, index)))
    _require(moves == _map_moves(txn, [move['src'] for move in moves]))
    new = m['encoded']
    _require({move['dst'] for move in moves} == set(new) and len(new) == len(moves))
    current = _members(txn.target)
    _require(set(current) <= set(old) | set(new))
    for path, stamp in old.items():
        saved = _stamp(backups[path])
        _require(stamp and (saved == stamp or (saved is None and
                 (m['phase'] == 'cleanup' or current.get(path) == stamp))))
        if path in current and current[path] != new.get(path):
            _require(m['phase'] == 'switching' and saved is None and current[path] == stamp)
    for move in moves:
        src, dst = move['src'], move['dst']
        staged = _stamp(src)
        _require(new[dst] and ((staged is None and current.get(dst) == new[dst]) or
                 (m['phase'] == 'switching' and staged == new[dst]
                  and (dst not in current or current[dst] == old.get(dst)))))
    if m['phase'] == 'switching':
        for path, stamp in old.items():
            if current.get(path) == stamp:
                _hit('switch-old')
                _transfer(path, backups[path], stamp, m['parent'])
        _hit('switch-new')
        for move in moves:
            src, dst = move['src'], move['dst']
            if _stamp(src) is not None:
                _transfer(src, dst, new[dst], m['parent'])
        _require(_members(txn.target) == new)
        util._fsync_directory(folder)
        m['phase'] = 'cleanup'
        _save(m)
        _hit('switch-cleanup')
    _require(_members(txn.target) == new)
    for path, backup in backups.items():
        if _stamp(backup) is not None:
            _require(_stamp(backup) == old[path])
            _remove(backup)
    util._fsync_directory(folder)


def commit(txn: ArchiveTxn, engine, new_files: list[str], *,
           cancel=None) -> dict:
    """把 staging 切换成正式名；返回 {"files": [...], "par2": {...}|None,
    "par2Error": str}。调用前应已完成回读校验。"""
    if cancel is not None and cancel.is_set():
        raise RuntimeError("已取消")
    manifest = dict(txn.manifest)
    moves = _map_moves(txn, new_files)
    _check_location(txn)
    _require(_members(txn.target) == manifest['originals']
             and set(_glob_owned(txn.staging)) == set(new_files)
             and all(not os.path.lexists(p) for p in manifest['backups'].values()))
    if txn.verified is not None:
        _require(inventory(new_files) == txn.verified)
    manifest['encoded'] = {}
    for move in moves:
        stamp = _stamp(move['src'])
        _require(stamp is not None)
        if txn.verified is not None:
            _require(stamp == txn.verified[move['src']])
        fd = os.open(move['src'], os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        manifest['encoded'][move['dst']] = stamp
    util._fsync_directory(os.path.dirname(txn.target))
    if cancel is not None and cancel.is_set():
        raise RuntimeError('已取消')
    manifest["phase"] = "switching"
    manifest["moves"] = moves
    _save(manifest)
    txn.manifest = manifest
    _hit("switch-manifest")
    try:
        _switch(txn)
    except OSError as exc:
        raise TxnError('切换新归档失败，已保留事务现场。请核对输出目录，勿重复提交。') from exc
    _remove(_manifest_path(txn.id))
    result = {"files": [m["dst"] for m in moves], "par2": None,
              "par2Error": ""}
    par2_conf = manifest.get("par2") or {}
    percent = int(par2_conf.get("percent") or 0)
    if percent > 0 and engine is not None and getattr(engine, "par2", None):
        try:
            from . import par2 as par2_mod
            rec = par2_mod.create(
                engine.par2, result["files"], percent,
                single=bool(par2_conf.get("single")),
                on_progress=None, cancel=cancel)
            result["par2"] = {
                "files": rec["files"], "made": rec["made"],
                "bytes": rec["bytes"],
                "percent": percent,
                "sizeText": util.human_size(rec["bytes"]),
                "single": bool(par2_conf.get("single")),
                "index": rec["made"][0] if rec["made"] else "",
            }
        except Exception as exc:  # 归档本身已经切换成功：PAR2 只是尽力而为
            result["par2Error"] = str(exc)
    return result


# --------------------------------------------------------------- recovery
def _load_pending() -> list[dict]:
    pending = []
    for path in sorted(glob.glob(os.path.join(glob.escape(_root()), "*.json"))):
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict) or not isinstance(data.get('id'), str):
            continue
        if data.get("schema") != SCHEMA:
            print('[arca] 未识别或旧版覆盖记录，已保留现场，请核对后再操作。', file=sys.stderr)
            continue
        if os.path.basename(path) != data["id"] + ".json":
            continue
        pending.append(data)
    return pending


def recover_pending(engine=None) -> list[str]:
    """启动时（或测试里）恢复未完成的覆盖压缩，返回处理过的 txn id。"""
    handled = []
    for manifest in _load_pending():
        try:
            txn = ArchiveTxn(manifest)
            if manifest['phase'] == 'staging':
                abort(txn)
                handled.append(txn.id)
                continue
            _switch(txn)
            _remove(_manifest_path(txn.id))
        except (TxnError, OSError, KeyError, TypeError, ValueError):
            print('[arca] 覆盖事务未解决，已保留现场。请核对目标、备份和临时文件。', file=sys.stderr)
            continue
        handled.append(txn.id)
        if manifest.get('par2'):
            par2_conf = manifest.get("par2") or {}
            percent = int(par2_conf.get("percent") or 0)
            if percent > 0 and engine is not None and getattr(engine, "par2", None):
                files = [m["dst"] for m in manifest['moves']]
                try:
                    from . import par2 as par2_mod
                    par2_mod.create(engine.par2, files, percent,
                                    single=bool(par2_conf.get("single")),
                                    on_progress=None, cancel=None)
                except Exception as exc:  # noqa: BLE001
                    print("[arca] 恢复覆盖压缩时生成 PAR2 失败: %r" % (exc,),
                          file=sys.stderr)
    return handled
