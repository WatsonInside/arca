"""I01 synthetic startup. One controller thread owns acquisition and shutdown."""
from threading import current_thread
from .shared_lock import shared_lock
from .job_session import StartupFailure, exit_action

# Losing the controller reference must not finalize a live lock generator.
_active = set()


class StartupLease:
    def __init__(self, home):
        self._owner = current_thread()
        self._lock = shared_lock(home)
        self.state = 'new'
        self.session = None
        self.failure = None

    def _controller(self):
        if current_thread() is not self._owner:
            raise RuntimeError('wrong startup controller')

    def start(self, factory):
        self._controller()
        if self.state != 'new':
            raise RuntimeError('single use')
        self.state = 'refused'
        self.check = self._lock.__enter__()
        _active.add(self)
        self.state = 'hold'
        try:
            self.session = factory()
        except StartupFailure as exc:
            self.failure = exc.store
            if exc.closed:
                self._release()
            raise
        # Unknown factory failures retain the lease; never infer clean shutdown.
        self.check()
        self.session._manager.start_workers()
        self.state = 'running'
        return self.session

    def _release(self):
        self.state = 'releasing'
        self._lock.__exit__(None, None, None)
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
            return self.state
        if self.session is None:
            return 'hold'
        report = self.session.shutdown(timeout, retry=retry)
        action = exit_action(report)
        if action == 'exit':
            if self.session._drain.is_alive() or any(
                    w.is_alive() for w in self.session._manager._workers):
                return 'wait'
            self._release()
        return action
