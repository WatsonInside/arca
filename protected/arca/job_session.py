"""Isolated, single-manager session. No default paths or worker startup."""
from threading import Condition, Thread, local
from contextlib import contextmanager
from copy import deepcopy
from time import monotonic
from .job_owner import OwnedStore
from .job_state import Refused
from .jobs import JobManager


class StartupFailure(RuntimeError):
    def __init__(self, store, closed):
        super().__init__('manager initialization failed')
        self.store = store
        self.closed = closed


class RequestView:
    def __init__(self, session):
        self._session = session

    def _checked(self):
        if self._session.current() is not self:
            raise Refused('expired request')
        return self._session._manager

    def __getattr__(self, name):
        if name not in ('submit', 'cancel', 'remove', 'clear_scope', 'clear_finished',
                        'jobs_snapshot', 'review_page', 'acknowledge', 'delivery', 'get', 'require_open',
                        'active_count', 'history_snapshot', 'retry_document', 'retention', 'list'):
            raise AttributeError(name)
        def invoke(*args, **kwargs):
            return getattr(self._checked(), name)(*args, **kwargs)
        return invoke

    @contextmanager
    def locked(self):
        with self._checked()._cv:
            yield

    def reserved(self, path):
        with self.locked():
            return path in self._checked()._targets.values()

    def pending_outputs(self):
        # Approval compares snapshots by identity. Reuse the projection only
        # within this request and for the exact same immutable lifecycle image.
        from . import custody
        with self.locked():
            image = self._checked()._life.state
        if getattr(self, '_claim_image', None) is not image:
            self._claims = custody.reservations(image)
            self._claim_image = image
        return self._claims

    def repair_block(self):
        from . import custody
        with self.locked():
            image = self._checked()._life.state
        return custody.repair_block(image)

    def prepare_output_root(self, path):
        import os
        manager = self._checked()
        with manager._publication:
            manager.require_open()
            guard = manager.output_guard()
            blocked = guard.prospective(path)
            if blocked:
                return guard.warning(blocked)
            os.makedirs(path, exist_ok=True)

    def output_guard(self):
        return self._checked().output_guard()

    def submit_reserved(self, job, task, path):
        with self.locked():
            if self.reserved(path):
                raise Refused('target already reserved')
            self.submit(job, task)
            self._checked()._targets[job.id] = path

    def submit_merge(self, job, opts, path):
        """Join exactly one fresh extraction. Never share a write reservation."""
        import os
        with self.locked():
            manager = self._checked()
            owners = [key for key,value in manager._targets.items() if value == path]
            if len(owners) != 1:
                raise Refused('ambiguous extraction predecessor')
            first = manager.jobs.get(owners[0])
            if (not first or first.kind != 'extract' or job.kind != 'extract'
                    or first.destPath != job.destPath or first.bucket != job.bucket
                    or not job.bucket or manager._buckets[first.id] != os.path.realpath(job.bucket)
                    or first.status not in ('queued','running') or first.cancel.is_set()
                    or not getattr(first._task,'creates_directory',False)
                    or opts['_planned'] != 'pending' or opts['overwrite'] not in ('rename','skip')
                    or os.path.lexists(job.destPath)):
                raise Refused('incompatible extraction predecessor')
            task = self.task('extract',dict(opts,_predecessor=first))
            self.submit(job, task)
            manager._targets[job.id] = path

    @contextmanager
    def preparing(self):
        manager = self._checked()
        with manager._cv:
            manager.require_open()
            manager._preparing += 1
        try:
            yield
        finally:
            with manager._cv:
                manager._preparing -= 1
                manager._cv.notify_all()

    def overwrite_task(self, opts, target, approval):
        manager = self._checked()
        def prepared(job):
            manager.run_overwrite(job, opts, target, approval)
        prepared.overwrite = True
        return prepared

    def task(self, kind, *args):
        # Task closures need manager lifetime, not HTTP request lifetime.
        from . import jobs
        if kind not in ('compress', 'extract', 'test', 'par2'):
            raise Refused('unknown task')
        return getattr(jobs, 'make_' + kind + '_task')(self._checked(), *args)


class Session:
    def __init__(self, folder, initial=None, *, engine, settings, timeout=5.0):
        self._scope = local()
        self._cv = Condition()
        self._active = 0
        self._drain = None
        self._unpublished = False
        self._result = None
        self._store = OwnedStore(folder, initial, timeout=timeout)
        try:
            self._manager = JobManager(engine, settings, store=self._store)
        except BaseException as exc:
            raise StartupFailure(self._store, self._store.close(timeout)) from exc

    @contextmanager
    def operation(self):
        if getattr(self._scope, 'inside', False):
            raise Refused('nested admission')
        with self._cv:
            if self._unpublished or self._drain is not None:
                raise Refused('session closing')
            self._active += 1
        try:
            self._scope.inside = RequestView(self)
            yield
        finally:
            self._scope.inside = False
            with self._cv:
                self._active -= 1
                self._cv.notify_all()

    def current(self):
        if not getattr(self._scope, 'inside', False):
            raise Refused('outside operation')
        return self._scope.inside

    def call(self, name, *args, **kwargs):
        if name not in ('submit', 'cancel', 'remove', 'clear_scope', 'clear_finished',
                        'jobs_snapshot', 'review_page', 'acknowledge'):
            raise Refused('unsupported session request')
        with self.operation():
            return getattr(self.current(), name)(*args, **kwargs)

    def mark_unpublished(self):
        with self._cv:
            if self._drain is None:
                self._unpublished = True

    def _finish(self, deadline):
        with self._cv:
            self._cv.wait_for(lambda: not self._active)
        try:
            remaining = max(0., deadline - monotonic())
            if self._unpublished:
                report = self._manager.shutdown(remaining, unpublished=True)
            else:
                report = self._manager.shutdown(remaining)
        except Exception:
            report = dict(ok=False, frozen=True, shutdownError=True)
        # Never release the store underneath an unfinished running task.
        safe = not report.get('shutdownError') and report.get('executing') is False and not any(
            item['status'] == 'running' for item in report['unfinished']) and (
                not report['pending'] or report['frozen'] or report.get('recoveryHold') is True)
        closed = safe and self._store.close(None)
        with self._cv:
            self._result = dict(report, ok=report['ok'] and closed,
                                storageClosed=closed, draining=False, retryDrain=not safe)
            self._cv.notify_all()

    def shutdown(self, timeout=5.0, *, retry=False):
        deadline = monotonic() + max(0., timeout)
        with self._cv:
            if self._drain is None or (retry and self._result and self._result['retryDrain']):
                # A retry never reopens admission or replays a storage request.
                drain = Thread(target=self._finish, args=(deadline,), daemon=False)
                drain.start()
                self._drain = drain
                self._result = None
            if not self._cv.wait_for(lambda: self._result is not None,
                                     max(0., deadline - monotonic())):
                return dict(ok=False, draining=True, storageClosed=False)
            return deepcopy(self._result)


def exit_action(report):
    if type(report) is not dict:
        return 'hold'
    if report.get('draining') is True:
        return 'wait'
    if report.get('draining') is not False:
        return 'hold'
    if report.get('retryDrain') is True:
        return 'inspect'
    if (report.get('retryDrain') is False and report.get('ok') is True
            and report.get('storageClosed') is True and report.get('frozen') is False
            and report.get('unfinished') == [] and report.get('pending') == []
            and report.get('executing') is False and report.get('recoveryHold') is False
            and 'shutdownError' not in report):
        return 'exit'
    return 'hold'
