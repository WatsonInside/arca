"""Background job queue: two directory-isolated workers, progress + history."""
from __future__ import annotations

import os
import re
import shutil
import sys
import threading
import time
import uuid
import json
from .job_state import Lifecycle, Refused, Frozen
from .job_sqlite import Store as SQLiteStore, LocalLifecycle
from .job_owner import OwnedStore

from . import archtxn
from . import engine as eng
from . import par2 as par2_mod
from . import procs
from . import resources
from . import util
from . import keyring
from . import zipfix
from . import zst


def is_heavy_compress(opts: dict) -> bool:
    """Only a positively identified maximum engine level is heavy."""
    try:
        fmt = opts.get("format") or ""
        if not isinstance(fmt, str):
            return False
        fmt = fmt.lower()
        level = opts.get("level", 3)
        if fmt == "tar.zst":
            return zst.resolve_level(level) == 19
        if fmt not in eng.CREATE_FORMATS:
            return False
        return eng._level(level) == 9
    except (TypeError, ValueError, IndexError, OverflowError):
        return False


class JobSnapshot(dict):
    """Wire record already filtered using this job's own credential context."""


_JOB_CODES = frozenset(util.ERROR_RECOVERY) | {
    'recovery_hold', 'unsafe_archive', 'engine_missing', 'password', 'space_unknown',
}
_RESULT_KEYS = frozenset('ok detail archive parts size sizeText total ratio warning files dest bytes recoveryFiles '
                         'partial skipped preservedOriginals par2 par2Error zstd repaired damaged '
                         'requestedThreads resolvedThreads'.split())


def _job_value(key, value, secrets):
    # Identity and worker state are generated independently of the password.
    # A one-character password must not change cancellation or retirement.
    if key in ('id', 'kind', 'mode', 'status') or (key == 'errorCode' and value in _JOB_CODES):
        return value
    if key == 'result' and isinstance(value, dict):
        return {(k if k in _RESULT_KEYS else keyring.redact(k, secrets)): keyring.redact(v, secrets)
                for k, v in value.items()}
    return keyring.redact(value, secrets)


def _action_paths(record):
    # These strings are fed back to stat/open/recompress. Never turn a masked
    # label into a different real file, or silently drop just one input. Also
    # cover older completion records; don't change the underlying receipt.
    def invalid(paths):
        return (not isinstance(paths, (list, tuple)) or
                any(not isinstance(p, str) or '[REDACTED]' in p for p in paths))
    if invalid(record.get('inputs', ())):
        record['inputs'] = []
    if invalid(record.get('outputs', ())) or invalid((record.get('destPath', ''), record.get('srcPath', ''))):
        record.update(outputs=[], destPath='', srcPath='')
    return record


def _private_value(value, secrets):
    # Never prefill a modified path or silently shorten a partial selection.
    # Protocol keys are not supplied by the user; check only field values.
    if isinstance(value, str):
        return '[REDACTED]' in value or any(s in value for s in secrets)
    if isinstance(value, (list, tuple)):
        return any(_private_value(v, secrets) for v in value)
    return False


class Job:
    __slots__ = ("id", "kind", "title", "subtitle", "status", "percent", "phase",
                 "item", "speed", "eta", "total", "done", "outputs", "error",
                 "errorCode", "errorDetail", "errorRecovery", "errorTarget",
                 "created", "started", "finished", "cancel", "result", "log",
                 "srcPath", "destPath", "format", "sizeText", "inputs", "bucket",
                 "planned", "mode", "request", "_lock", "_task", "_secrets", "heavy",
                 "_save_password", "_saving", "passwordSaveFailed", "passwordRemembered",
                 "_sealed", "_committed", "_cleared", "_termination_pending",
                 "_created_dir", "_recorded_dir", "_escrow", "_space", "_unpublished", "recoveryNote")

    def __init__(self, kind: str, title: str, **extra):
        self._sealed = self._committed = False
        self._created_dir = self._recorded_dir = None
        self._escrow = None
        self._unpublished = False
        self.recoveryNote = ''
        self._space = extra.get('space')  # Server estimate, never a retry or persisted authority.
        self._termination_pending = False
        self.id = uuid.uuid4().hex[:12]
        self.kind = kind
        self.title = title
        self.subtitle = extra.get("subtitle", "")
        self.status = "queued"
        self.percent = 0.0
        self.phase = "等待中"
        self.item = ""
        self.speed = 0.0
        self.eta = None
        self.total = int(extra.get("total", 0) or 0)
        self.done = 0
        self.outputs = []
        self.error = ""
        # Structured failure details: the stable code and recovery drive the
        # page's wording; errorDetail keeps raw engine lines for diagnostics.
        self.errorCode = ""
        self.errorDetail = ""
        self.errorRecovery = ""
        self.errorTarget = ""
        self.created = time.time()
        self.started = None
        self.finished = None
        self.cancel = threading.Event()
        self.result = {}
        self.log = ""
        self.srcPath = extra.get("srcPath", "")
        self.destPath = extra.get("destPath", "")
        self.bucket = extra.get("bucket", "")
        self.format = extra.get("format", "")
        # Where this job is expected to write (archive target / extract dest).
        # Kept in the crash journal so an interrupted run can name its output
        # without guessing from the (possibly missing) final outputs.
        self.planned = extra.get("planned", "")
        # fresh vs merge is decided by the running extract task; the server also
        # pre-fills it when the job is created (dest existence) so queued jobs
        # already word cancel/retry hints with the real cleanup contract.
        self.mode = extra.get("mode", "")
        # 可重试的安全参数（白名单，绝不含密码）：只用于中断任务的"预填重开"，
        # 不进入 to_dict()/UI，也不参与自动执行。
        self.request = extra.get("request") or None
        self.sizeText = ""
        # Kept so a finished compression can be repeated from its context menu
        # without the user re-picking every file.
        self.inputs = list(extra.get("inputs") or [])
        self._lock = threading.RLock()
        self._secrets = tuple(p for p in extra.get("secrets", ()) if p)
        if self.request and isinstance(self.request, dict) and any(
                _private_value(v, self._secrets) for v in
                (self.planned, self.srcPath, self.destPath, *self.request.values())):
            self.request = None
        self.heavy = bool(extra.get("heavy", False))
        self._save_password = extra.get("save_password")
        self._saving = self.passwordSaveFailed = self.passwordRemembered = False
        # Set only when a confirmed clear removes this Job; a late _record must not resurrect it.
        self._cleared = False

    def prepare_removal(self):
        # A request may already hold this Job after manager.get(). Invalidate
        # its pending retry under the same lock used to claim the callback.
        with self._lock:
            if self._saving or self.status in ('queued', 'running'):
                return False
            self._save_password = None
            return True

    def release_task(self):
        """Drop engine closures; only an explicit failed save can be retried."""
        with self._lock:
            self._task = None
            if not self.passwordSaveFailed:
                self._save_password = None

    def save_password(self, *, retry=False):
        # Never let a Keychain exception change the engine result or leak into logs.
        with self._lock:
            if retry and (self.status != "done" or not self.passwordSaveFailed or self._saving):
                return None
            save, self._save_password = self._save_password, None
            if not save:
                return None
            self._saving = True
        try:
            result = save()
        except Exception:
            result = False
        with self._lock:
            self.passwordRemembered = result is True
            self.passwordSaveFailed = result is False
            if self.passwordSaveFailed:
                self._save_password = save
            if retry:
                self._saving = False
        return result

    def to_dict(self):
        with self._lock:
            fields = {
                "id": self.id, "kind": self.kind, "title": self.title,
                "subtitle": self.subtitle, "status": self.status,
                "percent": round(self.percent, 1), "phase": self.phase,
                "item": self.item, "speed": round(self.speed, 1),
                "eta": self.eta, "total": self.total, "done": self.done,
                "outputs": list(self.outputs), "error": self.error,
                "errorCode": self.errorCode,
                "errorDetail": self.errorDetail,
                "errorRecovery": self.errorRecovery,
                "recoveryNote": self.recoveryNote,
                "errorTarget": self.errorTarget,
                "created": self.created, "started": self.started,
                "finished": self.finished, "srcPath": self.srcPath,
                "destPath": self.destPath, "format": self.format,
                "sizeText": self.sizeText, "result": self.result,
                "inputs": list(self.inputs),
                "mode": self.mode,
                "commitStarted": self._sealed,
                "canPrefill": (self.request is not None and self.kind in ('compress', 'extract')
                               and not (self.kind == 'compress' and self.request.get('overwrite') is True)),
                "passwordRemembered": self.passwordRemembered,
                "passwordSaveFailed": self.passwordSaveFailed,
                "savingPassword": self._saving,
            }
            return _action_paths(JobSnapshot((k, _job_value(k, v, self._secrets)) for k, v in fields.items()))

    def update(self, **kw):
        with self._lock:
            for k, v in kw.items():
                # Keep filesystem identities internal. Mask only at the wire boundary.
                setattr(self, k, v if k in ('destPath','srcPath','outputs','inputs') else _job_value(k, v, self._secrets))

    def progress(self, percent, item="", speed=0.0):
        with self._lock:
            if percent is not None:
                self.percent = float(percent)
                if self.total:
                    self.done = int(self.total * self.percent / 100.0)
            if item:
                self.item = keyring.redact(item, self._secrets)
            if speed:
                self.speed = speed
            if self.total and self.speed > 1 and self.percent < 100:
                remain = self.total * (1 - self.percent / 100.0)
                self.eta = int(remain / self.speed) if self.speed else None
            elif self.percent >= 99.9:
                self.eta = 0


JOURNAL_SCHEMA = 2
_RETRY_KINDS = ("compress", "extract", "test")

_SAFE_REQUEST_FIELDS = {
    "compress": ("inputs", "destDir", "name", "format", "level", "method",
                 "solid", "splitBytes", "excludeMeta", "encryptNames",
                 "threads", "par2Percent", "par2Single", "overwrite"),
    "extract": ("path", "destDir", "autoFolder", "overwrite", "entries"),
    "test": ("path",),
}


def safe_request(kind: str, body: dict) -> dict:
    """从一次真实请求里提取可安全持久化的参数。

    白名单最小化：不含密码、不记得密码标记、不含引擎路径与其他敏感字段。
    """
    req = {}
    for key in _SAFE_REQUEST_FIELDS.get(kind, ()):
        if key not in body:
            continue
        value = body[key]
        if isinstance(value, (str, int, float, bool)) or value is None:
            req[key] = value
        elif isinstance(value, (list, tuple)) and all(isinstance(v, str) for v in value):
            req[key] = list(value)
    if isinstance(req.get("inputs"), list):
        req["inputs"] = [p for p in req["inputs"] if isinstance(p, str)]
    if isinstance(req.get("entries"), list):
        req["entries"] = [p for p in req["entries"] if isinstance(p, str)]
    if isinstance(req.get("format"), str):
        req["format"] = req["format"][:12]
    return req


def retry_plan(engine, request: dict, kind: str):
    """校验一份持久化请求，返回 (plan, error)。

    只做只读校验与预填数据准备，绝不排队、绝不自动执行；源对象已被移动/
    删除时给出明确错误或警告，由用户重新确认后才提交。
    """
    req = dict(request or {})
    warnings = []
    scope_invalid = False
    scope_issue = ""
    if kind == "compress":
        inputs = [p for p in (req.get("inputs") or []) if isinstance(p, str)]
        alive = [p for p in inputs if os.path.exists(p)]
        missing = [p for p in inputs if p not in alive]
        if not alive:
            return None, "原任务的输入文件都不在了，无法重开"
        if missing:
            warnings.append("有 %d 个输入已不存在，已从预填中移除" % len(missing))
        req["inputs"] = alive
        dest = req.get("destDir") or ""
        if dest and not os.path.isdir(dest):
            warnings.append("目标目录已不存在，开始时将重新创建")
    elif kind in ("extract", "test"):
        path = req.get("path") or ""
        if not path or not os.path.exists(path):
            return None, "原归档已不存在，无法重开"
        if kind == "extract":
            dest = req.get("destDir") or ""
            if dest and not os.path.isdir(dest):
                warnings.append("目标目录已不存在，开始时将重新创建")
            entries_present = "entries" in req
            entries = req.pop("entries", None)
            if entries_present:
                # Any recorded entries field means the original job was partial.
                # Empty/malformed records are never proof of a whole-archive job:
                # keep the signal invalid and drop the untrusted field from plan.
                scope_invalid = True
                valid = (isinstance(entries, list) and len(entries) > 0
                         and all(isinstance(p, str) and p.strip() for p in entries))
                if valid:
                    warnings.append("原任务为部分解压；条目选择已失效，请在预览中重新勾选")
                    scope_issue = "partial-entries-dropped"
                else:
                    warnings.append("原任务为部分解压，但条目选择记录为空或已损坏；"
                                    "无法确认原范围，请重新选择或明确确认整包解压")
                    scope_issue = "partial-entries-corrupt"
    else:
        return None, "该任务类型不支持预填重开"
    plan = {"kind": kind, "request": req, "warnings": warnings}
    if kind == "extract":
        plan["scopeInvalid"] = scope_invalid
        if scope_invalid:
            plan["scopeIssue"] = scope_issue
    return plan, None


def _pack(value):
    return json.dumps(value, allow_nan=False, sort_keys=True)


class QueueClosed(Frozen, RuntimeError):
    """Explicit shutdown also satisfies legacy submit callers."""


class JobManager:
    def __init__(self, engine: eng.Engine, settings, *, store):
        self.engine = engine
        self.settings = settings
        self.jobs: dict[str, Job] = {}
        self.order: list[str] = []
        self._q: list[str] = []
        self._cv = threading.Condition()
        # Acquire only outside _cv. An extraction publishes under this lock;
        # new installs acquire it only to register their durable name claims.
        self._publication = threading.Lock()
        self._space_lock = threading.Lock()
        self._space_claims = {}
        self._buckets: dict[str, str] = {}
        self._busy: set[str] = set()
        self._heavy_active = False
        self._targets: dict[str, str] = {}
        # Set by shutdown(): after that point new submits are refused so a
        # quitting app cannot start work it will never let finish.
        self._shutdown_requested = False
        self._closing = self.held = self._exclusive = False
        self._preparing = 0
        self._tickets = {}
        self._seen = set()
        self._review_session = uuid.uuid4().hex
        self._workers = []
        self._history_save_state = None
        if isinstance(store, SQLiteStore):
            raise Refused('use OwnedStore for SQLite')
        lifecycle = LocalLifecycle if isinstance(store, OwnedStore) else Lifecycle
        self._dispatch_store = store if isinstance(store, OwnedStore) else None
        self._life = lifecycle(store, self._validate_image, self._recover)
        initial = self._life.state
        self.interrupted = [json.loads(r.ticket.payload)['item'] for r in
                            (initial.history + initial.overflow) if r.status == 'interrupted'][:self._life.recovered]
        self._seen.update(row.ticket.job_id for row in self._life.state.history + self._life.state.overflow)
        self._seen.update(t.job_id for t in initial.deliveries)
        self._handoffs = {}

    def require_open(self):
        with self._cv:
            if self._life.frozen or self._closing or self.held or self._exclusive:
                raise Frozen('queue unavailable')

    def _review_key(self, state, ticket):
        return dict(session=self._review_session, generation=str(state.generation),
                    serial=str(ticket.serial), id=ticket.job_id)

    def delivery(self, body):
        from . import delivery
        with self._cv:
            self.require_open()
            state = self._life.state
            if type(body) is not dict or type(body.get('expect')) is not dict:
                raise Refused('缺少交付范围')
            t = next((t for t in state.deliveries if self._review_key(state, t) == body['expect']), None)
            if not t:
                raise Refused('交付范围已变化')
            taking = body.get('action') == 'take'
            if taking:
                proof = self._handoffs.pop(t.job_id, None)
                if (set(body) != {'expect','action','confirm','review'} or body['confirm'] is not True
                        or not isinstance(body['review'], str) or not proof or proof[0] != state.generation
                        or time.monotonic() >= proof[1] or proof[2] != body['review']):
                    raise Refused('需要重新核对')
            else:
                self._handoffs.pop(t.job_id, None)
                doc = delivery.validate(t)
                fields = {'expect','action'}
                if doc.get('privatePath'):
                    fields.add('target')
                    # Compare only; never open a caller-supplied location.
                    if body.get('target') != doc['item']['outputs'][0]:
                        raise Refused('请核对原始完整目标路径')
                if set(body) != fields or body['action'] != 'inspect':
                    raise Refused('交付操作无效')
        report = delivery.inspect(t)
        with self._cv:
            self.require_open()
            if state is not self._life.state:
                raise Refused('交付范围已变化')
            if taking:
                if not report['matched']:
                    raise Refused('共享路径已变化，保留副本与票据')
                delivery.record_review(t)
                self._life.handoff(state, t)
                card = self.jobs.get(t.job_id)
                if card:
                    card.update(status='handed', phase='已由用户接管，保全文件仍在')
                return dict(ok=True, custody='manual', folder=report['folder'])
            review = None
            if report['matched']:
                review = uuid.uuid4().hex
                self._handoffs[t.job_id] = (state.generation, time.monotonic() + 90, review)
            return dict(ok=True, **report, review=review)

    def review_page(self, start):
        with self._cv:
            self.require_open()
            state = self._life.state
            rows = []
            for row in state.overflow[start:start + 10]:
                t = row.ticket
                doc = json.loads(t.payload)
                item = doc['item']
                scope = 'unknown'
                if t.kind == 'extract' and doc['retry'] is not None:
                    scope = 'partial' if doc['entries'] is not None else 'whole'
                rows.append(dict(expect=self._review_key(state, t), kind=t.kind,
                                 title=item['title'], source=item['srcPath'], dest=item['destPath'],
                                   note=item['note'], scope=scope, entries=doc['entries'],
                                    **({'preserveClosure': True} if {'mergeClosure','installClosure'} & doc.keys() else {}),
                                   retryable=doc['retry'] is not None))
            return dict(ok=True, total=len(state.overflow), rows=rows)

    def retention(self, change=None):
        with self._cv:
            self.require_open()
            state = self._life.state
            def snapshot(image):
                return dict(session=self._review_session, generation=str(image.generation),
                            limit=image.history_limit, count=sum(r['status'] == 'done' for r in self.history))
            if change is not None:
                if (type(change) is not dict or set(change) != {'expect', 'confirm', 'limit'}
                        or change['confirm'] is not True or type(change['limit']) is not int
                        or not 0 <= change['limit'] <= 40 or type(change['expect']) is not dict
                        or _pack(change['expect']) != _pack(snapshot(state))):
                    raise Refused('invalid or stale retention decision')
                self._life.set_retention(state, change['limit'])
            return snapshot(self._life.state)

    def acknowledge(self, body):
        with self._cv:
            self.require_open()
            if (type(body) is not dict or set(body) != {'confirm', 'expect'}
                    or body['confirm'] is not True or type(body['expect']) is not dict):
                return False
            state = self._life.state
            for row in state.overflow:
                if self._review_key(state, row.ticket) == body['expect']:
                    # Preserve both the status lookup and any durable write claims.
                    if {'mergeClosure','installClosure'} & json.loads(row.ticket.payload).keys():
                        return False
                    self._life.acknowledge(state, row.ticket)
                    return True
            return False

    @staticmethod
    def _requires_exclusive(task):
        return any(getattr(task, key, False) for key in ('overwrite','exchange','repair'))

    def _next_locked(self):
        if self._life.frozen or self.held or self._closing or self._exclusive:
            return None
        for i in self._q:
            job = self.jobs[i]
            if self._requires_exclusive(job._task):
                return None if self._busy or self._preparing else i
            if self._buckets[i] not in self._busy and not (job.heavy and self._heavy_active):
                return i
        return None

    def seal(self, job):
        with self._cv:
            if job.cancel.is_set() or self._closing or self.held or self._life.frozen:
                raise archtxn.RecoveryHold('提交前已中断')
            job._sealed = True

    def seal_extract(self, job, exchange_record=None):
        # Persist the uncertainty boundary before the first visible write.
        with self._cv:
            self.seal(job)
            ticket = self._tickets[job]
            doc = json.loads(ticket.payload)
            item = doc['item']
            if ticket.kind != 'extract' or item['mode'] not in ('fresh', 'merge'):
                raise Refused('invalid extraction boundary')
            item['publishPending'] = True
            if exchange_record is not None:
                if not self._exclusive or not getattr(job._task, 'exchange', False) or item['mode'] != 'merge':
                    raise Refused('invalid exchange boundary')
                item['exchangeStage'] = exchange_record['stage']
                doc['exchangePlan'] = exchange_record
            doc['retry'] = doc['entries'] = None
            self._tickets[job] = self._life.revise(ticket, _pack(doc))

    def confirm_exchange(self, job):
        with self._cv:
            ticket = self._tickets[job]
            doc = json.loads(ticket.payload)
            if (not self._exclusive or not job._sealed or self.held or not getattr(job._task, 'exchange', False)
                    or doc['exchangePlan']['phase'] != 'switching' or doc['retry'] is not None):
                raise Refused('invalid exchange commit')
            doc['exchangePlan']['phase'] = 'cleanup-pending'
            self._tickets[job] = self._life.revise(ticket, _pack(doc))

    def seal_overwrite(self, job):
        # Confirm the durable boundary before touching *any* old backup. If this
        # write is uncertain, the manifest and the old bytes must survive.
        with self._cv:
            self.seal(job)
            self._advance(job, 'switching', 'cleanup-pending')

    def output_guard(self):
        from . import custody
        with self._cv:
            image = self._life.state
        return custody.Guard(custody.reservations(image))

    def seal_install(self, job, stage):
        with self._publication:
            guard = self.output_guard()
            guard.reject(guard.archive(stage.target))
            self._register_install(job, stage)

    def _register_install(self, job, stage):
        with self._cv:
            # Cancel won the same lock before any install intent or public write.
            if job.cancel.is_set() and not job._sealed and not self.held and not self._life.frozen:
                raise RuntimeError('已取消')
            self.seal(job)
            ticket = self._tickets[job]
            doc = json.loads(ticket.payload)
            if ticket.kind != 'compress' or doc['item']['outputs'] != [str(stage.destination)]:
                raise Refused('暂存目标不一致')
            names = [stage.root.name] + ([stage.preservation['folder']] if stage.split else [])
            if doc.pop('stageHints', None) != names:
                raise Refused('暂存位置与入队记录不符')
            # Only the sealed install needs the exact parent for offline review.
            if item_parent := doc['item']['destPath']:
                if os.path.normpath(item_parent) != str(stage.destination.parent):
                    raise Refused('暂存父目录与目标不符')
            doc['item']['destPath'] = str(stage.destination.parent)
            doc['item'].update(mode='overwrite-install-pending', stage=stage.root.name)
            doc.update(stage.evidence())
            if stage.split:
                from .volume_delivery import validate_plan
            else:
                from .receipt import validate_plan
            validate_plan(doc)
            doc['retry'] = doc['entries'] = None
            self._tickets[job] = self._life.revise(ticket, _pack(doc))

    def _advance(self, job, previous, phase, *, plan=None):
        with self._cv:
            ticket = self._tickets[job]
            doc = json.loads(ticket.payload)
            sealed = phase == 'installed' and job._committed and job._sealed
            if (doc['item']['mode'] != 'overwrite-' + previous or not self._exclusive
                    or job.status != 'running' or self.held
                    or (not sealed and (self._closing or job.cancel.is_set()))):
                raise Refused('invalid overwrite transition')
            if phase in ('starting', 'switching'):
                if (not plan or plan['job'] != job.id
                        or plan['phase'] != ('staging' if phase == 'starting' else 'switching')
                        or doc['item']['outputs'] != [plan['target']]
                        or len(_pack(plan)) > 524288):
                    raise Refused('invalid overwrite plan')
                if phase == 'switching' and doc['overwritePlan'] != archtxn.staging_plan(plan):
                    raise Refused('overwrite authority changed')
                doc['overwritePlan'] = plan
            doc['item']['mode'] = 'overwrite-' + phase
            self._tickets[job] = self._life.revise(ticket, _pack(doc))

    def _bind_receipt(self, job, transaction, binding):
        with self._cv:
            ticket = self._tickets[job]
            doc = json.loads(ticket.payload)
            prior = doc.get('overwriteReceipts', {'dirs': binding['dirs'], 'records': []})
            n = len(binding['records'])
            if (self.held or self._closing or not self._exclusive or job.status != 'running'
                    or job.cancel.is_set() or doc['overwritePlan']['id'] != transaction
                    or not 1 <= n <= 3 or prior['dirs'] != binding['dirs']
                    or prior['records'] != binding['records'][:-1]
                    or doc['item']['mode'] != ('overwrite-starting' if n == 1 else 'overwrite-switching')):
                raise Refused('invalid overwrite receipt transition')
            doc['overwriteReceipts'] = binding
            self._tickets[job] = self._life.revise(ticket, _pack(doc))
            return self._tickets[job]

    def _confirm_receipt(self, job, transaction, binding):
        # A normal return alone is not an acknowledgement. Only the exact live
        # revision issued by Lifecycle after Commit.DURABLE can authorize rename.
        with self._cv:
            previous = self._tickets[job]
            confirmed = self._bind_receipt(job, transaction, binding)
            if (confirmed is previous or confirmed is not self._tickets[job]
                    or not any(t is confirmed for t in self._life.state.active)):
                raise Refused('unconfirmed overwrite receipt')
            return confirmed

    def run_overwrite(self, job, opts, target, approval):
        from . import custody
        # Exclusive dispatch drains earlier writers and prevents new producers
        # until this task ends. A handoff can only shrink this snapshot.
        with self._cv:
            if not self._exclusive or self._tickets.get(job) is None:
                raise Refused('覆盖未独占调度')
            pending = custody.reservations(self._life.state)
        try:
            _require_output(opts, target)
        except Refused:
            # A late worker may have lost its output lease AND hit a permanent
            # reservation. Explain the latter from the bound snapshot alone.
            # A miss must still refuse; never walk an unauthorized directory.
            stale = custody.conflicts(pending, target, *approval, verified=False)
            if stale:
                raise Refused(custody.message(pending, {row['id'] for row in stale})) from None
            raise
        blocked = custody.conflicts(pending, target, *approval, verified=True)
        if blocked:
            raise Refused(custody.message(pending, {row['id'] for row in blocked}))
        if job.cancel.is_set():
            raise RuntimeError('已取消')
        _require_output(opts, target)
        if archtxn.inventory(target, parity=bool(opts['par2Percent'])) != approval:
            raise RuntimeError('目标已变化，请重新确认')
        txn = None
        try:
            archtxn.recover_pending(self.engine)
            txn = archtxn.begin(job.id, target, approval=approval, par2_percent=opts['par2Percent'],
                                 bind_receipt=lambda key, record: self._confirm_receipt(job, key, record),
                                 publish_start=lambda p: self._advance(job, 'queued', 'starting', plan=p),
                                 par2_single=opts['par2Single'])
            self._advance(job, 'starting', 'staging')
            archtxn._hit('encoder-ready')
            opts.update(output=txn.staging, _txn=txn)
            make_compress_task(self, opts)(job)
            if txn.phase != 'done':
                raise archtxn.RecoveryHold('未确认提交')
        except Exception as exc:
            if txn is not None and txn.phase == 'done' and not self._life.frozen and json.loads(
                    self._tickets[job].payload)['item']['mode'] == 'overwrite-installed':
                raise
            if (txn is not None and txn.phase == 'staging' and not self._life.frozen
                    and not isinstance(exc, (Refused, archtxn.TxnError))
                    and json.loads(self._tickets[job].payload)['item']['mode'] == 'overwrite-staging'):
                try:
                    empty = archtxn.abort_empty(txn)
                except Exception:
                    empty = False
                if empty:
                    raise  # Report the actual encoder failure; nothing was switched.
            with self._cv:
                self.held = True
                self._cv.notify_all()
            raise archtxn.RecoveryHold('覆盖未确认，已暂停调度。请保留全部文件并联系支持。') from exc

    @property
    def history(self):
        state = self._life.state
        hidden = {t.job_id.removeprefix('release-') for t in state.releases}
        return [json.loads(r.ticket.payload)['item'] for r in state.history if r.ticket.job_id not in hidden]

    def retry_document(self, job_id):
        with self._cv:
            state = self._life.state
            # A missing document would let the HTTP handler use its cached
            # request. An unresolved install is a refusal, not a cache miss.
            for ticket in state.active:
                if ticket.job_id == job_id and json.loads(ticket.payload)['item']['mode'] in (
                        'install-pending', 'overwrite-install-pending'):
                    raise Refused('归档安装未对账，禁止重试')
            for row in state.history + state.overflow:
                if row.ticket.job_id == job_id and row.status == 'interrupted':
                    return json.loads(row.ticket.payload)['retry']
            return None

    @classmethod
    def _validate_image(cls, state):
        from . import delivery
        for ticket in state.deliveries:
            if _pack(delivery.validate(ticket)) != ticket.payload:
                raise Frozen('invalid delivery ticket')
        for guard in state.releases:
            from .receipt import validate_plan
            doc = json.loads(guard.payload)
            item = doc['item']
            if (_pack(doc) != guard.payload or guard.job_id != 'release-' + item['id']
                    or item['kind'] != 'compress' or item['status'] != 'active'
                    or item['mode'] != 'overwrite-install-pending' or 'volumeSet' in doc
                    or not item['stage'].startswith('.arca-new-') or len(doc['flatReceipt']) != 4
                    or doc['retry'] is not None or doc['entries'] is not None):
                raise Frozen('invalid release ticket')
            validate_plan(doc)
        for t, status in ([(t, 'active') for t in state.active] +
                          [(r.ticket, r.status) for r in state.history + state.overflow]):
            doc = json.loads(t.payload)
            item, retry = doc['item'], doc['retry']
            if (_pack(doc) != t.payload or item['id'] != t.job_id
                    or item['kind'] != t.kind or item['status'] != status):
                raise Frozen('inconsistent job')
            if {'installIntent','installClosure'} & doc.keys():
                from .install_close import validate
                validate(t, doc, state.generation)
            if 'stageHints' in doc:
                from .private_output import valid_locations
                hidden = (status == 'interrupted' and item['outputs'] == [] and item['destPath'] == ''
                          and retry is None and doc['entries'] is None)
                if (not valid_locations(doc['stageHints']) or t.kind != 'compress'
                        or status not in ('active', 'interrupted') or item.get('mode', '') != ''
                        or (not hidden and (type(item['outputs']) is not list or len(item['outputs']) != 1
                            or type(item['outputs'][0]) is not str or not os.path.isabs(item['outputs'][0])
                            or (len(doc['stageHints']) == 2) != item['outputs'][0].endswith('.parts')))
                        or set(doc) != {'item','retry','entries','stageHints'} or 'stage' in item):
                    raise Frozen('invalid private stage hints')
            if 'publishPending' in item and (
                    item['publishPending'] is not True or t.kind != 'extract'
                    or retry is not None or status == 'done'
                    or (status == 'active' and item.get('mode') not in ('fresh', 'merge'))):
                raise Frozen('invalid extraction boundary')
            if status == 'interrupted' and item['result']['retryable'] is not (retry is not None):
                raise Frozen('inconsistent retry flag')
            if retry is not None:
                req = retry['request']
                if (status == 'done' or retry['kind'] != t.kind or retry['id'] != t.job_id
                        or type(retry['passwordRequired']) is not bool
                         or type(retry['schema']) is not int or retry['schema'] != JOURNAL_SCHEMA
                         or not cls._valid_retry_request(t.kind, req)
                        or req != safe_request(t.kind, req)
                        or doc['entries'] != req.get('entries')):
                    raise Frozen('ambiguous retry')
            elif doc['entries'] is not None:
                raise Frozen('missing scope')

    @staticmethod
    def _recover(ticket):
        doc = json.loads(ticket.payload)
        item = doc['item']
        mode = item.pop('mode')
        if 'exchangeStage' in item or 'exchangePlan' in doc:
            raise Frozen('解压合并未对账，禁止恢复或重试')
        if mode in ('install-pending', 'overwrite-install-pending'):
            kind = '分卷' if 'volumeSet' in doc else '归档或恢复记录'
            raise Frozen(kind + '安装未对账，禁止恢复或重试')
        if mode == 'overwrite-queued':
            if ticket.kind != 'compress' or doc['retry'] is not None:
                raise Frozen('invalid queued overwrite')
            item['outputs'] = []
        elif isinstance(mode, str) and mode.startswith('overwrite'):
            raise Frozen('覆盖结果未对账，禁止恢复或重试')
        item.update(status='interrupted', recoveredAt=time.time(), note=('解压提交结果待核对，请先检查目标目录，不要重复解压。'
                          if item.get('publishPending') else _interrupted_note(mode)),
                    result=dict(interrupted=True, mode=mode, expected=item.pop('total'),
                                retryable=doc['retry'] is not None))
        if 'stageHints' in doc:
            item['note'] = _stage_note(doc['stageHints'])
            if not item['destPath']:
                # Active authority expires here. Keep only generated stage clues.
                item['outputs'] = []
                item['note'] += '\n目标路径已隐藏，请人工核对原目录，不能预填。'
        return _pack(doc)

    def _admission(self, job, overwrite=False, hints=None):
        snap = job.to_dict()
        item = {k: snap[k] for k in ('id','kind','title','subtitle','srcPath','destPath',
                                     'format','total','mode')}
        private = _private_value(job.planned, job._secrets)
        item.update(status='active', finished=job.created, sizeText='',
                    outputs=[job.planned] if job.planned and (not private or hints or overwrite) else [])
        retry = entries = None
        if overwrite:
            item['mode'] = 'overwrite-queued'
        elif job.request is not None:
            if not self._valid_retry_request(job.kind, job.request):
                raise Refused('invalid retry request')
            req = safe_request(job.kind, job.request)
            entries = req.get('entries')
            if entries and not all(e.strip() for e in entries):
                raise Refused('invalid selection')
            retry = dict(id=job.id, kind=job.kind, request=req, created=job.created,
                         schema=JOURNAL_SCHEMA, passwordRequired=bool(job._secrets))
        doc = dict(item=item, retry=retry, entries=entries)
        if hints is not None:
            # The worker binds outputs[0] exactly; the display parent must not
            # reintroduce it into history after an interrupted admission.
            if job.destPath and os.path.normpath(job.destPath) != os.path.dirname(job.planned):
                raise Refused('暂存父目录与目标不符')
            item['destPath'] = '' if private else os.path.dirname(job.planned)
            doc['stageHints'] = list(hints)
        return _pack(doc)

    def journal_update(self, job, *, mode):
        with self._cv:
            if job not in self._tickets or mode not in ('fresh', 'merge'):
                raise Refused('invalid update')
            t = self._tickets[job]
            doc = json.loads(t.payload)
            if t.kind != 'extract':
                raise Refused('not an extraction')
            doc['item']['mode'] = mode
            self._tickets[job] = self._life.revise(t, _pack(doc))

    def pending_count(self):
        with self._cv:
            state = self._life.state
            return len(state.active) + len(state.releases) + len(state.deliveries)

    def _retire(self, job, status, payload=None):
        self._life.finish(self._tickets[job], status, payload)
        del self._tickets[job]

    @staticmethod
    def _completion(snap):
        item = {k: snap[k] for k in ('id','kind','title','subtitle','finished',
                'outputs','srcPath','destPath','format','sizeText','status','result')}
        return _pack(dict(item=item, retry=None, entries=None))

    def _install_hold(self, job):
        # Called under _cv. The in-memory ticket can still be the pre-seal
        # version if the commit was durable but its reply was lost.
        self.held = self._closing = True
        self._history_save_state = 'failed'
        names = getattr(job._task, 'stage_hints', ())
        note = ('归档安装结果未确认，目标可能已有部分文件。请保留目标和以下预定位置，'
                '停止写入后用 install-preview 核对；不要删除、续装或重试。\n' + '\n'.join(names))
        job.update(status='error', request=None, phase='安装待核实', finished=time.time(),
                   error='安装结果未确认，保留现场，禁止自动重试。', errorCode='recovery_hold',
                   errorRecovery='请停止写入并保留现场。', recoveryNote=note)
        self._cv.notify_all()

    def _finish_generated(self, job):
        # Keep status running until the storage owner confirms this exact ticket.
        # Neither file hashing nor saving credentials may hold the queue lock.
        stage = job._escrow
        try:
            stage.verify_install()
            if job._save_password:
                job.update(phase='正在保存密码', item='')
                try:
                    job.save_password()
                finally:
                    job.update(_saving=False)
                stage.verify_install()
            if not stage.split:
                stage.detach_public_links()
            with self._cv:
                doc = json.loads(self._tickets[job].payload)
                evidence = stage.evidence()
                if (self.held or not job._sealed or doc['item']['mode'] != 'overwrite-install-pending'
                        or doc['item']['stage'] != stage.root.name
                        or any(doc[key] != value for key, value in evidence.items())):
                    raise Refused('安装票据不一致')
                finished = time.time()
                item = doc['item']
                pending = dict(item=dict(id=job.id, outputs=item['outputs'], stage=item['stage'], status='generated'),
                               **evidence)
                if _private_value(item['outputs'], job._secrets):
                    pending['privatePath'] = True
                self._life.generated(self._tickets[job], _pack(pending))
                del self._tickets[job]
                job.update(status='generated', percent=100.0, phase='归档已生成，共享路径待核对',
                           finished=finished, eta=0, item='', request=None)
        except Exception:
            with self._cv:
                self._install_hold(job)

    def _record(self, job):
        with self._cv:
            if job not in self._tickets:
                return False
            if (job.status != 'done' and (json.loads(self._tickets[job].payload)['item']['mode'] in ('install-pending', 'overwrite-install-pending')
                    or (job._sealed and self._life.frozen and getattr(job._task, 'stage_hints', None)))):
                self.held = self._closing = True
                self._cv.notify_all()
                return False
            if self.held and (getattr(job._task, 'overwrite', False) or getattr(job._task, 'exchange', False)):
                # Preserve the durable evidence even if the manifest disappears.
                self._closing = True
                return False
            snap = job.to_dict()
            payload = None
            try:
                if job._unpublished:
                    ticket = self._tickets[job]
                    if snap['status'] not in ('cancelled', 'error') or 'stageHints' not in json.loads(ticket.payload):
                        raise Refused('ambiguous private stage')
                    self._life.interrupt_stage(ticket)
                    del self._tickets[job]
                    return True
                if snap['status'] == 'done':
                    payload = self._completion(snap)
                self._retire(job, snap['status'], payload)
            except (Refused, TypeError, ValueError):
                self._history_save_state = 'failed'
                self._closing = True
                return False
            if snap['status'] == 'done':
                self._history_save_state = 'saved'
                if job.kind == 'extract' and job.mode == 'fresh':
                    job._recorded_dir = job._created_dir
            return True
    # ------------------------------------------------------------------ public
    def submit(self, job: Job, task) -> Job:
        with self._cv:
            if self._shutdown_requested and not (self._life.frozen or self.held or self._exclusive):
                raise QueueClosed('queue unavailable')
            self.require_open()
            directory = job.destPath if job.kind in ("compress", "extract") else os.path.dirname(job.srcPath)
            if job.id in self._seen or job.status != 'queued':
                raise Refused('invalid submission')
            bucket = os.path.realpath(job.bucket or directory)
            admission = self._admission(job, getattr(task, 'overwrite', False), getattr(task, 'stage_hints', None))
            self._tickets[job] = self._life.admit(job.id, job.kind, admission)
            self._seen.add(job.id)
            self._buckets[job.id] = bucket
            self.jobs[job.id] = job
            self.order.insert(0, job.id)
            self._q.append(job.id)
            job._task = task
            self._cv.notify_all()
        return job

    def get(self, job_id: str) -> Job | None:
        with self._cv:
            return self.jobs.get(job_id)

    def list(self) -> list[dict]:
        with self._cv:
            return [self.jobs[i].to_dict() for i in self.order if i in self.jobs]

    def history_snapshot(self, limit=40):
        with self._cv:
            return [_action_paths(item) for item in self.history[:limit]]

    @staticmethod
    def _scope_from_snapshots(jobs: list[dict], history: list) -> dict:
        """Build the R24 clearScope shape from one frozen jobs/history snapshot."""
        job_ids = []
        job_state = []
        retained = 0
        for snap in jobs:
            jid = str(snap.get("id", ""))
            status = str(snap.get("status", ""))
            saving = bool(snap.get("savingPassword", False))
            job_state.append([jid, status, saving])
            if saving:
                retained += 1
            if status not in ("running", "queued") and not saving:
                job_ids.append(jid)
        job_state.sort(key=lambda row: row[0])
        job_ids.sort()
        history_ids = []
        for item in history:
            if isinstance(item, dict):
                value = item.get("id")
                history_ids.append("" if value is None else str(value))
            else:
                history_ids.append("")
        return {
            "jobIds": job_ids,
            "jobState": job_state,
            "historyIds": history_ids,
            "historyCount": len(history_ids),
            "retainedSaving": retained,
        }

    def _snapshot_locked(self) -> dict:
        """Caller holds self._cv: jobs, active and clearScope share one point in time."""
        jobs = [self.jobs[i].to_dict() for i in self.order if i in self.jobs]
        return {
            "jobs": jobs,
            "active": sum(1 for j in jobs if j.get("status") in ("queued", "running")),
            "clearScope": self._scope_from_snapshots(jobs, self.history),
        }

    def jobs_snapshot(self) -> dict:
        """One /api/jobs snapshot: jobs and clearScope are derived from the same state."""
        with self._cv:
            snap = self._snapshot_locked()
            snap['reviewCount'] = len(self._life.state.overflow)
            from . import delivery
            state = self._life.state
            snap['deliveries'] = [dict(**delivery.describe(t), expect=self._review_key(state,t))
                                  for t in state.deliveries]
            snap['recoveryHold'] = self.held
            snap['queuePaused'] = self._closing or self.held or self._life.frozen
            state = getattr(self, "_history_save_state", None)
            if state in ("saved", "failed"):
                snap["historySave"] = {
                    "scope": "snapshot", "state": state,
                    "saved": state == "saved",
                }
            return snap

    def clear_scope(self) -> dict:
        """Read-only authoritative scope snapshot (for the current state)."""
        with self._cv:
            return self._snapshot_locked()["clearScope"]

    @staticmethod
    def _parse_clear_expect(expect):
        """Validate the exact R24 toClearScope shape; malformed/incomplete -> None."""
        if not isinstance(expect, dict):
            return None
        required = ("jobIds", "jobState", "historyIds", "historyCount", "retainedSaving")
        if set(expect.keys()) != set(required):
            return None
        job_ids = expect.get("jobIds")
        job_state = expect.get("jobState")
        history_ids = expect.get("historyIds")
        history_count = expect.get("historyCount")
        retained = expect.get("retainedSaving")
        if not isinstance(job_ids, list) or not isinstance(job_state, list) \
                or not isinstance(history_ids, list):
            return None
        if not all(isinstance(x, str) and x != "" for x in job_ids):
            return None
        if len(set(job_ids)) != len(job_ids) or job_ids != sorted(job_ids):
            return None
        if not all(isinstance(x, str) for x in history_ids):
            return None
        if len(set(history_ids)) != len(history_ids):
            return None
        if type(history_count) is not int or history_count < 0:
            return None
        if history_count != len(history_ids):
            return None
        if type(retained) is not int or retained < 0:
            return None
        rows = []
        seen = set()
        for row in job_state:
            if not isinstance(row, (list, tuple)) or len(row) != 3:
                return None
            jid, status, saving = row
            if not isinstance(jid, str) or jid == "" or not isinstance(status, str) \
                    or type(saving) is not bool:
                return None
            if jid in seen:
                return None
            seen.add(jid)
            rows.append([jid, status, saving])
        rows.sort(key=lambda r: r[0])
        if job_state != rows:
            return None
        derived_jobs = sorted(jid for jid, status, saving in rows
                              if status not in ("running", "queued") and not saving)
        if job_ids != derived_jobs:
            return None
        if retained != sum(1 for _, _, saving in rows if saving):
            return None
        return {
            "jobIds": list(job_ids),
            "jobState": rows,
            "historyIds": list(history_ids),
            "historyCount": history_count,
            "retainedSaving": retained,
        }

    @staticmethod
    def _scope_matches(current: dict, expect: dict) -> bool:
        return (current["jobIds"] == expect["jobIds"]
                and current["jobState"] == expect["jobState"]
                and current["historyIds"] == expect["historyIds"]
                and current["historyCount"] == expect["historyCount"]
                and current["retainedSaving"] == expect["retainedSaving"])

    def _lock_all_jobs_locked(self) -> list:
        """Caller holds self._cv; freeze job status/_saving in id order (_cv -> _lock)."""
        jobs = []
        seen = set()
        for jid in self.order:
            job = self.jobs.get(jid)
            if job is not None and id(job) not in seen:
                jobs.append(job)
                seen.add(id(job))
        jobs.sort(key=lambda j: str(j.id))
        for job in jobs:
            job._lock.acquire()
        return jobs

    @staticmethod
    def _unlock_all_jobs(jobs: list) -> None:
        for job in reversed(jobs):
            try:
                job._lock.release()
            except RuntimeError:
                pass

    def active_count(self) -> int:
        """Jobs that would be damaged by replacing the app or its engines."""
        with self._cv:
            return sum(1 for jid in self.order
                       if self.jobs.get(jid) and self.jobs[jid].to_dict()["status"]
                       in ("queued", "running"))

    def cancel(self, job_id: str) -> bool:
        """Ask a queued/running job to stop and terminate its child processes.

        A queued job has no child and no output, so it is marked cancelled
        right here instead of waiting for a worker.  For a running job this
        returns once its registered children were terminated/reaped; the
        worker finishes the task itself (and clears the journal) afterwards.
        Never blocks on the task body and never touches outputs.
        """
        with self._cv:
            job = self.jobs.get(job_id)
            if not job:
                return False
            status = job.to_dict()["status"]
            if status not in ("queued", "running") or job._saving or job._sealed:
                return False
            if status == "queued":
                self._retire(job, 'cancelled')
                job.release_task()
                job.cancel.set()
                job.update(status="cancelled", phase="已取消",
                           finished=time.time(), **self._cancelled_fields())
                self._q = [i for i in self._q if i != job_id]
                self._buckets.pop(job_id, None)
                self._targets.pop(job_id, None)
                self._cv.notify_all()
                return True
            if job._termination_pending:
                return False  # do not claim the first caller has reaped anything yet
            job.cancel.set()
            job.update(phase="正在取消…")
            job._termination_pending = True
            self._cv.notify_all()
        try:
            procs.terminate_job(job_id)   # outside the lock: bounded but blocking
        finally:
            with self._cv:
                job._termination_pending = False
                self._cv.notify_all()
        return True

    def remove(self, job_id: str) -> bool:
        """Remove a finished card only; cancellation requires an explicit request."""
        with self._cv:
            job = self.jobs.get(job_id)
            if job is None or job in self._tickets or not job.prepare_removal():
                return False
            del self.jobs[job_id]
            if job_id in self.order:
                self.order.remove(job_id)
            return True

    def shutdown(self, timeout: float = 10.0, *, unpublished=False) -> dict:
        """Cancel active jobs, reap their children and drain the workers.

        Called from the UI terminate path and from headless SIGTERM/SIGINT so
        both behave the same.  Bounded by *timeout*: whatever is still running
        afterwards is reported in ``unfinished`` instead of being claimed as
        stopped. Only the unpublished idle startup drain can join beyond this
        deadline; its caller still waits in bounded intervals. Never replays jobs.
        """
        started = time.time()
        with self._cv:
            self._shutdown_requested = True
            self._closing = True
            join_idle = (unpublished is True and not self.jobs and not self.order and not self._q
                         and not self._busy and not self._exclusive and not self._preparing
                         and not self._tickets and not self._targets and not self._space_claims)
            active = [jid for jid in self.order
                      if self.jobs.get(jid) and self.jobs[jid].to_dict()["status"]
                      in ("queued", "running")]
            # Queued jobs never started: they produce no files and no child, so
            # they can be finished right here without waiting for a worker.
            for jid in list(active):
                job = self.jobs.get(jid)
                if job is None or job.to_dict()["status"] != "queued":
                    continue
                try:
                    retired = self.cancel(jid)
                except Refused:
                    retired = False
                if not retired:
                    active.remove(jid)  # still queued, never terminate as running
                    continue
                job.update(status="cancelled", phase="已取消", finished=time.time(),
                           error="应用退出，任务已取消", errorCode="cancelled")
                active.remove(jid)
            for jid in active:
                job = self.jobs.get(jid)
                if job is not None and not job._saving and not job._sealed:
                    job.cancel.set()
                    job.update(phase="应用退出，正在取消…")
            self._cv.notify_all()
            cancelled = [jid for jid in active if not self.jobs[jid]._saving and not self.jobs[jid]._sealed]
        # Outside the lock: terminate children first so blocked reads unwind.
        for jid in cancelled:
            procs.terminate_job(jid)
        deadline = started + max(0.5, float(timeout))
        for worker in self._workers:
            if worker is not threading.current_thread():
                worker.join(None if join_idle else max(0, deadline - time.time()))
        with self._cv:
            while True:
                remaining = [jid for jid in self.order
                             if self.jobs.get(jid) and self.jobs[jid].to_dict()["status"]
                             in ("queued", "running")]
                if not any(self.jobs[j].status == 'running' for j in remaining) or time.time() >= deadline:
                    break
                self._cv.wait(min(0.1, max(0.01, deadline - time.time())))
            unfinished = []
            for jid in remaining:
                job = self.jobs.get(jid)
                if job is None:
                    continue
                unfinished.append({"id": jid, "kind": job.kind,
                                   "status": job.to_dict()["status"]})
            pending = [job.id for job in self._tickets]
            executing = bool(self._busy or self._exclusive or self._preparing or
                             any(w.is_alive() for w in self._workers))
        return {"ok": not executing and not unfinished and not pending and not self._life.frozen and not self.held,
                "executing": executing,
                "recoveryHold": self.held,
                "frozen": self._life.frozen, "pending": pending, "cancelled": cancelled,
                "unfinished": unfinished,
                "seconds": round(time.time() - started, 3)}

    @staticmethod
    def _valid_retry_request(kind, request) -> bool:
        """Structural usability only; never checks whether files/archives exist."""
        if not isinstance(kind, str) or kind not in _RETRY_KINDS:
            return False
        if not isinstance(request, dict):
            return False
        if kind == "compress":
            inputs = request.get("inputs")
            if not isinstance(inputs, list) or not inputs:
                return False
            if not all(isinstance(p, str) and p for p in inputs):
                return False
            for key in ("destDir", "name", "format"):
                if key in request and request[key] is not None \
                        and not isinstance(request[key], str):
                    return False
            return True
        path = request.get("path")
        if not isinstance(path, str) or not path:
            return False
        if kind == "extract":
            if "destDir" in request and request["destDir"] is not None \
                    and not isinstance(request["destDir"], str):
                return False
            if "entries" in request:
                entries = request["entries"]
                if not isinstance(entries, list) or not entries \
                        or not all(isinstance(e, str) and e.strip() for e in entries):
                    return False
        return True

    def clear_finished(self, detailed: bool = False, expect=None) -> dict:
        """Clear only the scope the caller confirmed.

        A missing/malformed/incomplete expect never degrades to a full clear.
        A valid but stale expect returns scopeChanged without touching jobs,
        history or retry requests. Commit before detaching any cards.
        """
        removed = retained = history_cleared = 0
        history_save = None
        with self._cv:
            locked_jobs = self._lock_all_jobs_locked()
            try:
                snapshots = [job.to_dict() for job in locked_jobs]
                current = self._scope_from_snapshots(snapshots, self.history)
                parsed = self._parse_clear_expect(expect)
                if parsed is None:
                    return {"removed": 0, "retainedSaving": current["retainedSaving"],
                            "historyCleared": 0, "historySave": None,
                            "invalidExpect": True, "scope": current}
                if not self._scope_matches(current, parsed):
                    return {"removed": 0, "retainedSaving": current["retainedSaving"],
                            "historyCleared": 0, "historySave": None,
                            "scopeChanged": True, "scope": current}
                removable = set(current["jobIds"])
                if self._life.state.releases or any(job.id in removable for job in self._tickets):
                    return dict(removed=0, retainedSaving=current['retainedSaving'],
                                historyCleared=0, historySave=None, pendingCommit=True, scope=current)
                history_cleared = len(self.history)
                if history_cleared:
                    try:
                        self._life.clear(self._life.state)
                    except Refused:
                        self._history_save_state = 'failed'
                        raise
                    self._history_save_state = 'saved'
                    history_save = dict(scope='snapshot', state='saved', saved=True)
                for jid in list(self.order):
                    job = self.jobs.get(jid)
                    if job is not None and jid in removable and job.prepare_removal():
                        job._cleared = True
                        self.jobs.pop(jid, None)
                        self.order.remove(jid)
                        removed += 1
                retained = current["retainedSaving"]
            finally:
                self._unlock_all_jobs(locked_jobs)
        return {
            "removed": removed,
            "retainedSaving": retained,
            "historyCleared": history_cleared,
            "historySave": history_save,
        }

    # ------------------------------------------------------------------ worker
    def _job_failure(self, exc: Exception) -> dict:
        """Turn any task exception into structured, user-readable fields."""
        if isinstance(exc, eng.EngineError):
            message = str(exc) or "任务失败，未能确定具体原因。"
            code = getattr(exc, "code", "") or ""
            if not code:
                code = _classify_message(message)
            recovery = (getattr(exc, "recovery", "") or ""
                        or util.recovery_for(code))
            return {"error": message, "errorCode": code,
                    "errorRecovery": recovery,
                    "errorDetail": getattr(exc, "detail", "") or "",
                    "errorTarget": getattr(exc, "target", "") or ""}
        if isinstance(exc, OSError):
            info = util.os_error_info(exc)
            friendly = util.friendly_error(exc)
            if friendly:
                message = friendly
            else:
                message = info["message"]
            return {"error": message, "errorCode": info["code"],
                    "errorRecovery": info["recovery"],
                    "errorDetail": (f'errno={exc.errno}; ' if exc.errno is not None else '') + info["detail"],
                    "errorTarget": info["target"]}
        message = str(exc) or "任务失败，未能确定具体原因。"
        code = _classify_message(message)
        detail = ""
        if not _has_cjk(message):
            detail = f"{type(exc).__name__}: {message}"[:300]
            message = "任务失败，未能确定具体原因。"
            code = "task_failed"
        return {"error": message, "errorCode": code,
                "errorRecovery": util.recovery_for(code),
                "errorDetail": detail, "errorTarget": ""}

    def _cancelled_fields(self) -> dict:
        return {"error": "已取消", "errorCode": "cancelled",
                "errorRecovery": util.recovery_for("cancelled"),
                "errorDetail": "", "errorTarget": ""}

    def start_workers(self):
        with self._cv:
            self.require_open()
            if self._workers:
                return
            for i in range(2):
                worker = threading.Thread(target=self._loop, name=f'arca-worker-{i}', daemon=True)
                worker.start()
                self._workers.append(worker)

    def _claim_space(self, job):
        if job._space is None:
            return
        root, expected, estimate = job._space
        # Do not hold the lifecycle condition across volume I/O. Count each
        # active writer's entire estimate, even if partly consumed. Conservative
        # per-manager accounting only: this is not an OS quota or a write limit.
        with self._space_lock:
            if util.directory_identity(root) != expected:
                raise _engine_error(util.dest_changed_error(root, 'replaced'))
            try:
                from .capacity import available
                free = available(root)
            except OSError as exc:
                raise eng.EngineError('无法核对磁盘剩余空间，未开始写入', code='space_unknown',
                                      target=root, recovery='请检查目标磁盘是否可用，或更换保存位置。') from exc
            other = sum(n for dev, n in self._space_claims.values() if dev == expected[0])
            if free < other + estimate:
                raise eng.EngineError('磁盘空间不足，无法同时容纳当前任务和其他写入预算。',
                                      code='no_space', target=root, recovery=util.recovery_for('no_space'))
            self._space_claims[job.id] = expected[0], estimate

    def _dispatch_allowed_locked(self):
        if self._closing or self.held or self._life.frozen:
            return False
        if self._dispatch_store is not None:
            try:
                self._dispatch_store.verify_source()
            except Frozen:
                self.held = self._closing = True
                self._cv.notify_all()
                return False
        return True

    def _loop(self):
        while True:
            with self._cv:
                while True:
                    if self._closing:
                        return
                    jid = self._next_locked()
                    if jid is not None:
                        break
                    self._cv.wait()
                # Refuse a stale queued task before removing its durable ticket.
                if not self._dispatch_allowed_locked():
                    return
                self._q.remove(jid)
                job = self.jobs[jid]
                bucket = self._buckets[jid]
                if job.cancel.is_set():
                    job.update(status="cancelled", phase="已取消",
                               finished=time.time(), **self._cancelled_fields())
                    self._buckets.pop(jid)
                    self._targets.pop(jid, None)
                    self._record(job)
                    job.release_task()
                    self._cv.notify_all()
                    continue
                if job.heavy:
                    self._heavy_active = True
                self._busy.add(bucket)
                self._exclusive = self._requires_exclusive(job._task)
                job.update(status="running", started=time.time(), phase="准备中")
            procs.bind(jid)
            preserve_ticket = False
            try:
                self._claim_space(job)
                if job._space is not None:
                    # A capacity reservation gives no authority to write. After
                    # blocking volume I/O, transition to execution under the
                    # same gate as cancel/shutdown, or leave the intent intact.
                    with self._cv:
                        if not job.cancel.is_set() and not self._dispatch_allowed_locked():
                            preserve_ticket = True
                            job.update(status='error', phase='派发已停止', finished=time.time(),
                                       error='无法核实任务状态，未启动写入。请保留现场。',
                                       errorCode='recovery_hold')
                            return
                if job.cancel.is_set():
                    raise RuntimeError('已取消')
                job._task(job)  # noqa: SLF001
                if job._escrow is not None:
                    self._finish_generated(job)
                    continue
                # Commit success against cancel/shutdown while holding the same
                # lock, but never block the whole queue on a Keychain call.
                with self._cv:
                    if job.cancel.is_set() and not getattr(job, '_committed', False):
                        job.update(status="cancelled", phase="已取消",
                                finished=time.time(), **self._cancelled_fields())
                        continue
                    if job._save_password:
                        job._saving = True
                        job.update(phase="正在保存密码", item="")
                    else:
                        job.update(status="done", percent=100.0, phase="完成",
                                   finished=time.time(), eta=0, item="")
                        continue
                job.save_password()
                with self._cv:
                    job._saving = False
                    job.update(status="done", percent=100.0, phase="完成",
                               finished=time.time(), eta=0, item="")
            except Exception as exc:  # noqa: BLE001
                hints = getattr(job._task, 'stage_hints', None)
                if hints:
                    with self._cv:
                        if job._sealed and (self._life.frozen or json.loads(self._tickets[job].payload)['item']['mode']
                                            in ('install-pending', 'overwrite-install-pending')):
                            self._install_hold(job)
                            continue
                        if job._unpublished:
                            job.update(recoveryNote=_stage_note(hints))
                if getattr(job, '_committed', False):
                    job.update(status='done', percent=100, phase='已提交，结果登记异常', finished=time.time())
                elif hints and isinstance(exc, archtxn.RecoveryHold):
                    if job.cancel.is_set():
                        job.update(status='cancelled', phase='已取消', finished=time.time(), **self._cancelled_fields())
                    else:
                        job.update(status='error', phase='归档提交前中断', finished=time.time(),
                                   error='本次归档未发布，请保留现场。', errorCode='recovery_hold')
                elif isinstance(exc, archtxn.RecoveryHold):
                    job.update(status='error', phase='覆盖待核实', finished=time.time(),
                               error=str(exc), errorCode='recovery_hold')
                elif job.cancel.is_set():
                    job.update(status="cancelled", phase="已取消",
                               finished=time.time(), **self._cancelled_fields())
                else:
                    job.update(status="error", phase="失败",
                               finished=time.time(), **self._job_failure(exc))
            finally:
                try:
                    if not preserve_ticket:
                        self._record(job)
                finally:
                    procs.unbind()
                    procs.forget(jid)
                    if job._space is not None:
                        with self._space_lock:
                            self._space_claims.pop(jid, None)
                    with self._cv:
                        if self._requires_exclusive(job._task):
                            self._exclusive = False
                        job.release_task()
                        if job.heavy:
                            self._heavy_active = False
                        self._busy.remove(bucket)
                        self._buckets.pop(jid, None)
                        self._targets.pop(jid, None)
                        self._cv.notify_all()



# ------------------------------------------------------------------ task makers
def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _stage_note(names):
    return ('任务中断，本次归档未发布。请在目标目录核对以下预定位置（可能不存在、内容不完整或已被替换）。'
            '请勿据此直接使用或删除文件：\n' + '\n'.join(names))


def _interrupted_note(mode: str) -> str:
    """One plain sentence per ownership case; never claims more than we know."""
    if mode == 'overwrite-queued':
        return '覆盖在准备前中断，未执行；如需继续请重新确认。'
    if mode == "merge":
        return ("上次任务在应用退出时中断：合并目标里可能留下本次新增的未完成文件，"
                "产物可能不完整；既有文件没有被主动删除，但被覆盖过的同名旧文件能否"
                "恢复不作保证。")
    if mode == "fresh":
        return ("上次任务在应用退出时中断：目标目录里的文件可能没写完或缺少条目"
                "（产物可能不完整），应用没有删除它们；确认不需要后可手动清理。")
    return ("上次任务在应用退出时中断：输出可能不完整，应用没有删除任何文件，"
            "请检查任务对应的输出位置。")


def _verify_encoded_inputs(opts, cancel):
    expected = opts.get('_inputManifest')
    if expected is None or util.scan_inputs(opts['inputs'], cancel=cancel).manifest != expected:
        raise eng.EngineError('输入已变化或无法完整读取，未提交归档')


def _require_output(opts, target):
    # The capability belongs to this process, not the persisted retry request.
    if '_outputLease' in opts and not opts['_outputLease'].permits(target):
        raise Refused('本次输出目录已变化，请重新选择')


def make_compress_task(mgr: JobManager, opts: dict):
    requested_opts = dict(opts, inputs=tuple(opts['inputs']))

    def task(job: Job):
        resolution = resources.resolve_threads(requested_opts.get("threads", 0))
        opts = dict(requested_opts)
        opts["threads"] = resolution["resolvedThreads"]
        job.update(result={**job.result, **resolution})
        inputs = opts['inputs']
        if not inputs:
            raise eng.EngineError("没有可压缩的文件")
        job.update(phase="正在扫描", item="", total=0, done=0, percent=0,
                   speed=0, eta=None)
        last_count = 0
        last_update = time.monotonic()

        def scanned(count, size):
            nonlocal last_count, last_update
            now = time.monotonic()
            if count - last_count >= 128 or now - last_update >= .2:
                job.update(item=f"已扫描 {count} 个文件 · 约 {util.human_size(size)}",
                           phase="正在扫描", total=0, percent=0)
                last_count, last_update = count, now

        scan = None
        try:
            scan = util.scan_inputs(inputs, on_progress=scanned, cancel=job.cancel)
            _, total = scan
        except OSError:
            total = 0
        finally:
            job.update(item="")
        if job.cancel.is_set():
            raise RuntimeError("已取消")
        observed = getattr(scan, 'manifest', None)
        if '_inputManifest' in opts and (observed is None or observed != opts['_inputManifest']):
            raise eng.EngineError('压缩输入不完整或已变化，请重新选择')
        opts['_inputManifest'] = observed
        job.update(total=total, done=0, percent=0, phase="正在压缩")
        base = os.path.commonpath([os.path.dirname(os.path.abspath(p)) for p in inputs]) \
            if len(inputs) > 1 else os.path.dirname(os.path.abspath(inputs[0]))
        if base == "/":
            base = os.path.expanduser("~")
        rel = [os.path.relpath(os.path.abspath(p), base) for p in inputs]
        cmd_opts = dict(opts)
        cmd_opts["relative"] = rel

        if opts.get('_txn') is None:
            from .private_output import Stage
            _require_output(opts, opts['output'])
            split = opts['format'] != 'tar.zst' and int(opts.get('splitBytes') or 0) > 0
            guard = mgr.output_guard()
            guard.reject(guard.archive(opts['output']))
            with mgr._cv:
                doc = json.loads(mgr._tickets[job].payload)
                if doc['item']['outputs'] != [opts['output'] + ('.parts' if split else '')]:
                    raise Refused('暂存目标与入队记录不符')
            stage = Stage(opts['output'], inputs, split, doc['stageHints'])
            try:
                with stage:
                    cmd_opts['output'] = stage.path
                    if opts['format'] == 'tar.zst':
                        return _compress_zstd(job, mgr, cmd_opts, inputs, base, total, stage)
                    return encode(job, opts, total, base, cmd_opts, stage)
            except Exception:
                job._unpublished = stage.created
                raise
        if opts['format'] == 'tar.zst':
            return _compress_zstd(job, mgr, opts, inputs, base, total, None)
        return encode(job, opts, total, base, cmd_opts, None)

    def encode(job, opts, total, base, cmd_opts, stage):
        cmd = mgr.engine.build_add_cmd(cmd_opts, base)

        def on_progress(percent, line, speed):
            if percent is None:
                if "Scan" in line:
                    job.update(phase="正在扫描")
                return
            if job.phase == "正在扫描":
                # The scan line only appears at the start; once a real percent
                # arrives the job is compressing again.
                job.update(phase="正在压缩")
            m = re.search(r"\d+\s+\+\s+(.+)$", line)
            job.progress(percent, m.group(1) if m else "", speed)

        code, log = mgr.engine.run(cmd, cwd=base, on_progress=on_progress,
                                   cancel=job.cancel, total_bytes=total)
        job.update(log=log[-4000:])
        if job.cancel.is_set():
            raise RuntimeError("已取消")
        if code == 1:
            # A readable archive may still omit an unreadable source.
            raise eng.EngineError('压缩存在警告，无法确认输入完整，未提交归档')
        if code != 0:
            info = eng.diagnose_error(
                log, code, format=opts["format"], operation="compress",
                has_password=bool(opts.get("password")))
            if not info.get("message"):
                info["message"] = "压缩失败"
            raise _engine_error(info)

        _verify_encoded_inputs(opts, job.cancel)
        if stage is not None:
            return _install_new(job, mgr, opts, total, stage, '')
        entry = mgr.engine.resolve(opts["output"])
        files = mgr.engine.parts(entry) or [entry]
        files = [f for f in files if os.path.exists(f)]
        if not _txn_commit(job, mgr, opts, total, files, ''):
            raise eng.EngineError('缺少覆盖事务')
    if requested_opts.get('_txn') is None:
        from .private_output import locations
        task.stage_hints = locations(requested_opts['format'] != 'tar.zst' and int(requested_opts.get('splitBytes') or 0) > 0)
    return task


def _install_new(job, mgr, opts, total, stage, warning):
    def seal():
        _require_output(opts, stage.target)
        mgr.seal_install(job, stage)
    files = stage.publish(seal, engine=mgr.engine,
                          opts=opts, cancel=job.cancel)
    _finish_compress(job, mgr, opts, total, files, files[0], warning)
    if stage.parity:
        job.update(outputs=files + stage.parity['made'], result={**job.result, 'par2':stage.parity})
    job._escrow = stage


def _compress_zstd(job: Job, mgr: JobManager, opts: dict, inputs: list[str],
                   base: str, total: int, stage):
    """tar + zstd, streamed; no password and no volumes by design."""
    job.update(phase="正在压缩（zstd）")
    seen = {"files": 0}

    def on_progress(pct, name, speed):
        job.progress(pct, name, speed)

    try:
        out = zst.compress(inputs, base, opts["output"], level=opts.get("level", 3),
                           exclude_meta=bool(opts.get("excludeMeta", True)),
                           threads=int(opts.get("threads") or 0),
                           on_progress=on_progress, cancel=job.cancel)
    except zst.ZstdError as exc:
        # External cancellation terminates the child first, so zstd commonly
        # reports SIGTERM (-15) instead of the cooperative "已取消" error.
        if job.cancel.is_set():
            raise RuntimeError("已取消")
        raise eng.EngineError(str(exc))
    seen["files"] = out.get("files", 0)
    if job.cancel.is_set():
        raise RuntimeError("已取消")
    entry = os.path.abspath(opts["output"])
    if not os.path.exists(entry):
        raise eng.EngineError("压缩没有生成文件")
    _verify_encoded_inputs(opts, job.cancel)
    job.update(log=f"zstd {mgr.engine.zstd_version}: {seen['files']} 个文件, "
                   f"{out.get('seconds', 0):.1f}s")
    if stage is not None:
        _install_new(job, mgr, opts, total, stage, '')
    elif not _txn_commit(job, mgr, opts, total, [entry], ""):
        raise eng.EngineError('缺少覆盖事务')
    job.update(result={**job.result, "zstd": mgr.engine.zstd_version,
                       "files": seen["files"]})


def _drop_index(mgr: JobManager, path: str) -> None:
    """Invalidate T5 snapshots for a path that was just written."""
    invalidate = getattr(mgr.engine, "invalidate_index", None)
    if invalidate is None:
        return
    try:
        invalidate(path)
    except OSError:
        pass


def _finish_compress(job: Job, mgr: JobManager, opts: dict, total: int,
                     files: list[str], entry: str, warning: str):
    """Record the installed archive. Never run PAR2 in the public directory."""
    # T5：归档刚落盘，任何指向这个路径的旧快照都不能再被读到。
    _drop_index(mgr, entry)
    size = sum(os.path.getsize(f) for f in files)
    job.update(outputs=files, destPath=os.path.dirname(entry),
               result={**job.result,
                   "archive": entry, "parts": len(files), "size": size,
                   "sizeText": util.human_size(size), "total": total,
                   "ratio": round(total / size, 2) if size else 0,
                   "warning": warning,
               })
    job.update(sizeText=util.human_size(size))
    if job.total and job.percent < 99:
        job.progress(100)


def _txn_commit(job: Job, mgr: JobManager, opts: dict, total: int,
                files: list[str], warning: str) -> bool:
    """T06：覆盖压缩先回读校验，再以同卷 rename 把 staging 换成正式名。"""
    txn = opts.get("_txn")
    if txn is None:
        return False
    if not files:
        raise eng.EngineError("压缩没有生成文件")
    archtxn._hit('encoder-returned')
    job.update(phase="正在校验新归档")
    txn.verified = {p: archtxn.identity(p) for p in files}
    archtxn.verify(mgr.engine, files, opts.get('password') or '', opts.get('format') or '')
    if job.cancel.is_set():
        raise RuntimeError("已取消")
    job.update(phase="正在替换旧归档")
    _require_output(opts, txn.target)
    committed = archtxn.commit(
        txn, mgr.engine, files, cancel=job.cancel,
        publish_plan=lambda plan: mgr._advance(job, 'staging', 'switching', plan=plan),
        seal=lambda: mgr.seal_overwrite(job))
    job._committed = True
    mgr._advance(job, 'cleanup-pending', 'installed')
    _finish_compress(job, mgr, opts, total, committed["files"],
                      committed['files'][0], warning)
    extra = {'preservedOriginals': 'vault-' + txn.id} if txn.old else {}
    if committed.get("par2"):
        extra["par2"] = committed["par2"]
        made = committed["par2"].get("made") or []
        if made:
            job.update(outputs=committed["files"] + made)
    if committed.get("par2Error"):
        extra["par2Error"] = committed["par2Error"]
    if extra:
        job.update(result={**job.result, **extra})
    return True


def _has_cjk(text: str) -> bool:
    return any("\u4e00" <= ch <= "\u9fff" for ch in text or "")


def _classify_message(message: str) -> str:
    """Best-effort code for legacy plain-string EngineErrors (no attrs)."""
    msg = message or ""
    if msg.startswith("文件不存在"):
        return "path_missing"
    if "归档包含" in msg or "不安全路径" in msg:
        return "unsafe_archive"
    if "未找到" in msg and ("7-Zip" in msg or "zstd" in msg or "par2" in msg):
        return "engine_missing"
    if "密码" in msg:
        return "password"
    if "空间不足" in msg or "配额" in msg:
        return "no_space"
    if "只读" in msg:
        return "read_only"
    if "权限" in msg:
        return "permission"
    if "已取消" in msg:
        return "cancelled"
    return "task_failed"


def _engine_error(info: dict) -> eng.EngineError:
    code = info.get("code") or "task_failed"
    return eng.EngineError(
        info.get("message") or "任务失败，未能确定具体原因。",
        code=code,
        recovery=info.get("recovery") or util.recovery_for(code),
        detail=info.get("detail") or "",
        target=info.get("target") or "",
    )


def make_extract_task(mgr: JobManager, opts: dict):
    def task(job: Job):
        entry = mgr.engine.resolve(opts["archive"])
        dest = opts["dest"]
        entries = opts.get("entries") or None
        role = opts.get("_role") or "target"
        planned = opts.get("_planned") or ""
        explicit = bool(opts.get("_role") or opts.get("_planned"))
        root = dest if role == "root" else (
            opts.get("_destRoot")
            or os.path.dirname(dest.rstrip(os.sep)) or dest)
        # Re-check the destination type right before writing: the enqueue-time
        # precheck is not enough if the path changed while the job was queued.
        kind = util.path_kind(dest)
        if explicit and role == "target":
            root_kind = util.path_kind(root)
            if root_kind == "file":
                raise _engine_error(util.dest_type_error(root, "root"))
            if root_kind == "missing":
                raise _engine_error(util.dest_changed_error(root, "root_missing"))
        if role == "root":
            if kind == "file":
                raise _engine_error(util.dest_type_error(dest, "root"))
            if kind == "missing":
                if explicit:
                    raise _engine_error(util.dest_changed_error(dest, "root_missing"))
                fresh = True
                mode = "fresh"
            else:
                fresh = False
                mode = "merge"
        else:
            if kind == "file":
                raise _engine_error(util.dest_type_error(dest, "root"))
            if planned == "fresh":
                if kind == "dir":
                    raise _engine_error(util.dest_changed_error(dest, "target_appeared"))
                fresh = True
                mode = "fresh"
            elif planned in ('merge', 'pending'):
                if kind == "missing":
                    raise _engine_error(util.dest_changed_error(dest, "target_missing"))
                fresh = False
                mode = "merge"
            else:
                # Direct job submission without a server precheck conclusion:
                # keep the historical rule (existing folder => merge).
                fresh = kind != "dir"
                mode = "fresh" if fresh else "merge"
        job.update(mode=mode)
        # Record ownership semantics before any write: after a crash the next
        # launch can say whether existing files were supposed to be preserved.
        mgr.journal_update(job, mode=mode)
        identities = dict(opts.get('_directories', {}))
        if planned == 'pending':
            # Same dispatch bucket: predecessor retirement happens before
            # dispatch. A cancelled/failed/forgotten owner grants no rights.
            first = opts.get('_predecessor')
            if (first is None or first._recorded_dir is None or first.destPath != dest
                    or first.status != 'done' or first.cancel.is_set()):
                raise _engine_error(util.dest_changed_error(dest, 'replaced'))
            identities[dest] = first._recorded_dir

        def check_directories():
            _require_output(opts, dest)
            for path, expected in identities.items():
                try:
                    actual = util.directory_identity(path)
                except (NotADirectoryError, FileNotFoundError):
                    actual = None
                if actual != expected:
                    raise _engine_error(util.dest_changed_error(path, 'replaced'))

        check_directories()
        exchange = opts.get('_exchange')
        if exchange is not None:
            exchange.verify()
            guard = mgr.output_guard()
            guard.reject(guard.exchange(exchange))
        from .extract_stage import ExtractStage
        selected_parent = identities.get(root) if role == 'target' else None
        selected_root = identities.get(root) if role == 'root' else None
        stage = ExtractStage(dest, fresh, selected_parent=selected_parent, selected_root=selected_root)
        output = str(stage.path)

        def extract():
            if zst.is_zstd(entry):
                if entries:
                    # Server validates this before submitting; keep a defensive
                    # error so a direct job submission can never silently fall
                    # back to extracting the whole archive.
                    raise eng.EngineError("该格式不支持只解压选中项")
                return _extract_zstd(job, mgr, entry, dest, opts, output)

            # A Windows-made ZIP stores GBK names without the UTF-8 flag; 7-Zip
            # turns them into private-use characters.  Decode the directory
            # ourselves in that one case (see zipfix for the guards).
            # Match the listing even if an unencrypted ZIP has a password hint.
            # plan() declines archives containing any encrypted member.
            try:
                plan = zipfix.plan(entry)
            except OSError:
                plan = None
            if plan:
                return _extract_zipfix(job, entry, dest, opts, plan, output, entries)

            mgr.engine.precheck_extract(entry, opts.get("password") or "",
                                        saved=bool(opts.get("_pwSaved")))
            cmd = mgr.engine.build_extract_cmd({**opts, "archive": entry, "dest": output})
            total = int(opts.get("totalBytes") or 0)
            job.update(total=total, phase="正在解压")

            def on_progress(percent, line, speed):
                if percent is None:
                    return
                m = re.search(r"-\s+(.+)$", line)
                job.progress(percent, m.group(1) if m else "", speed)

            # On failure the engine has reaped its child. Do not publish the stage.
            code, log = mgr.engine.run(cmd, cwd=None, on_progress=on_progress,
                                       cancel=job.cancel, total_bytes=total)
            job.update(log=log[-4000:])
            if job.cancel.is_set():
                raise RuntimeError("已取消")
            if code == 1 and exchange is not None:
                raise eng.EngineError('解压有警告，未替换原文件')
            if code not in (0, 1):
                info = eng.diagnose_error(log, code, dest=dest, operation="extract")
                if not info.get("message"):
                    info["message"] = "解压失败"
                elif info.get("message") == "操作失败":
                    # Genuinely unknown failure: say so, instead of a bare
                    # generic label, and keep the raw engine tail as detail.
                    info["message"] = "任务失败，未能确定具体原因。"
                    info["code"] = "task_failed"
                    info["recovery"] = util.recovery_for("task_failed")
                    raw = (log or "").strip()
                    info["detail"] = raw[-400:] if raw else ""
                raise _engine_error(info)
            job.update(outputs=[dest], destPath=dest, srcPath=entry,
                       result={"dest": dest, "files": 0,
                               **({"partial": len(entries)} if entries else {}),
                               "warning": eng.describe_error(log, code) if code == 1 else ""},
                       sizeText=util.human_size(total))
            job.progress(100)

        # Never sweep the visible tree. Preserve uncertain stages for review.
        try:
            extract()
        except Exception:
            stage.discard_unpublished()
            raise

        def seal(record=None):
            check_directories()
            if job.cancel.is_set():
                raise RuntimeError('已取消')
            if exchange is None:
                mgr.seal_extract(job)
            else:
                mgr.seal_extract(job, record)

        if exchange is None:
            with mgr._publication:
                written, skipped = stage.publish(opts.get('overwrite') or 'rename', seal, guard=mgr.output_guard())
        else:
            from . import merge_exchange
            try:
                written, skipped = merge_exchange.publish(stage, exchange, seal, lambda: mgr.confirm_exchange(job))
                job._committed = True
            except archtxn.RecoveryHold:
                with mgr._cv:
                    mgr.held = True
                    mgr._cv.notify_all()
                raise
        if fresh:
            job._created_dir = stage.published_directory
        result = dict(job.result, files=written)
        if exchange is not None:
            result['preservedOriginals'] = stage.preserved
        if skipped:
            result['skipped'] = result.get('skipped', 0) + skipped
        job.update(result=result)

    task.creates_directory = opts.get('_planned') == 'fresh' and opts.get('_role') == 'target'
    task.exchange = opts.get('_exchange') is not None
    return task


def _extract_zipfix(job: Job, entry: str, dest: str, opts: dict,
                    plan: dict, output: str, entries=None):
    only = None
    total = plan.get("bytes") or 0
    if entries:
        only = {str(name).rstrip("/") for name in entries}

        def selected(name):
            norm = name.rstrip("/")
            return any(norm == sel or norm.startswith(sel + "/") for sel in only)

        total = sum(e["size"] for e in plan["entries"]
                    if not e["isDir"] and selected(e["path"])) or 0
    job.update(total=total, phase="正在解压")

    def on_progress(pct, name):
        job.progress(pct, name)

    try:
        out = zipfix.extract(entry, output, plan["names"],
                             overwrite=opts.get("overwrite") or "rename",
                             on_progress=on_progress, cancel=job.cancel,
                             only=only)
    except zipfix.ZipFixError as exc:
        if str(exc) == "已取消":
            raise RuntimeError("已取消")
        raise eng.EngineError(str(exc))
    if job.cancel.is_set():
        raise RuntimeError("已取消")
    job.update(outputs=[dest], destPath=dest, srcPath=entry,
               result={"dest": dest, "files": out["files"],
                       "bytes": out["bytes"],
                       "skipped": out.get("skipped", 0),
                       **({"partial": len(entries)} if entries else {}),
                       "renamed": plan.get("fixed"),
                       "encoding": plan.get("encoding")},
               sizeText=util.human_size(out["bytes"] or job.total))
    job.progress(100)


def make_test_task(mgr: JobManager, archive: str, password: str = ""):
    def task(job: Job):
        entry = mgr.engine.resolve(archive)
        total = os.path.getsize(entry) if os.path.exists(entry) else 0
        job.update(total=total, phase="正在校验")
        if zst.is_zstd(entry):
            return _test_zstd(job, mgr, entry, total)
        cmd = mgr.engine.build_test_cmd(entry, password)

        def on_progress(percent, line, speed):
            if percent is None:
                return
            job.progress(percent, "", speed)

        code, log = mgr.engine.run(cmd, on_progress=on_progress, cancel=job.cancel,
                                   total_bytes=total)
        job.update(log=log[-4000:], srcPath=entry)
        if job.cancel.is_set():
            raise RuntimeError("已取消")
        if code != 0:
            info = eng.diagnose_error(log, code, operation="test")
            if not info.get("message"):
                info["message"] = "校验未通过"
            raise _engine_error(info)
        job.update(result={"ok": True, "detail": "所有文件完好"},
                   phase="校验通过")
    return task


def _extract_zstd(job: Job, mgr: JobManager, entry: str, dest: str, opts: dict, output: str):
    total = int(opts.get("totalBytes") or 0)
    job.update(total=total, phase="正在解压（zstd）")

    def on_progress(pct, name, speed):
        job.progress(pct, name, speed)

    try:
        out = zst.extract(entry, output, overwrite=opts.get("overwrite") or "rename",
                          on_progress=on_progress, cancel=job.cancel)
    except zst.ZstdError as exc:
        if str(exc) == "已取消":
            raise RuntimeError("已取消")
        raise eng.EngineError(str(exc))
    if job.cancel.is_set():
        raise RuntimeError("已取消")
    job.update(outputs=[dest], destPath=dest, srcPath=entry,
               result={"dest": dest, "files": out.get("files", 0),
                       "bytes": out.get("bytes", 0),
                       "skipped": out.get("skipped", 0),
                       "zstd": mgr.engine.zstd_version},
               sizeText=util.human_size(out.get("bytes", 0) or total))
    job.progress(100)


def _test_zstd(job: Job, mgr: JobManager, entry: str, total: int):
    binary = mgr.engine.zstd
    if not binary:
        raise eng.EngineError("未找到 zstd 程序")
    import subprocess
    p = subprocess.run([binary, "-t", entry], stdin=subprocess.DEVNULL,
                       stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=3600)
    log = p.stdout.decode("utf-8", "replace")
    job.update(log=log[-4000:], srcPath=entry)
    if p.returncode != 0:
        raise eng.EngineError("校验未通过：文件已损坏")
    job.update(result={"ok": True, "detail": "zstd 数据校验通过"}, phase="校验通过")
    job.progress(100)


def make_par2_task(mgr: JobManager, archive: str, action: str = "verify"):
    """Verify or repair the recovery records that sit next to `archive`."""
    def task(job: Job):
        binary = mgr.engine.par2
        if not binary:
            raise eng.EngineError("未找到 par2 程序，无法使用恢复记录")
        files = par2_mod.recovery_files(archive)
        index = next((f for f in files if ".vol" not in os.path.basename(f)), None)
        if not index:
            raise eng.EngineError("这个压缩包没有恢复记录")
        job.update(phase="正在校验恢复记录", srcPath=archive)
        if action == "repair":
            # PAR2 controls its own set of write targets. A single archive
            # path is not sufficient evidence of independence.
            from . import custody
            with mgr._cv:
                if not mgr._exclusive:
                    raise Refused('修复任务未独占调度，不能原地修复')
                reason = custody.repair_block(mgr._life.state)
                if reason is not None:
                    raise Refused(reason)
            res = par2_mod.repair(binary, index,
                                  on_progress=lambda p, m: job.progress(None, m),
                                  cancel=job.cancel)
            if job.cancel.is_set():
                raise RuntimeError("已取消")
            job.update(log=res["log"])
            if not res["ok"]:
                raise eng.EngineError(_par2_reason(res["log"]) or "修复未能完成")
            job.update(result={"ok": True, "repaired": True}, phase="修复完成")
        else:
            res = par2_mod.verify(binary, index,
                                  on_progress=lambda p, m: job.progress(None, m),
                                  cancel=job.cancel)
            if job.cancel.is_set():
                raise RuntimeError("已取消")
            job.update(log=res["log"])
            job.update(result={"ok": res["ok"], "damaged": res["damaged"],
                               "missing": res["missing"],
                               "damagedCount": res["damagedCount"],
                               "missingCount": res["missingCount"],
                               "repairable": res["repairable"],
                               "recoveryFiles": len(files)},
                       phase="校验通过" if res["ok"] else "发现损坏")
            if not res["ok"] and not res["repairable"]:
                raise eng.EngineError(_par2_reason(res["log"]) or "文件已损坏且无法修复")
        job.progress(100)
    task.repair = action == 'repair'
    return task


def _par2_reason(log: str) -> str:
    low = (log or "").lower()
    if "repair is not possible" in low:
        return "损坏超出恢复记录的修复能力"
    if "missing" in low:
        return "缺少文件，且恢复记录不足"
    return ""
