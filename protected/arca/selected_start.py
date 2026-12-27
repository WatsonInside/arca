"""I01 synthetic startup. One controller thread owns acquisition and shutdown."""
from threading import current_thread
from time import monotonic
from .shared_lock import shared_lock, LeaseBinding
from .job_state import Frozen
from .selection import _locked
from .job_session import StartupFailure, exit_action

# Losing the controller reference must not finalize a live lock generator.
_active = set()


class StartupLease:
    def __init__(self, home):
        self._owner = current_thread()
        self._home = home
        self._lock = shared_lock(home, announce=True)
        self.state = 'new'
        self.session = None
        self.failure = None

    def _controller(self):
        if current_thread() is not self._owner:
            raise RuntimeError('wrong startup controller')

    def start(self, *, engine=None, settings=None, factory=None):
        from .job_session import Session
        self._controller()
        if self.state != 'new':
            raise RuntimeError('single use')
        self.state = 'refused'
        self.check = self._lock.__enter__()
        _active.add(self)
        self.state = 'hold'
        try:
            if _locked(self._home,self.check,'inspect') != ('new',0):
                raise Frozen('not selected for new storage')
            from .compat import check_app
            check_app(self._home)
            self.check()
            binding = LeaseBinding(self._home, self.check)
        except BaseException:
            self._release()
            raise
        try:
            self.session = (Session(binding,engine=engine,settings=settings)
                            if factory is None else factory(binding))
        except StartupFailure as exc:
            self.failure = exc.store
            if exc.closed:
                self._release()
            raise
        # Unknown factory failures retain the lease; never infer clean shutdown.
        self.check()
        try:
            self.session._store.verify_source()
            self.check()
        except BaseException:
            self.stop()
            raise
        self.session._manager.start_workers()
        self.state = 'running'
        return self.session

    def _release(self):
        self.state = 'releasing'
        try:
            self._lock.__exit__(None, None, None)
        except BaseException:
            # ExitStack closed the descriptors even if the last identity
            # check failed. Do not advertise either a clean exit or a held lock.
            self.state = 'release-failed'
            raise
        finally:
            _active.remove(self)
        self.state = 'closed'

    def stop(self, timeout=5.0, *, retry=False):
        self._controller()
        if self.state not in ('running', 'hold'):
            raise RuntimeError('not active')
        self.state = 'hold'
        if self.failure is not None:
            if self.failure.close(timeout):
                self._release()
            elif self.failure._owner.is_alive() or self.failure._closed:
                # The owner can finish just after the timed join. Only a new
                # positive close result may release the lease; no re-open.
                return 'wait'
            return self.state
        if self.session is None:
            return 'hold'
        deadline = monotonic() + timeout
        report = self.session.shutdown(timeout, retry=retry)
        action = exit_action(report)
        if action == 'exit':
            # The result notification precedes the drain thread's return.
            # A failed startup has no event loop to re-poll a transient wait.
            drain = self.session._drain
            if drain.is_alive():
                drain.join(max(0., deadline - monotonic()))
            if drain.is_alive():
                return 'wait'
            for worker in self.session._manager._workers:
                if worker.is_alive():
                    worker.join(max(0., deadline - monotonic()))
                    if worker.is_alive():
                        return 'wait'
            self._release()
        return action
