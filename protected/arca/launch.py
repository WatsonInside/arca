"""One process, one pre-published synthetic profile. No default user directory."""
import argparse
import json
import os
from pathlib import Path
import re
import signal
import sqlite3
import stat
import sys
import time

from . import compat, layout, profile
from .job_state import Frozen
from .leased_service import LeasedService




def _options(argv):
    recovery = argv[1:2] == ['recover']
    parser = argparse.ArgumentParser(prog='Arca recover' if recovery else 'Arca', allow_abbrev=False)
    if recovery:
        from .recovery_cli import options
        options(parser)
    else:
        parser.add_argument('--headless', action='store_true')
        parser.add_argument('--port-file', type=Path, required=True)
    parser.add_argument('--profile', required=True)
    opts = parser.parse_args(argv[2:] if recovery else argv[1:])
    opts.recovery = recovery
    home = Path.home()
    if not re.fullmatch('legacy-[0-9a-f]{32}', opts.profile):
        parser.error('invalid profile')
    legacy = profile.root() / opts.profile
    if (home != compat.app_home(legacy) or home.resolve() != home
            or any(os.environ.get(k) != str(home) for k in
                   ('HOME', 'TMPDIR', 'ARCA_HOME', 'CFFIXED_USER_HOME', 'ARCA_BUILD_DIR'))
            or (not recovery and (opts.port_file.parent != home or not re.fullmatch(r'port-[0-9a-f]{32}\.json', opts.port_file.name)))):
        parser.error('isolated application home required')
    info = home.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) != 0o700:
        parser.error('application home is not private')
    return legacy, opts


def _publish(path, service):
    # The caller waits for the ready signal, not for the pathname to appear.
    data = json.dumps(dict(port=service.server.port, token=service.ctx.token)).encode()
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, 'wb') as out:
        out.write(data)
        out.flush()
        os.fsync(fd)
    print('ready', 'headless' if service.ctx.headless else 'webkit', flush=True)


def _drain(service, *, allow_handoff=False):
    # A signal requests orderly shutdown. It is not an offline recovery decision.
    previous = None
    while True:
        action = service.stop(5.)
        if action == 'exit':
            print('drained', flush=True)
            return 'exit'
        if action == 'hold' and allow_handoff is True:
            # shutdown() publishes its result immediately before its drain
            # thread returns. Join that thread, never repeat a storage write.
            # The service checks the stopped listener, workers, closed store,
            # sealed pending decision and lease before releasing ownership.
            try:
                session = service.lease.session
                if session is not None and session._drain is not None:
                    session._drain.join(1.)
                    outcome = service.handoff_frozen()
                    if outcome == 'frozen-exit' and service.lease.state == 'closed':
                        return outcome
            except Exception:
                # A failing release can already have closed the descriptors.
                # Never describe that as retained ownership or a handoff.
                if service.lease.state != 'hold':
                    raise
        if action != previous:
            print('shutdown:', action, file=sys.stderr, flush=True)
            previous = action
        if action != 'wait':
            # Keep ownership until an operator can investigate. Do not retry
            # storage, accept a conflict, or report success on another signal.
            while True:
                signal.pause()
        time.sleep(.02)


def _admission_notice(text):
    try:
        print(text, file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass  # A closed diagnostic stream must not abandon the drain.


def _admission_hold(service):
    _admission_notice('收尾未确认，请保留现场。')
    lease = service.lease
    if lease.state not in ('running', 'hold'):
        return  # A final identity check may have already released the lock.
    session = lease.session
    store = session._store if session is not None else lease.failure
    if ((store is not None and store._owner.is_alive())
            or (service.server is not None and service.server.thread.is_alive())
            or (session is not None and any(w.is_alive() for w in session._manager._workers))):
        # Do not return to interpreter shutdown with live owners and reset
        # signal handlers. No re-entry, repeated close, release or handoff.
        _admission_notice('启动未完成，服务已拒绝新操作。保持进程和锁，等待人工检查；请勿重复启动。')
        while True:
            signal.pause()


def _admit(service, offline, on_error, headless):
    try:
        return service.start(offline.components, on_error, headless=headless,
                             private_output=True, offline=offline)
    except BaseException as primary:
        # Before ready there is no event loop to finish an outstanding drain.
        # Observe only the very same shutdown, never attempt a retry or handoff.
        outcome = getattr(service, 'admission_cleanup', None)
        if outcome == 'wait':
            _admission_notice('启动失败，正在等待任务和存储关闭。请勿重复启动。')
            while service.admission_cleanup == 'wait':
                try:
                    service.admission_cleanup = service.stop(5.)
                except Exception as cleanup:
                    service.admission_cleanup = 'failed'
                    _admission_hold(service)
                    raise primary from cleanup
            outcome = service.admission_cleanup
        if outcome is not None and (outcome not in ('exit', 'closed') or service.lease.state != 'closed'):
            _admission_hold(service)
        raise


def launch(argv, host_type, foundation):
    from .offline import Offline
    from .archtxn import RecoveryHold
    from .job_session import StartupFailure
    if not foundation.NSThread.isMainThread():
        raise SystemExit('isolated offline launcher required')
    legacy, opts = _options(argv)
    offline = Offline(legacy)
    if opts.recovery:
        from .recovery_cli import run
        return run(legacy, opts)
    service = LeasedService(legacy)
    stopping = False
    errors = []

    def request_stop(*_):
        nonlocal stopping
        stopping = True

    def on_error(*_):
        if not isinstance(sys.exception(), (ConnectionResetError, BrokenPipeError)):
            errors.append(type(sys.exception()).__name__)

    handlers = {s: signal.signal(s, request_stop) for s in (signal.SIGTERM, signal.SIGINT)}
    host = None
    published = False
    try:
        try:
            ctx = _admit(service, offline, on_error, opts.headless)
        except (RecoveryHold, StartupFailure) as exc:
            if (isinstance(exc, StartupFailure) and exc.closed and service.lease.state == 'closed'
                    and service.lease.session is None and service.server is None
                    and isinstance(exc.__cause__, Frozen) and str(exc.__cause__) in (
                        '分卷安装未对账，禁止恢复或重试', '归档或恢复记录安装未对账，禁止恢复或重试',
                        '归档安装保全未对账，禁止恢复或重试')):
                print('归档安装未对账，拒绝启动。请保留整个站点，停止写入并联系维护者，不可续装、删除或重试。', file=sys.stderr)
                raise SystemExit(5) from None
            if (isinstance(exc, StartupFailure) and exc.closed and service.lease.state == 'closed'
                    and service.lease.session is None and service.server is None
                    and isinstance(exc.__cause__, Frozen) and str(exc.__cause__) == '解压合并未对账，禁止恢复或重试'):
                print('解压合并未对账，拒绝启动。请保留整个站点，停止写入并联系维护者，不可续装或重试。', file=sys.stderr)
                raise SystemExit(5) from None
            # AppContext checks the manifest before creating Session. With no
            # manifest the manager may still refuse a durable overwrite intent.
            if isinstance(exc, StartupFailure) and not (
                    exc.closed and service.lease.state == 'closed' and isinstance(exc.__cause__, Frozen)
                    and str(exc.__cause__) == '覆盖结果未对账，禁止恢复或重试'):
                raise
            if service.lease.state != 'closed' or service.lease.session is not None or service.server is not None:
                raise
            print('覆盖事务未核实，拒绝启动。请保留整个站点，停止写入并联系维护者。', file=sys.stderr)
            raise SystemExit(5) from None
        except BlockingIOError:
            if service.lease.state != 'refused':
                raise
            print('profile busy', file=sys.stderr)
            raise SystemExit(3) from None
        except sqlite3.DatabaseError as exc:
            # Only a failed database read during admission. Do not translate
            # contention, unknown errors, or a failure after partial startup.
            code = getattr(exc, 'sqlite_errorcode', None)
            if (type(code) is not int or (code & 0xff) not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB)
                    or service.lease.state != 'closed' or service.lease.session is not None
                    or service.lease.failure is not None or service.ctx is not None or service.server is not None):
                raise
            print('profile frozen: 任务库损坏或格式无法识别。已拒绝启动，请停止写入，保留全部现场，'
                  '核对同一备份中的任务库和凭证；不要重建或重复提交。',
                  file=sys.stderr)
            raise SystemExit(4) from None
        except (Frozen, OSError) as exc:
            # Only classify a pre-session refusal. A partial startup with an
            # outstanding store or worker must not be reported as a safe stop.
            if (service.lease.state not in ('closed', 'refused') or service.lease.session is not None
                    or service.lease.failure is not None):
                raise
            if str(exc) == 'unverified pager' and isinstance(exc, Frozen):
                reason = '无法核实任务库日志模式或锁，请停止写入'
            elif isinstance(exc, OSError) or str(exc) == 'old lock identity changed':
                reason = '无法核实资料路径或独占锁'
            else:
                reason = ('提交凭证与任务库不一致' if str(exc) == 'unconfirmed commit'
                          else '无法核实资料完整性')
            print('profile frozen:', reason + '。已拒绝启动，请保留现场并核对同一备份的任务库和凭证；不要重复提交。',
                  file=sys.stderr)
            raise SystemExit(4) from None
        try:
            if not opts.headless:
                host = host_type(service, request_stop=request_stop)
                ctx.window = host.window
                ctx.bridge = host.bridge
            deadline = time.monotonic() + 15
            while not stopping:
                if errors or not service.server.thread.is_alive():
                    raise RuntimeError('local server unavailable', errors)
                if not published:
                    if opts.headless or ctx.ui_ready.is_set():
                        if host and (ctx.ui_ready_checks != dict(bridge=True, dom=True, meta=True, engine=True)
                                     or host.window.isVisible() or host.view.configuration().websiteDataStore().isPersistent()):
                            raise RuntimeError('UI startup checks failed')
                        service.lease.check()
                        _publish(opts.port_file, service)
                        published = True
                        if host and host.visible:
                            host.window.makeKeyAndOrderFront_(None)
                    elif time.monotonic() >= deadline:
                        raise TimeoutError('UI not ready')
                if host and host.visible:
                    host.pump()
                elif host:
                    foundation.NSRunLoop.currentRunLoop().runUntilDate_(
                        foundation.NSDate.dateWithTimeIntervalSinceNow_(.03))
                else:
                    time.sleep(.05)
        finally:
            try:
                if host:
                    host.close()
                    ctx.window = ctx.bridge = None
            finally:
                outcome = _drain(service, allow_handoff=(stopping and published and not errors
                                                         and not offline.blocked and sys.exception() is None))
        if errors:
            raise RuntimeError('handler failed', errors)
        if offline.blocked:
            raise RuntimeError('unexpected platform access', offline.blocked)
        if outcome == 'frozen-exit':
            print('shutdown: frozen-exit。历史快照冲突已封存，任务库仍冻结。请保留整个站点，停止写入并联系维护者，勿重复提交。', file=sys.stderr, flush=True)
            raise SystemExit(7)
        print('closed', flush=True)
    finally:
        for sig, handler in handlers.items():
            signal.signal(sig, handler)
