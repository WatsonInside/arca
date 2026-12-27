"""Isolated AppContext startup; the legacy lock home is NOT the new app home."""
from pathlib import Path
import os
from .selected_start import StartupLease
from .server import AppContext, Server


class LeasedService:
    def __init__(self, legacy_home):
        from . import profile
        root = profile.root()
        home = Path.home()
        if (home.parent != root or not home.name.startswith('run-') or home.resolve() != home
                or any(os.environ.get(k) != str(home) for k in
                       ('HOME', 'TMPDIR', 'ARCA_HOME', 'CFFIXED_USER_HOME'))):
            raise ValueError('separate synthetic home required')
        if home == legacy_home.with_name('run-'+legacy_home.name[7:]):
            raise ValueError('task storage must not be the application home')
        self.lease = StartupLease(legacy_home)
        self.ctx = self.server = None
        self._stopped = False
        self.admission_cleanup = None

    def start(self, make_components, on_error, *, private_output=False, headless=False, offline=None):
        binding = None
        def factory(folder):
            nonlocal binding
            binding = folder
            constructing = False
            def before_session():
                nonlocal constructing
                constructing = True
            try:
                engine, settings = make_components()
                self.ctx = AppContext(engine, settings, str(Path(__file__).parent/'web'),
                                      folder=folder, offline=offline, before_session=before_session)
            except BaseException:
                # Only a known pre-session refusal can release immediately.
                # Missing self.ctx alone is not proof: the store may be live.
                if not constructing:
                    self.lease._release()
                raise
            self.ctx.headless = headless
            return self.ctx.session
        if self.lease.state != 'new':
            raise RuntimeError('single use')
        try:
            self.lease.start(factory=factory)
            self.lease.check()
            # Failed admission must not allocate a new private output on each
            # restart. Bind only after recovery, before creating the listener.
            from .profile import PrivateOutput
            output = PrivateOutput(binding) if private_output is True else None
            if offline is not None and output is not None:
                offline.bind_output(output)
            self.ctx._private_output = output
            self.lease.check()
            self.server = Server(self.ctx)
            self.server.httpd.handle_error = on_error
            self.server.start()
            self.lease.check()
        except BaseException as primary:
            if self.lease.state == 'release-failed':
                self.admission_cleanup = 'failed'
            if self.lease.state in ('running', 'hold'):
                self.admission_cleanup = 'pending'
                # Close the request gate before listener shutdown can block or
                # fail. Existing operations still count toward the same drain.
                if self.lease.session is not None:
                    self.lease.session.mark_unpublished()
                try:
                    self.admission_cleanup = self.stop()
                except Exception as cleanup:
                    self.admission_cleanup = 'failed'
                    raise primary from cleanup
            raise
        return self.ctx

    def stop(self, timeout=5., *, retry=False):
        self.lease._controller()
        if not self._stopped and self.server is not None:
            if self.server.thread.is_alive():
                self.server.stop()
            else:
                self.server.httpd.server_close()
            if self.server.thread.is_alive() or self.server.httpd.fileno() != -1:
                return 'hold'
            self._stopped = True
        return self.lease.stop(timeout, retry=retry)

    def handoff_frozen(self, *, refresh=False):
        """Transfer a reviewable conflict, never authorize a clean exit.

        An explicit refresh can stage a new pending decision under the held
        lease. It cannot accept a decision or restart the stopped service.
        """
        from contextlib import closing
        import sqlite3
        from .selection import _locked, Frozen, check_pager
        lease = self.lease
        lease._controller()
        if (type(refresh) is not bool or not self._stopped or lease.state != 'hold' or lease.session is None
                or self.server is None or self.server.thread.is_alive()
                or self.server.httpd.fileno() != -1):
            return 'hold'
        session = lease.session
        if (session._drain is None or session._drain.is_alive()
                or any(w.is_alive() for w in session._manager._workers)):
            return 'hold'
        report = session.shutdown(0)
        if (report.get('frozen') is not True or report.get('storageClosed') is not True
                or report.get('draining') is not False or report.get('retryDrain') is not False
                or report.get('executing') is not False or report.get('recoveryHold') is not False
                or report.get('pending') != [] or report.get('unfinished') != []
                or 'shutdownError' in report):
            return 'hold'
        path = lease._home.with_name('run-'+lease._home.name[7:]) / 'synthetic.sqlite'
        try:
            lease.check()
            stamp = path.lstat()
            if path.resolve() != path or stamp.st_nlink != 1:
                return 'hold'
            try:
                _locked(lease._home, lease.check, 'inspect')
            except Frozen as exc:
                if str(exc) not in ('inventory', 'persistent hold'):
                    return 'hold'
            else:
                return 'hold'
            # A hold can also mean quarantine or irreversible damage. Only a
            # decision that passes the offline review protocol is transferable.
            if refresh:
                _locked(lease._home, lease.check, 'refresh')
            ticket = _locked(lease._home, lease.check, 'preview')
            # Imported profiles transfer to the CLI, not the internal fixture
            # API. A pending ticket alone does not prove that the CLI can
            # review it (writable snapshot, unfinished transaction, etc.).
            from . import compat
            if compat.receipt(lease._home) is not None:
                summary = _locked(lease._home, lease.check, 'history-preview')
                if summary['next'] != 'history-keep-new':
                    return 'hold'
            with closing(sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=0)) as db:
                check_pager(db)
                db.execute('begin')
                if (db.execute('select id,phase,rev from choice').fetchall() != [(1,'hold',0)]
                        or db.execute('select id,state,evidence from conflict').fetchall() != [(1,'pending',ticket)]
                        or db.execute('pragma integrity_check').fetchall() != [('ok',)]):
                    return 'hold'
            lease.check()
            if not os.path.samestat(stamp, path.lstat()):
                return 'hold'
        except (OSError, sqlite3.Error, Frozen, ValueError):
            return 'hold'
        lease._release()
        return 'frozen-exit'
