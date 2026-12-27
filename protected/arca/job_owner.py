"""Single-use synthetic SQLite session. One manager; explicit external shutdown."""
from queue import SimpleQueue
from threading import Event, Lock, Thread, current_thread
from .job_sqlite import Store
from .job_state import Frozen, Commit


_VERIFY_SOURCE = object()


class OwnedStore:
    def __init__(self, folder, initial=None, *, timeout=5.0):
        if not 0 < timeout <= 60:
            raise ValueError('storage deadline')
        self._timeout = timeout
        self._calls = Lock()
        self._gate = Lock()
        self._closing = self._loaded = self._closed = False
        self._mail = SimpleQueue()
        self._owner = Thread(target=self._run, args=(folder, initial),
                             name='arca-synthetic-storage', daemon=False)
        self._owner.start()

    def _stop(self):
        with self._gate:
            if not self._closing:
                self._closing = True
                self._mail.put(None)

    def _run(self, folder, initial):
        store = None
        try:
            while True:
                request = self._mail.get()
                if request is None:
                    return
                args, result, ready = request
                try:
                    if not args:
                        store = Store(folder, initial)
                        value = store.load_confirmed()
                    elif args[0] is _VERIFY_SOURCE:
                        store._check_source()
                        value = True
                    else:
                        value = store.compare_commit(*args)
                        if value is not Commit.DURABLE:
                            self._stop()
                    result.append(value)
                except BaseException:
                    # Never send a traceback (or the connection) across threads.
                    self._stop()
                    return
                finally:
                    ready.set()
        finally:
            try:
                if store is not None:
                    store.close()
            except BaseException:
                self._closed = False
            else:
                self._closed = True

    def _call(self, *args):
        if current_thread() is self._owner:
            raise Frozen('recursive storage call')
        with self._calls:
            result, ready = [], Event()
            with self._gate:
                if self._closing or bool(args) != self._loaded:
                    raise Frozen('inactive or already bound')
                self._loaded = True
                self._mail.put((args, result, ready))
            try:
                if not ready.wait(self._timeout) or not result:
                    raise Frozen('storage outcome unknown')
                return result[0]
            except BaseException:
                self._stop()
                raise

    def verify_source(self):
        if self._call(_VERIFY_SOURCE) is not True:
            raise Frozen('source not confirmed')

    def load_confirmed(self):
        return self._call()

    def compare_commit(self, old, new):
        return self._call(old, new)

    def compare_clear(self, old, new):
        return self._call(old, new, True)

    def close(self, timeout=5.0):
        """Transport closure only. Caller must also check manager shutdown."""
        self._stop()
        self._owner.join(timeout)
        return not self._owner.is_alive() and self._closed
