"""Single-owner job lifecycle. No storage discovery, worker or application import."""
from dataclasses import dataclass, replace
from enum import Enum, auto
from typing import Protocol

LIMIT = 40


class Refused(Exception):
    """Caller must not publish the requested change."""


class Frozen(Refused):
    """Require external reconciliation under exclusive ownership before reopening."""


class Commit(Enum):
    DURABLE = auto()
    UNCHANGED = auto()  # definitely not published
    UNKNOWN = auto()
    CONFLICT = auto()


@dataclass(frozen=True, slots=True)
class Ticket:
    epoch: str
    serial: int  # generation at admission, not the reusable display id
    job_id: str
    kind: str
    payload: str


@dataclass(frozen=True, slots=True)
class Row:
    ticket: Ticket
    status: str


@dataclass(frozen=True, slots=True)
class Image:
    epoch: str
    generation: int
    active: tuple[Ticket, ...] = ()
    history: tuple[Row, ...] = ()
    schema: int = 1
    review: bool = False
    overflow: tuple[Row, ...] = ()
    history_limit: int = LIMIT
    # Linked outputs have a second lifetime, independent of history retention.
    # These tickets are neither executable nor user-dismissible interruptions.
    releases: tuple[Ticket, ...] = ()
    # A generated archive is not a receipt for the writable public path.
    deliveries: tuple[Ticket, ...] = ()


class Store(Protocol):
    def load_confirmed(self) -> Image:
        """Return a durable, exclusively owned image or raise. Never default to empty."""
        ...

    def compare_commit(self, old: Image, new: Image) -> Commit:
        """Compare and publish atomically. No implicit retries or callbacks."""
        ...


def _text(value):
    return type(value) is str and bool(value.strip())


def _check(s):
    if (type(s) is not Image or type(s.schema) is not int or s.schema != 1
            or s.review is not False or not _text(s.epoch)
            or type(s.generation) is not int or s.generation < 0
            or type(s.active) is not tuple or type(s.history) is not tuple
            or type(s.overflow) is not tuple or type(s.releases) is not tuple or len(s.history) > LIMIT
            or type(s.deliveries) is not tuple
            or type(s.history_limit) is not int or not 0 <= s.history_limit <= LIMIT):
        raise Frozen('invalid or unresolved authority')
    rows = s.history + s.overflow
    for row in rows:
        if (type(row) is not Row or type(row.status) is not str
                or row.status not in ('done', 'interrupted')):
            raise Frozen('invalid history')
    if any(r.status != 'interrupted' for r in s.overflow):
        raise Frozen('invalid overflow')
    if (sum(r.status == 'done' for r in s.history) > s.history_limit
            or not s.history_limit and s.history):
        raise Frozen('history exceeds retention policy')
    seen = set()
    for t in (*s.active, *s.releases, *s.deliveries, *(r.ticket for r in rows)):
        if (type(t) is not Ticket or not _text(t.epoch) or t.epoch != s.epoch
                or type(t.serial) is not int or not 0 < t.serial <= s.generation
                or t.serial in seen or not _text(t.job_id) or not _text(t.kind)
                or not _text(t.payload)):
            raise Frozen('invalid instance')
        seen.add(t.serial)
    if len({t.job_id for t in s.active + s.releases + s.deliveries} | {r.ticket.job_id for r in rows}) != len(seen):
        raise Frozen('ambiguous visible id')
    if any(t.kind != 'compress' for t in s.deliveries):
        raise Frozen('invalid delivery')
    for guard in s.releases:
        target = guard.job_id.removeprefix('release-')
        if (not target or target == guard.job_id or guard.kind != 'compress'
                or any(t.job_id == target for t in s.active)
                or any(r.ticket.job_id == target and (r.status != 'done' or r.ticket.kind != guard.kind
                       or r.ticket.serial >= guard.serial) for r in rows)):
            raise Frozen('ambiguous release')


def review_after_clear(state: Image) -> tuple[Row, ...]:
    # Removing visible history is not an acknowledgement of recovery items.
    return tuple(row for row in state.history if row.status == 'interrupted') + state.overflow


def retain(rows, overflow, limit):
    """Keep up to limit ordinary rows; spill only interruptions, never discard them."""
    if type(limit) is not int or not 0 <= limit <= LIMIT:
        raise Refused('invalid retention limit')
    ordinary = min(limit, sum(row.status == 'done' for row in rows))
    available = LIMIT - ordinary if limit else 0
    visible, pending = [], []
    for row in rows:
        if row.status == 'interrupted':
            if available == 0:
                pending.append(row)
                continue
            available -= 1
        elif row.status == 'done':
            if ordinary == 0:
                continue
            ordinary -= 1
        else:
            raise Frozen('unknown retention row')
        visible.append(row)
    return tuple(visible), tuple(pending) + overflow


class Lifecycle:
    """Use under the manager lock. Open only at startup after fencing prior owners."""
    def __init__(self, store: Store, validate, recover):
        self._store = store
        self._validate = validate
        self._recover = recover
        self.recovered = 0
        self._frozen = True
        try:
            state = store.load_confirmed()
        except Exception as exc:
            raise Frozen('authority unavailable') from exc
        _check(state)
        if state.releases:
            # Inspect offline only; never open paths from a stored receipt here.
            raise Frozen('归档安装保全未对账，禁止恢复或重试')
        validate(state)
        self._state = state
        self._frozen = False
        if state.active:
            rows = tuple(Row(replace(t, payload=recover(t)), 'interrupted')
                         for t in reversed(state.active))
            visible, pending = retain(rows + state.history, state.overflow, state.history_limit)
            self._publish((), visible, pending)
            self.recovered = len(rows)

    @property
    def frozen(self):
        return self._frozen

    @property
    def state(self) -> Image:
        if self._frozen:
            raise Frozen('reload required')
        return self._state

    def _publish(self, active, history, overflow=None, *, clearing=False, limit=None, releases=None, deliveries=None):
        old = self.state
        new = replace(old, generation=old.generation + 1, active=active, history=history,
                      releases=old.releases if releases is None else releases,
                      deliveries=old.deliveries if deliveries is None else deliveries,
                      overflow=old.overflow if overflow is None else overflow,
                      history_limit=old.history_limit if limit is None else limit)
        _check(new)
        self._validate(new)
        self._frozen = True
        try:
            # Select before writing. An exception can follow a durable commit.
            commit = self._store.compare_commit
            if clearing:
                commit = getattr(self._store, 'compare_clear', commit)
            result = commit(old, new)
        except Exception as exc:
            raise Frozen('commit outcome unknown') from exc
        if result is Commit.UNCHANGED:
            self._frozen = False
            raise Refused('not committed')
        if result is not Commit.DURABLE:
            raise Frozen('uncertain commit or ownership conflict')
        self._state = new
        self._frozen = False

    def admit(self, job_id: str, kind: str, payload: str) -> Ticket:
        s = self.state
        if (not _text(job_id) or not _text(kind)
                or any(r.ticket.job_id == job_id for r in s.history + s.overflow)
                or any(t.job_id == job_id for t in s.active + s.deliveries)):
            raise Refused('invalid or duplicate job')
        ticket = Ticket(s.epoch, s.generation + 1, job_id, kind, payload)
        self._publish(s.active + (ticket,), s.history)
        return ticket  # only now may the caller enqueue

    def revise(self, ticket, payload):
        s = self.state
        if not any(t is ticket for t in s.active):
            raise Refused('stale revision')
        updated = replace(ticket, payload=payload)
        self._publish(tuple(updated if t is ticket else t for t in s.active), s.history)
        return updated

    def generated(self, ticket, payload):
        state = self.state
        if not any(t is ticket for t in state.active) or ticket.kind != 'compress':
            raise Refused('stale generation')
        pending = replace(ticket, payload=payload)
        self._publish(tuple(t for t in state.active if t is not ticket), state.history,
                       deliveries=(pending,) + state.deliveries)

    def interrupt_stage(self, ticket):
        """Retire the active intent and retain a review row in one commit."""
        state = self.state
        if ticket.kind != 'compress' or not any(t is ticket for t in state.active):
            raise Refused('stale stage')
        row = Row(replace(ticket, payload=self._recover(ticket)), 'interrupted')
        self._publish(tuple(t for t in state.active if t is not ticket), state.history,
                      (row,) + state.overflow)

    def handoff(self, expected, ticket):
        # Explicit manual custody transfer, not an assertion that a shared file
        # is still valid. Never delete files or turn this into a 'done' row.
        if self.state is not expected or not any(t is ticket for t in expected.deliveries):
            raise Refused('stale handoff')
        self._publish(expected.active, expected.history,
                      deliveries=tuple(t for t in expected.deliveries if t is not ticket))

    def finish(self, ticket: Ticket, status: str, payload=None, *, escrow=False) -> Ticket | None:
        s = self.state
        if (type(ticket) is not Ticket or type(ticket.serial) is not int
                or not all(_text(x) for x in (ticket.epoch, ticket.job_id, ticket.kind))
                or not any(t is ticket for t in s.active) or type(status) is not str
                or status not in ('done', 'error', 'cancelled')):
            raise Refused('stale instance or invalid result')
        active = tuple(t for t in s.active if t != ticket)
        history = s.history
        overflow = s.overflow
        if status == 'done':  # I01 _record only lists successful completions
            row = Row(replace(ticket, payload=payload), status)
            history, overflow = retain((row,) + history, overflow, s.history_limit)
        guard = None
        releases = s.releases
        if escrow:
            if ticket.kind != 'compress' or status != 'done':
                raise Refused('invalid release request')
            guard = replace(ticket, serial=s.generation + 1, job_id='release-' + ticket.job_id)
            releases += (guard,)
        self._publish(active, history, overflow, releases=releases)
        return guard

    def release(self, guard: Ticket) -> None:
        s = self.state
        if not any(t is guard for t in s.releases):
            raise Refused('stale release')
        self._publish(s.active, s.history, releases=tuple(t for t in s.releases if t is not guard))

    def set_retention(self, expected, limit):
        s = self.state
        if expected is not s:
            raise Refused('stale retention decision')
        visible, pending = retain(s.history, s.overflow, limit)
        if limit != s.history_limit:
            self._publish(s.active, visible, pending, limit=limit)

    def acknowledge(self, expected: Image, ticket: Ticket) -> None:
        s = self.state
        if expected is not s or not any(r.ticket is ticket for r in s.overflow):
            raise Refused('stale review')
        self._publish(s.active, s.history, tuple(r for r in s.overflow if r.ticket is not ticket))

    def clear(self, expected: Image) -> None:
        """Additional snapshot fence; does not replace the UI/job-card scope check."""
        s = self.state
        _check(expected)
        if expected != s:
            raise Refused('scope changed')
        self._publish(s.active, (), review_after_clear(s), clearing=True)
