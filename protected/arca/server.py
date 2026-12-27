"""Local HTTP API + static hosting for the Arca window."""
from __future__ import annotations

import json
import mimetypes
import os
import posixpath
import re
import shutil
import sys
import socketserver
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import hashlib, secrets
from . import archtxn
from .output_family import public_names
from . import engine as eng
from . import components
from . import integration
from . import par2 as par2_mod
from . import appupdate
from . import stats as stats_mod
from . import updates
from . import jobs as jobs_mod
from . import util
from . import keyring
from .settings import credential_policy, ProtectionUnavailable

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".woff2": "font/woff2",
}

FORMATS = [
    {"id": "7z", "label": "7Z", "ext": ".7z", "create": True,
     "hint": "通常体积最小，适合长期保存 · 可加密文件名",
     "encrypt": True, "split": True, "method": True, "solid": True},
    {"id": "zip", "label": "ZIP", "ext": ".zip", "create": True,
     "hint": "兼容性最好，适合发给别人",
     "encrypt": True, "split": True, "method": False, "solid": False},
    {"id": "tar.zst", "label": "ZST", "ext": ".tar.zst", "create": True,
     "hint": "适合大文件与高速压缩 · 不支持密码与分卷",
     "encrypt": False, "split": False, "method": False, "solid": False},
    {"id": "rar", "label": "RAR", "ext": ".rar", "create": False,
     "hint": "可解压 · 创建需配置 WinRAR",
     "encrypt": True, "split": True, "method": False, "solid": False},
]

EXT_BY_FORMAT = {f["id"]: f["ext"] for f in FORMATS}


def _ext_for(fmt: str) -> str:
    return EXT_BY_FORMAT.get(fmt, ".7z")


from .job_session import Session, exit_action


class _ConfirmationRefused(jobs_mod.Refused):
    """A pre-dispatch refusal, never an uncertain commit."""


class AppContext:
    @property
    def manager(self):
        return self.session.current()

    def request_exit(self, *, retry=False):
        report = self.session.shutdown(10.0 if self.headless else 8.0, retry=retry)
        return exit_action(report), report

    def __init__(self, engine, settings, web_dir, *, folder, initial=None, offline=None,
                 before_session=None):
        self.engine = engine
        self.offline = offline
        self.settings = settings
        self.web_dir = web_dir
        self.saved_passwords = keyring.SavedPasswords()
        self.token = util.app_support_dir() and _token()
        self.window = None
        self.bridge = None
        self.headless = False
        # T05: the running page reports real readiness (bridge/DOM/meta/engine)
        # once; the server thread waits for it asynchronously before letting the
        # updater delete the old bundle.
        self.ui_ready = threading.Event()
        self.ui_ready_lock = threading.Lock()
        self.ui_ready_checks: dict[str, bool] = {}
        # Prefill only: never retain credentials, consent or overwrite grants.
        self.requests = {}
        self.inspect_cache: dict[str, dict] = {}
        self.inspect_lock = threading.RLock()
        self.installer = None          # updates.Installer while one is running
        self.component_jobs: dict[str, object] = {}
        self.app_updater = appupdate.Updater(settings) if offline is None else None
        # Requests that arrive from outside the window (Finder service, "open
        # with", double click) wait here until the page is ready to take them.
        self.inbox: list[dict] = []
        self.inbox_lock = threading.Lock()
        # Everything ever handed over, for diagnostics (--probe-service).
        self.delivered: list[dict] = []
        archtxn.recover_pending(engine)
        if before_session is not None:
            before_session()
        self.session = Session(folder, initial, engine=engine, settings=settings)


def push_inbox(ctx, action: str, paths) -> dict | None:
    """Hand a Finder selection to the UI; returns the queued item."""
    item = integration.make_item(action, paths)
    if item is None:
        return None
    with ctx.inbox_lock:
        # The same selection can arrive twice (Apple event + argv when the app
        # is cold-started); keep it once.
        for old in ctx.inbox:
            if (old["action"] == item["action"] and old["paths"] == item["paths"]
                    and item["at"] - old["at"] < 5):
                return old
        ctx.inbox.append(item)
        ctx.delivered.append(item)
        if len(ctx.delivered) > 50:
            del ctx.delivered[:-50]
    return item


def _token() -> str:
    import secrets
    return secrets.token_urlsafe(24)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    ctx: AppContext = None  # set by App

    def log_message(self, *args):  # silence
        pass

    # ------------------------------------------------------------------ helpers
    def _send(self, code: int, body: bytes, ctype: str = "application/json; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code: int = 200):
        sensitive = getattr(self, '_secrets', ())
        if sensitive:
            obj = _wire_response(obj, sensitive)
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"))

    def _retry_plan(self, jid: str):
        """只读返回一份可预填的重试计划：不创建任务、不消费原请求。"""
        if not jid:
            return self._json({"ok": False, "error": "缺少任务 id"})
        ctx = self.ctx

        def reject(message):
            return self._json({"ok": False, "error": message})

        doc = ctx.manager.retry_document(jid)
        offline = getattr(ctx, 'offline', None)
        doc_present = doc is not None
        if not doc_present and ctx.manager.get(jid) is None:
            return reject('重试记录已失效')
        p_meta = None
        plan = p_error = None
        if doc_present:
            if not isinstance(doc, dict) or not isinstance(doc.get("request"), dict):
                return reject("重试记录已损坏，没有可用的重试信息，无法安全重开")
            if "id" in doc:
                doc_id = doc.get("id")
                if not isinstance(doc_id, str):
                    return reject("持久重试记录身份字段类型无效，无法安全重开")
                if not doc_id.strip():
                    return reject("持久重试记录身份字段无效，无法安全重开")
                if doc_id != jid:
                    return reject("重试记录与当前任务不一致，无法安全重开")
            raw_kind_val = doc.get("kind", "")
            if raw_kind_val is None:
                raw_kind_val = ""
            if not isinstance(raw_kind_val, str):
                return reject("持久重试记录类型字段类型无效，无法安全重开")
            raw_kind = raw_kind_val
            req_doc = doc["request"]
            if offline is not None and not offline.permits_plan(raw_kind, req_doc):
                return self._err('原任务已超出离线范围，请重新选择', 403)
            p_path = ""
            p_path_missing = False
            if raw_kind in ("extract", "test"):
                if "path" not in req_doc or req_doc.get("path") is None:
                    p_path_missing = True
                elif not isinstance(req_doc.get("path"), str):
                    return reject("持久重试记录路径字段类型无效，无法安全重开")
                else:
                    p_path = req_doc["path"]
                    if not p_path:
                        p_path_missing = True
                if raw_kind == "extract":
                    for field in ("destDir", "overwrite"):
                        if (field in req_doc and req_doc.get(field) is not None
                                and not isinstance(req_doc[field], str)):
                            return reject("持久重试记录请求字段类型无效，无法安全重开")
                    if ("autoFolder" in req_doc and req_doc.get("autoFolder") is not None
                            and not isinstance(req_doc["autoFolder"], bool)):
                        return reject("持久重试记录请求字段类型无效，无法安全重开")
            elif raw_kind == "compress":
                inputs = req_doc.get("inputs")
                if inputs is not None and not isinstance(inputs, (list, tuple)):
                    return reject("持久重试记录请求字段类型无效，无法安全重开")
                for field in ("destDir", "name", "format"):
                    if (field in req_doc and req_doc.get(field) is not None
                            and not isinstance(req_doc[field], str)):
                        return reject("持久重试记录请求字段类型无效，无法安全重开")
            p_entries_present = bool(raw_kind == "extract"
                                     and "entries" in req_doc)
            p_meta = {
                "kind": raw_kind,
                "path": p_path,
                "path_missing": p_path_missing,
                "entries_present": p_entries_present,
            }
            try:
                plan, p_error = jobs_mod.retry_plan(ctx.engine, req_doc, raw_kind)
            except Exception:
                return reject("持久重试记录请求无法解析，无法安全重开")
            if plan is not None:
                plan["request"]["passwordRequired"] = bool(doc.get("passwordRequired"))

        # ---- current-session record: validate and capture raw scope evidence
        # BEFORE safe_request filtering / plan generation as well.
        requests = getattr(ctx, "requests", None) or {}
        record = requests.get(jid)
        memory_present = record is not None
        memory_damaged = False
        memory_field_error = None
        m_meta = None
        mplan = m_error = None
        if memory_present:
            if not (isinstance(record, dict) and isinstance(record.get("body"), dict)):
                memory_damaged = True
            else:
                raw_record_path = record.get("path")
                if not isinstance(raw_record_path, str):
                    memory_field_error = "会话重试记录类型字段无效，无法安全重开"
                else:
                    endpoint = raw_record_path.rsplit("/", 1)[-1]
                    kind = {"compress": "compress", "extract": "extract",
                            "test": "test"}.get(endpoint, "")
                    if not kind:
                        memory_field_error = "会话重试记录类型无法识别，无法安全重开"
                    else:
                        body = record["body"]
                        m_path = ""
                        m_path_missing = False
                        field_error = None
                        if kind in ("extract", "test"):
                            if "path" in body and body.get("path") is not None:
                                if not isinstance(body["path"], str):
                                    field_error = "会话重试记录路径字段类型无效，无法安全重开"
                                else:
                                    m_path = body["path"]
                                    if not m_path:
                                        m_path_missing = True
                            else:
                                m_path_missing = True
                        if field_error:
                            memory_field_error = field_error
                        else:
                            req = jobs_mod.safe_request(kind, body)
                            if offline is not None and not offline.permits_plan(kind, req):
                                return self._err('会话任务已超出离线范围，请重新选择', 403)
                            raw_entries = (kind == "extract" and "entries" in body)
                            lost_scope = raw_entries and "entries" not in req
                            if lost_scope:
                                req = dict(req)
                                req["entries"] = None
                            try:
                                mplan, m_error = jobs_mod.retry_plan(
                                    ctx.engine, req, kind)
                            except Exception:
                                memory_field_error = "会话重试记录请求无法解析，无法安全重开"
                                mplan, m_error = None, memory_field_error
                            if mplan is not None:
                                mplan["request"]["passwordRequired"] = bool(
                                    record.get('passwordRequired') or body.get('password'))
                            if not memory_field_error:
                                m_meta = {
                                    "kind": kind,
                                    "path": m_path,
                                    "path_missing": m_path_missing,
                                    "entries_present": raw_entries,
                                    "lost_scope": bool(lost_scope),
                                }

        if memory_present and memory_damaged:
            return reject("会话重试记录已损坏，无法安全重开")
        if memory_present and memory_field_error:
            return reject(memory_field_error)

        if p_meta is not None and m_meta is not None:
            if p_meta["kind"] != m_meta["kind"]:
                return reject("重试记录类型冲突，无法安全重开")
            if p_meta["kind"] in ("extract", "test"):
                if p_meta["path_missing"] or m_meta["path_missing"]:
                    return reject("重试记录请求已损坏，无法安全重开")
                if p_meta["path"] != m_meta["path"]:
                    return reject("重试记录与当前任务不一致，无法安全重开")
            if (plan is None and p_meta["kind"] == "extract"
                    and p_meta["entries_present"]):
                return reject("持久重试记录表明原任务为部分解压但计划不可用，无法安全重开")
            if plan is not None:
                if mplan is None:
                    return reject("重试记录来源冲突，无法安全重开")
                if p_meta["kind"] == "extract":
                    p_invalid = plan.get("scopeInvalid")
                    m_invalid = mplan.get("scopeInvalid")
                    if type(p_invalid) is not bool or type(m_invalid) is not bool:
                        return reject("重试范围记录无效，无法安全重开")
                    if p_invalid is False and m_invalid is True:
                        m_issue = mplan.get("scopeIssue")
                        if m_issue not in ("partial-entries-dropped",
                                           "partial-entries-corrupt"):
                            m_issue = "partial-entries-corrupt"
                        plan["scopeInvalid"] = True
                        plan["scopeIssue"] = m_issue
                        for warning in mplan.get("warnings") or []:
                            if (isinstance(warning, str)
                                    and warning not in plan["warnings"]):
                                plan["warnings"].append(warning)
            else:
                if mplan is not None:
                    plan, p_error = mplan, None
                else:
                    plan = None
                    p_error = m_error or p_error
        elif p_meta is None and memory_present:
            # Confirmed-missing persisted document only: pure session path.
            if mplan is not None:
                plan = mplan
            else:
                plan = None
                p_error = m_error or p_error

        if plan is None:
            return reject(p_error or "该任务没有可用的重试信息")
        return self._json({"ok": True, "plan": plan})

    def _password(self, body, entry):
        password = body.get("password") or ""
        if not isinstance(password, str):
            raise eng.EngineError("密码格式无效")
        if body.get('remember', False) is not False:
            raise eng.EngineError('受保护工作区不保存密码')
        self._secrets = [password] if password else []
        return password, False

    def _defer_password(self, body, entry):
        return None

    def _err(self, message: str, code: int = 400):
        self._json({"ok": False, "error": message}, code)

    def _extract_fail(self, info: dict, code: int | None = None):
        """Reply with a structured extraction failure the page can act on.

        The legacy ``error`` string stays the main user-facing message; the
        extra fields are additive so existing clients keep working.
        """
        if code is None:
            code = 409 if info.get("code") in (
                "dest_type", "dest_changed", "exists", "type_conflict") else 400
        payload = {"ok": False, "error": info.get("message") or "操作失败"}
        for key in ("code", "recovery", "target", "detail", "dest", "suggestion"):
            if info.get(key):
                payload[key] = info[key]
        try:
            return self._json(payload, code)
        except TypeError:
            # Older test harnesses replace ``_json`` with a one-argument hook
            # (mirroring how they replaced ``_err``); keep that shape working.
            return self._json(payload)

    def _busy(self, action: str):
        """Refuse an update while a job is writing files.

        Replacing the bundle (or the engines it spawns) under a running job
        kills the worker mid-write and leaves a half-written archive behind.
        """
        manager = getattr(self.ctx, "manager", None)
        active = manager.active_count() if manager is not None else 0
        if active:
            self._err(f"还有 {active} 个任务正在进行，完成后才能{action}", 409)
            return True
        return False

    def _body(self) -> dict:
        try:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b"{}"
            data = json.loads(raw.decode("utf-8") or "{}")
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _authed(self) -> bool:
        token = self.headers.get("X-Arca-Token") or ""
        return token == self.ctx.token

    # --------------------------------------------------------------------- http
    def handle_one_request(self):
        # A persistent HTTP connection can carry different jobs and passwords.
        self._secrets = []
        try:
            return super().handle_one_request()
        finally:
            self._secrets = []

    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path.startswith("/api/"):
            if not self._authed():
                return self._err("unauthorized", 401)
            return self._api_get(path, urllib.parse.parse_qs(parsed.query))
        return self._static(path)

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if not parsed.path.startswith("/api/"):
            return self._err("not found", 404)
        if not self._authed():
            return self._err("unauthorized", 401)
        return self._api_post(parsed.path, self._body())

    # ------------------------------------------------------------------- static
    def _static(self, path: str):
        if path in ("/", ""):
            path = "/index.html"
        rel = posixpath.normpath(urllib.parse.unquote(path)).lstrip("/")
        if rel.startswith(".."):
            return self._err("bad path", 403)
        full = os.path.join(self.ctx.web_dir, rel)
        if not os.path.isfile(full):
            full = os.path.join(self.ctx.web_dir, "index.html")
            if not os.path.isfile(full):
                return self._err("missing ui", 500)
        try:
            with open(full, "rb") as fh:
                data = fh.read()
        except OSError:
            return self._err("read error", 500)
        ext = os.path.splitext(full)[1].lower()
        ctype = MIME.get(ext) or mimetypes.guess_type(full)[0] or "application/octet-stream"
        self._send(200, data, ctype)

    # ---------------------------------------------------------------------- api
    def _state_error(self, exc):
        if isinstance(exc, _ConfirmationRefused):
            return self._json(dict(ok=False, code='commit_refused', error=str(exc)), 409)
        frozen = isinstance(exc, jobs_mod.Frozen)
        return self._json(dict(ok=False, code='queue_frozen' if frozen else 'commit_refused',
                               error='任务队列已暂停，请先核对任务状态，勿重复提交' if frozen else
                               '本次任务变更未提交，请刷新后核对'), 409)

    def _api_get(self, path: str, query: dict):
        try:
            with self.ctx.session.operation():
                return self._get_snapshot(path, query)
        except ProtectionUnavailable as exc:
            return self._err(str(exc), 409)
        except jobs_mod.Refused as exc:
            return self._state_error(exc)

    def _get_snapshot(self, path, query):
        ctx = self.ctx
        offline = getattr(ctx, 'offline', None)
        if offline is not None and path not in offline.get_routes:
            return self._err('离线应用不提供此功能', 403)
        if path == '/api/history/retention':
            return self._json(dict(ok=True, retention=ctx.manager.retention()))
        if path == '/api/jobs/review':
            values = query.get('start', ['0'])
            if (len(values) != 1 or not isinstance(values[0], str) or len(values[0]) > 12
                    or not values[0].isascii() or not values[0].isdigit()):
                return self._json(dict(ok=False, error='无效的起始位置'), 400)
            return self._json(ctx.manager.review_page(int(values[0])))
        if path == "/api/meta":
            home = os.path.expanduser("~")
            engine_info = ctx.engine.info()
            formats = []
            for f in FORMATS:
                item = dict(f)
                if f["id"] == "rar":
                    item["create"] = bool(engine_info["rarEncode"])
                    # 配好 WinRAR 后，静态的「创建需配置」就不再属实了。
                    if item["create"]:
                        item["hint"] = "老牌专有格式 · 老解压工具也能开"
                if f["id"] == "tar.zst" and not engine_info["zstdPath"]:
                    item["create"] = False
                    item["hint"] = "需要 zstd 组件（设置 → 组件）"
                formats.append(item)
            return self._json({
                "ok": True,
                "app": util.APP_NAME,
                "version": util.APP_VERSION,
                "engine": engine_info,
                "formats": formats,
                "splitPresets": eng.SPLIT_PRESETS,
                "levelSteps": list(eng.LEVEL_STEPS),
                "methods": [{"id": k, "label": v} for k, v in eng.METHOD_LABELS.items()],
                "par2": {"available": bool(engine_info["par2Path"]),
                         "version": engine_info["par2Version"],
                         "percents": list(par2_mod.REDUNDANCY)},
                "components": components.summary(ctx.engine) if offline is None else offline.inventory(ctx.engine),
                **({"legacyCopy": offline.copy_summary} if offline is not None else {}),
                **({'sessionOutput': str(ctx._private_output.path)} if offline is not None
                   and offline.scope.output is not None else {}),
                "home": home,
                "desktop": os.path.join(home, "Desktop"),
                "downloads": os.path.join(home, "Downloads"),
                "settings": ctx.settings.all(),
                "history": ctx.manager.history_snapshot(20),
            })
        if path == "/api/jobs":
            if hasattr(ctx.manager, "jobs_snapshot"):
                snapshot = ctx.manager.jobs_snapshot()
            else:
                # Minimal fallback for old test doubles; the real manager always
                # returns jobs/clearScope from one locked snapshot.
                snapshot = {"jobs": ctx.manager.list(),
                            "active": ctx.manager.active_count()}
                if hasattr(ctx.manager, "clear_scope"):
                    snapshot["clearScope"] = ctx.manager.clear_scope()
            return self._json({"ok": True, **snapshot})
        if path == "/api/settings":
            return self._json({"ok": True, "settings": ctx.settings.all(),
                                   "savedPasswords": ctx.saved_passwords.summary()})
        if path == "/api/history":
            return self._json({"ok": True, "history": ctx.manager.history_snapshot()})
        if path == "/api/appupdate":
            return self._json({"ok": True, "update": ctx.app_updater.check(force=bool(query.get("refresh")))})
        if path == "/api/engine/update":
            return self._engine_update(query)
        if path == "/api/components":
            return self._json({"ok": True,
                               "components": components.summary(ctx.engine),
                               "installs": self._component_states()})
        if path == "/api/components/check":
            cid = (query.get("id") or [""])[0]
            return self._component_check(cid, bool(query.get("refresh")))
        if path == "/api/integration":
            st = integration.status()
            st["quickActions"] = integration.quick_actions_installed()
            return self._json(st)
        if path == "/api/inbox":
            with ctx.inbox_lock:
                items = list(ctx.inbox)
                ctx.inbox.clear()
            return self._json({"ok": True, "items": items})
        return self._err("unknown endpoint", 404)

    def _api_post(self, path: str, body: dict):
        try:
            with self.ctx.session.operation():
                offline = getattr(self.ctx, 'offline', None)
                if offline is not None and not offline.permits(path, body):
                    return self._err('超出离线应用范围', 403)
                if path == '/api/compress/preview':
                    if body.get('overwrite') is not True or 'approval' in body:
                        return self._err('预览参数错误', 400)
                    path = '/api/compress'
                if path in ('/api/compress', '/api/extract', '/api/test', '/api/jobs/retry',
                            '/api/par2/verify', '/api/par2/repair'):
                    with self.ctx.manager.preparing():
                        return self._dispatch_post(path, body)
                return self._dispatch_post(path, body)
        except jobs_mod.Refused as exc:
            return self._state_error(exc)

    def _dispatch_post(self, path, body):
        ctx = self.ctx
        self._secrets = [body["password"]] if isinstance(body.get("password"), str) and body["password"] else []
        try:
            if path in ('/api/compress', '/api/extract', '/api/test', '/api/jobs/retry'):
                ctx.manager.require_open()
            if path == "/api/ui-ready":
                return self._ui_ready(body)
            if path == "/api/inspect":
                return self._inspect(body)
            if path == "/api/verify-password":
                return self._verify_password(body)
            if path == "/api/entries":
                return self._entries(body)
            if path == "/api/compress":
                claim = self._claim_preview() if body.get('overwrite') is True or 'approval' in body else None
                return self._compress(body, claim=claim)
            if path == "/api/extract":
                return self._extract(body)
            if path == "/api/test":
                return self._test(body)
            if path == "/api/preflight":
                return self._preflight(body)
            if path == "/api/jobs/retry-plan":
                jid = body.get('id')
                return self._retry_plan(jid if type(jid) is str else '')
            if path == "/api/jobs/retry":
                return self._err('请先预填重开，重新确认目标、范围和密码后提交', 409)
            if path == "/api/settings":
                return self._err('受保护工作区设置为只读', 403)
            if path == "/api/appupdate/apply":
                if self._busy("更新"):
                    return
                return self._json({"ok": True, "install": ctx.app_updater.apply(body.get("version"))})
            if path == "/api/appupdate/dismiss":
                ctx.app_updater.dismiss(body.get("version"))
                return self._json({"ok": True})
            if path == "/api/appupdate/recovery":
                if self._busy("更新恢复"):
                    return
                return self._json({"ok": True,
                                   "recovery": ctx.app_updater.resolve_recovery(body.get("action"))})
            if path == "/api/appupdate/restart":
                if self._busy("重启"):
                    return
                return self._json(ctx.app_updater.relaunch())
            if path == "/api/engine/update/apply":
                return self._engine_apply(body)
            if path == "/api/engine/update/snooze":
                version = str(body.get("version") or "")
                hours = float(body.get("hours") or 24)
                until = int(time.time() + hours * 3600)
                ctx.settings.patch({"engineSnoozeVersion": version,
                                    "engineSnoozeUntil": until})
                return self._json({"ok": True, "until": until})
            if path == "/api/engine/update/skip":
                version = str(body.get("version") or "")
                ctx.settings.patch({"engineSkipVersion": version})
                return self._json({"ok": True, "skipped": version})
            if path == "/api/engine/reset":
                return self._engine_reset()
            if path == "/api/components/apply":
                return self._component_apply(body)
            if path == "/api/components/reset":
                return self._component_reset(body)
            if path == "/api/par2/verify":
                return self._par2_action(body, "verify")
            if path == "/api/par2/repair":
                return self._par2_action(body, "repair")
            if path == "/api/inbox":
                # Also reachable over HTTP so the queue can be fed in tests and
                # by anything that cannot touch the process directly.
                item = push_inbox(ctx, str(body.get("action") or "auto"),
                                  body.get("paths") or [])
                return self._json({"ok": item is not None, "item": item})
            if path == "/api/integration/default":
                return self._integration_default(body)
            if path == "/api/integration/register":
                return self._json({"ok": integration.register_bundle()})
            if path == "/api/integration/services":
                return self._json({"ok": integration.open_services_prefs()})
            if path == "/api/integration/quickactions":
                return self._json(integration.install_quick_actions())
            if path == "/api/job/cancel":
                ok = ctx.manager.cancel(body.get("id", ""))
                return self._json({"ok": ok})
            if path == "/api/job/remove":
                jid = body.get("id") if isinstance(body, dict) else None
                if not isinstance(jid, str) or not jid or not ctx.manager.remove(jid):
                    return self._json({"ok": False, "error": "任务不存在或当前无法移除，请刷新列表"})
                return self._json({"ok": True})
            if path == '/api/history/retention':
                if type(body) is not dict:
                    return self._err('缺少历史保留范围', 400)
                return self._json(dict(ok=True, retention=ctx.manager.retention(body)))
            if path == '/api/jobs/delivery':
                return self._json(ctx.manager.delivery(body))
            if path == '/api/jobs/review/ack':
                if not ctx.manager.acknowledge(body):
                    return self._json(dict(ok=False, code='stale_review',
                                           error='确认无效或任务已变化，请重新查看'), 409)
                return self._json(dict(ok=True, acknowledged=True))
            if path == "/api/jobs/clear":
                if not isinstance(body, dict) or "expect" not in body:
                    return self._json({
                        "ok": False, "code": "invalid_expect",
                        "error": "清理范围缺失或无效，请重新确认清理范围",
                    }, 400)
                result = ctx.manager.clear_finished(expect=body.get("expect"))
                if result.get('pendingCommit'):
                    return self._json(dict(ok=False, code='pending_commit',
                                           error='任务结果尚未确认，未清理，请刷新后核对'), 409)
                if result.get("invalidExpect"):
                    return self._json({
                        "ok": False, "code": "invalid_expect",
                        "error": "清理范围缺失或无效，请重新确认清理范围",
                    }, 400)
                if result.get("scopeChanged"):
                    return self._json({
                        "ok": False, "code": "scope_changed",
                        "error": "任务列表已变化，请重新确认清理范围",
                        "scope": result.get("scope"),
                    }, 200)
                return self._json({"ok": True, **result})
            if path == "/api/reveal":
                util.reveal_in_finder(body.get("path") or "")
                return self._json({"ok": True})
            if path == "/api/stat":
                p = body.get("path") or ""
                if os.path.exists(p):
                    is_dir = os.path.isdir(p)
                    if is_dir:
                        _, size = util.scan_inputs([p])
                    else:
                        size = os.stat(p).st_size
                    return self._json({"ok": True, "path": p, "size": size,
                                       "isDir": is_dir})
                return self._json({"ok": False, "error": "not found"})
        except jobs_mod.Refused as exc:
            return self._state_error(exc)
        except ProtectionUnavailable as exc:
            return self._err(str(exc), 409)
        except eng.EngineError as exc:
            return self._err(str(exc))
        except appupdate.UpdateError as exc:
            # User-facing wording already: no class prefix, and a client error
            # rather than a 500 (stale check, unverified digest, missing update).
            return self._err(str(exc), 400)
        except ValueError as exc:
            # Repo format / version parsing: the message is the explanation.
            return self._err(str(exc) or "请求参数无效", 400)
        except Exception as exc:  # noqa: BLE001
            if isinstance(exc, OSError):
                info = util.os_error_info(exc)
                return self._extract_fail(info, 500)
            detail = f"{exc.__class__.__name__}: {exc}"[:400]
            return self._extract_fail({
                "code": "task_failed",
                "message": util.friendly_error(exc) or "操作失败：无法完成请求，请稍后重试。",
                "recovery": util.recovery_for("task_failed"),
                "detail": detail,
            }, 500)
        return self._err("unknown endpoint", 404)

    # ------------------------------------------------------------------ actions
    # ------------------------------------------------------------- engine update
    def _engine_update(self, query: dict):
        ctx = self.ctx
        force = bool(query.get("refresh"))
        info = updates.check(ctx.engine, force=force)
        skip = ctx.settings.get("engineSkipVersion") or ""
        info["skipped"] = bool(skip) and skip == info.get("latest")
        info["skippedVersion"] = skip
        info["checkOnLaunch"] = bool(ctx.settings.get("checkEngineUpdates", True))
        snooze_ver = ctx.settings.get("engineSnoozeVersion") or ""
        snooze_until = ctx.settings.get("engineSnoozeUntil") or 0
        info["snoozed"] = bool(
            info.get("latest") and snooze_ver == info.get("latest")
            and float(snooze_until) > time.time())
        info["snoozeUntil"] = snooze_until
        inst = ctx.installer
        info["install"] = inst.snapshot() if inst is not None else None
        return self._json({"ok": True, "update": info,
                           "engine": ctx.engine.info()})

    def _engine_apply(self, body: dict):
        """Start the download the user just confirmed.

        The URL is never taken from the request: it is re-read from the cached
        check, so a crafted call cannot point the updater at another host.
        """
        ctx = self.ctx
        if self._busy("更新引擎"):
            return
        wanted = str(body.get("version") or "")
        info = updates.check(ctx.engine, force=False)
        if not info.get("ok"):
            return self._err(info.get("error") or "检查更新失败")
        if not info.get("available"):
            return self._err("当前已是最新版本")
        if wanted and updates.parse_version(wanted) != updates.parse_version(info["latest"]):
            return self._err("版本已在检查后变化，请重新检查更新")
        inst = ctx.installer
        if inst is not None and inst.snapshot()["phase"] in (
                "download", "unpack", "verify", "install"):
            return self._json({"ok": True, "install": inst.snapshot()})
        ctx.installer = updates.make_installer(
            ctx.engine, info.get("urls") or info["url"], info["latest"])
        state = ctx.installer.start()
        return self._json({"ok": True, "install": state, "engine": ctx.engine.info()})

    def _engine_reset(self):
        ctx = self.ctx
        updates.forget()
        try:
            fresh = eng.Engine(ctx.settings.get("rarPath") or None)
        except eng.EngineError as exc:
            return self._err(str(exc))
        ctx.engine.zz = fresh.zz
        ctx.engine.version = fresh.version
        ctx.engine.source = fresh.source
        ctx.installer = None
        return self._json({"ok": True, "engine": ctx.engine.info()})

    # -------------------------------------------------------------- components
    def _component_states(self) -> dict:
        return {cid: job.snapshot() for cid, job in self.ctx.component_jobs.items()}

    def _component_check(self, cid: str, refresh: bool = False):
        ctx = self.ctx
        if not cid:
            return self._json({"ok": True, "components": components.summary(ctx.engine),
                               "installs": self._component_states()})
        info = components.check(cid, ctx.engine, force=refresh)
        job = ctx.component_jobs.get(cid)
        if job is not None:
            snap = job.snapshot()
            info["install"] = snap
            if snap["phase"] == "done":
                # A freshly built binary only becomes visible after the paths
                # are resolved again.
                ctx.engine.refresh_helpers()
        return self._json({"ok": True, "update": info,
                           "components": components.summary(ctx.engine)})

    def _ui_ready(self, body: dict):
        """页面自检上报（T05）：bridge/DOM/meta/引擎自检全部为真才算就绪。"""
        ctx = self.ctx
        names = ("bridge", "dom", "meta", "engine")
        checks = {name: bool(body.get(name)) for name in names}
        offline = getattr(ctx, 'offline', None)
        if offline is not None and body.get('copyNotice') != offline.copy_summary['receiptId']:
            return self._err('未能核对旧版快照提示', 409)
        ready = all(checks.values())
        with ctx.ui_ready_lock:
            ctx.ui_ready_checks = checks
        if ready:
            ctx.ui_ready.set()
        return self._json({"ok": True, "ready": ready,
                           "headless": bool(getattr(ctx, "headless", False))})

    def _component_apply(self, body: dict):
        """Start the build/download the user confirmed in the dialog."""
        ctx = self.ctx
        if self._busy("替换组件"):
            return
        cid = str(body.get("id") or "")
        wanted = str(body.get("version") or "")
        info = components.check(cid, ctx.engine, force=False)
        if not info.get("ok"):
            return self._err(info.get("error") or "检查更新失败")
        if not info.get("available"):
            return self._err("当前已是最新版本")
        if wanted and updates.parse_version(wanted) != updates.parse_version(info["latest"]):
            return self._err("版本已在检查后变化，请重新检查")
        job = ctx.component_jobs.get(cid)
        if job is not None and job.snapshot()["phase"] in (
                "download", "unpack", "build", "verify", "install"):
            return self._json({"ok": True, "install": job.snapshot()})
        job = components.make_installer(cid, info["latest"], engine=ctx.engine)
        ctx.component_jobs[cid] = job
        state = job.start()
        return self._json({"ok": True, "install": state,
                           "components": components.summary(ctx.engine)})

    def _component_reset(self, body: dict):
        ctx = self.ctx
        cid = str(body.get("id") or "")
        if cid not in components.REGISTRY:
            return self._err("未知组件")
        if cid == "7zz":
            return self._engine_reset()
        components.reset(cid)
        ctx.component_jobs.pop(cid, None)
        ctx.engine.refresh_helpers()
        return self._json({"ok": True, "components": components.summary(ctx.engine),
                           "engine": ctx.engine.info()})

    def _par2_action(self, body: dict, action: str):
        entry = self.ctx.engine.resolve(body.get("path") or "")
        if not entry or not os.path.exists(entry):
            return self._err("文件不存在")
        files = par2_mod.recovery_files(entry)
        if not files:
            return self._err("没有找到这个压缩包的恢复记录（.par2）")
        if action == 'repair':
            reason = self.ctx.manager.repair_block()
            if reason is not None:
                return self._err(reason, 409)
        label = ("校验恢复记录 " if action == "verify" else "修复 ") + os.path.basename(entry)
        job = jobs_mod.Job("par2", label, srcPath=entry, format="PAR2",
                           subtitle=f"{len(files)} 个恢复文件")
        self.ctx.manager.submit(job, self.ctx.manager.task('par2', entry, action))
        return self._json({"ok": True, "job": job.to_dict()})

    def _integration_default(self, body: dict):
        """Hand the archive types to Arca (or back to the system)."""
        mode = str(body.get("mode") or ("on" if body.get("on", True) else "reset"))
        dry = bool(body.get("dry"))
        if mode not in ("on", "reset"):
            return self._err("未知模式")
        res = integration.set_default(mode == "on", dry=dry)
        if not res.get("ok"):
            return self._err(res.get("error") or "无法修改默认打开方式")
        return self._json(res)

    def _invalidate_index(self, path):
        """T5：写这个路径之前（或显式刷新时）丢掉它的快照。"""
        invalidate = getattr(self.ctx.engine, "invalidate_index", None)
        if invalidate is None:
            return
        try:
            invalidate(path)
        except OSError:
            pass

    def _entries(self, body):
        """全量条目（T5）。

        前端物化、/api/extract 的选择裁剪与字节统计、任务内预检共用同一份
        不可变快照：同一密码上下文里已经列举过就不再跑 7zz。
        """
        path = (body.get("path") or "").strip()
        if not path:
            return self._err("缺少文件路径")
        entry = self.ctx.engine.resolve(path)
        if not os.path.exists(entry):
            return self._err("文件不存在")
        password, saved = self._password(body, entry)
        try:
            entries = self.ctx.engine.list_entries(entry, password, saved=saved)
        except eng.EngineError as exc:
            return self._err(str(exc))
        # 几十万行时 redact() 的整树递归太贵：只对名字做同样的替换，再直接序列化。
        secrets = [s for s in getattr(self, "_secrets", ()) if s]
        if secrets:
            entries = [dict(item, path=keyring.redact(item['path'], secrets)) for item in entries]
        payload = json.dumps({"ok": True, "entries": entries,
                              "savedPasswordUsed": saved},
                             ensure_ascii=False).encode("utf-8")
        return self._send(200, payload)

    def _inspect(self, body):
        path = (body.get("path") or "").strip()
        if not path:
            return self._err("缺少文件路径")
        password, saved = self._password(body, self.ctx.engine.resolve(path))
        info = self._inspect_archive(path, password, saved=saved,
                                     refresh=bool(body.get("refresh")))
        info["savedPasswordUsed"] = saved
        # Recovery records live next to the archive, so the UI cannot guess them:
        # a single stat of the directory is cheaper than a separate request.
        info["par2Files"] = len(par2_mod.recovery_files(info["path"]))
        return self._json({"ok": True, "info": info})

    @staticmethod
    def _archive_stat(path):
        try:
            info = os.stat(path)
            return info.st_mtime_ns, info.st_size
        except OSError:
            return None

    def _verify_password(self, body):
        """Confirm a typed password actually decrypts archive data.

        ``/api/inspect`` only proves the header could be read: data-only
        encrypted archives (7z without -mhe, encrypted ZIP/RAR) list with any
        password, so the verify button must test one encrypted member before
        it may claim “密码正确”.
        """
        path = (body.get("path") or "").strip()
        if not path:
            return self._err("请选择压缩包")
        entry = self.ctx.engine.resolve(path)
        if not os.path.exists(entry):
            return self._err("文件不存在")
        password, saved = self._password(body, entry)
        if not password:
            return self._err("请输入密码")
        try:
            info = self._inspect_archive(entry, password, saved=saved)
            if info.get("needsPassword") and not (info.get("entries") or []):
                return self._err("密码不正确，或该文件已损坏")
            enc = [e["path"] for e in info.get("entries", [])
                   if e.get("encrypted") and not e.get("isDir")]
            if enc and not self.ctx.engine.check_password(entry, password, enc[0]):
                return self._err("密码不正确，或该文件已损坏")
        except eng.EngineError as exc:
            return self._err(str(exc))
        return self._json({"ok": True})

    def _inspect_archive(self, path, password, saved=False, refresh=False):
        with self.ctx.inspect_lock:
            return self._inspect_archive_locked(path, password, saved, refresh)

    def _inspect_archive_locked(self, path, password, saved=False, refresh=False):
        entry = self.ctx.engine.resolve(path)
        before = self._archive_stat(entry)
        self.ctx.inspect_cache.pop(entry, None)
        if refresh:
            # T5 失效条件：显式刷新必须丢掉旧快照，否则等于把上次列举再发一遍。
            self._invalidate_index(entry)
        info = self.ctx.engine.inspect(path, password, saved=saved)
        if before is not None and info["path"] == entry and before == self._archive_stat(entry):
            self.ctx.inspect_cache[entry] = {
                "uncompressed": info["uncompressed"], "size": info["size"],
                "type": info["type"], "label": info["label"],
                "needsPassword": info.get("needsPassword", False),
                "stat": before, "ts": time.time(),
            }
            while len(self.ctx.inspect_cache) > 64:
                self.ctx.inspect_cache.pop(next(iter(self.ctx.inspect_cache)))
        return info

    def _preflight(self, body):
        dest = body.get("destDir") or ""
        inputs = body.get('inputs', [])
        if type(inputs) is not list or not all(type(p) is str and p and '\0' not in p for p in inputs):
            return self._err('压缩输入清单无效', 400)
        name = _archive_name(body, inputs)
        if name is None:
            return self._err('归档名无效，请使用可显示的字符重新命名', 400)
        fmt = body.get("format") or "7z"
        if not dest or not os.path.isdir(dest):
            return self._err("保存位置无效")
        target = os.path.join(dest, _archive_leaf(name, fmt))
        with self.ctx.manager.locked():
            if fmt in ('zip','7z','rar') and int(body.get('splitBytes') or 0) > 0:
                suggestion = self._volume_target(target) + '.parts'
                target += '.parts'
                exists = suggestion != target
            else:
                exists = self._target_exists(target, archive=True)
                suggestion = self._unique_target(target, archive=True)
        return self._json({"ok": True, "target": target, "exists": exists,
                           "suggestion": suggestion})

    def _submit_reserved(self, job, task, reserved):
        self.ctx.manager.submit_reserved(job, task, reserved)

    def _target_exists(self, path, archive=False):
        return (self.ctx.manager.reserved(os.path.realpath(path))
                or os.path.exists(path)
                or os.path.lexists(path)
                or bool(archive and self.ctx.engine.parts(self.ctx.engine.resolve(path)))
                # 恢复记录档（.par2 索引与 .vol 数据档）挂在目标名下：归档本体
                # 不在而 sidecar 在时复用该名字，会让新档与旧恢复记录纠缠。
                or bool(archive and public_names(path)))

    def _volume_target(self, path):
        root, ext = os.path.splitext(path)
        candidate, index = path, 2
        while self._target_exists(candidate, archive=True) or self._target_exists(candidate + '.parts'):
            candidate = f'{root} {index}{ext}'
            index += 1
        return candidate

    def _unique_target(self, path, archive=False):
        # ".tar.zst" 是一个整体扩展名：唯一化序号必须插在它前面，
        # 而不是 splitext 的 ".zst" 边界（否则产出 "x.tar 2.zst"）。
        if path.lower().endswith(".tar.zst"):
            root, ext = path[:-8], path[-8:]
        else:
            root, ext = os.path.splitext(path)
        candidate, index = path, 2
        while self._target_exists(candidate, archive):
            candidate = f"{root} {index}{ext}"
            index += 1
        return candidate

    def _record_retry(self, jid, path, body, *, saved=False):
        # Best-effort bookkeeping: unit tests build fake contexts without it.
        requests = getattr(self.ctx, "requests", None)
        if requests is None:
            return
        kind = path.rsplit('/', 1)[-1]
        payload = jobs_mod.safe_request(kind, body)
        if kind == 'extract' and 'entries' in body and 'entries' not in payload:
            payload['entries'] = None  # never turn a partial request into a whole one
        requests[jid] = {"path": path, "body": payload,
                         'passwordRequired': bool(saved or body.get('password'))}
        while len(requests) > 60:
            requests.pop(next(iter(requests)), None)

    def _isolated_destination(self, target):
        from .profile import PrivateOutput
        output = getattr(self.ctx, '_private_output', None)
        return type(output) is PrivateOutput and output.permits(target)

    def _claim_preview(self, *, merge=False):
        # After authentication, scope and admission, before request-specific
        # I/O. A failed attempt must not leave the previous offer reusable.
        # Keep the claim local to this call, not on a keep-alive handler.
        with self.ctx.manager.locked():
            revision = object()
            if merge:
                prior = getattr(self.ctx, '_merge_preview', None)
                self.ctx._merge_preview = None
                self.ctx._merge_revision = revision
            else:
                prior = getattr(self.ctx, '_preview', None)
                self.ctx._preview = None
                self.ctx._revision = revision
            return revision, prior

    def _approve(self, target, body, *, scan=..., claim=None):
        revision, prior = claim if claim is not None else self._claim_preview()
        if 'approval' in body and type(body['approval']) is not str:
            raise ValueError
        token = body.pop('approval', None)
        percent = body.get('par2Percent', 0)
        if (not os.path.isabs(target) or type(percent) is not int or not 0 <= percent <= 50
                or (percent and os.path.basename(target).startswith('-'))):
            raise ValueError
        if not self._isolated_destination(target):
            raise ValueError('无法排除其他写入者，请另存。')
        manager = self.ctx.manager
        with manager.locked():
            if manager.reserved(os.path.realpath(target)):
                raise _ConfirmationRefused('目标正被任务占用，请先核对任务列表，完成后重新确认覆盖')
            if revision is not self.ctx._revision or (token is not None and (not prior or token != prior[0])):
                raise ValueError
        from . import custody
        pending = manager.pending_outputs()
        try:
            stamp = archtxn.inventory(target, parity=percent > 0)
        except archtxn.TxnError:
            # A protected .parts directory or sidecar can itself prevent
            # inventory. Explain the reservation without issuing a token.
            parent = os.lstat(os.path.dirname(target))
            blocked = custody.conflicts(pending, target, (parent.st_dev, parent.st_ino), {}, verified=True)
            if not blocked:
                raise
        else:
            blocked = custody.conflicts(pending, target, *stamp, verified=True)
        if blocked:
            return None, custody.warning(pending, blocked)
        if scan is ...:
            try:
                scan = util.scan_inputs([os.path.expanduser(p) for p in body['inputs']])
            except OSError:
                scan = None
        manifest = getattr(scan, 'manifest', None)
        if getattr(self.ctx, 'offline', None) is not None:
            if (not stamp[1] or manifest is None or any(not self.ctx.offline._fixture(p) for p in stamp[1])):
                raise ValueError('没有可核对的原归档或输入')
        # A lossy display cannot authorize a replacement. Refuse after consuming
        # any prior preview and before generating a new one, including split sets.
        if not _exact_display([target, *stamp[1]], body.get('password')):
            raise ValueError('无法完整显示覆盖范围')
        digest = hashlib.sha256(json.dumps(body, sort_keys=True, allow_nan=False).encode()).digest()
        with manager.locked():
            manager.require_open()
            if (manager.pending_outputs() is not pending or self.ctx._revision is not revision or not self._isolated_destination(target)
                    or manager.reserved(os.path.realpath(target))):
                raise ValueError
            if token is None:
                token = secrets.token_urlsafe(24)
                self.ctx._preview = (token, time.monotonic()+90, target, stamp, digest, manifest)
                return None, dict(ok=False, needsConfirmation=True, approval=token,
                                  target=target, members=list(stamp[1]))
            if time.monotonic() >= prior[1] or prior[2:5] != (target, stamp, digest):
                raise ValueError
            # Unknown sizes may queue, but a missing manifest is never allowed
            # to reach the encoder. A readable input must match its preview.
            if manifest is not None and prior[5] != manifest:
                raise ValueError
            return stamp, None

    def _compress(self, body, *, claim=None):
        overwrite = body.get('overwrite', False)
        if not isinstance(body.get('password', ''), str):
            return self._err('密码格式无效', 400)
        if type(overwrite) is not bool or (not overwrite and 'approval' in body):
            return self._err('覆盖参数错误', 400)
        fmt = body.get("format") or "7z"
        if fmt == "zip" and not (body.get("password") or "").isascii():
            return self._err(eng.ZIP_PASSWORD_HINT)
        # Direct callers may validate password syntax without a live session.
        # HTTP has already claimed the slot before any validation here.
        if overwrite and claim is None:
            claim = self._claim_preview()
        selected = body.get('inputs')
        if not isinstance(selected, list) or not all(isinstance(p, str) and p and '\0' not in p for p in selected):
            return self._err('压缩输入清单无效')
        inputs = [os.path.expanduser(p) for p in selected]
        missing = [p for p in inputs if not os.path.exists(p)]
        if missing:
            return self._err("文件不存在：" + os.path.basename(missing[0]))
        if not inputs:
            return self._err("请先添加要压缩的文件")
        if fmt not in eng.CREATE_FORMATS:
            return self._err("不支持的格式")
        if overwrite and fmt == 'rar':
            return self._err('RAR 不支持安全覆盖，请另存。', 409)
        if fmt == "rar" and not self.ctx.engine.rar:
            return self._err("创建 RAR 需要安装 WinRAR 命令行（rar）")
        if fmt == "tar.zst" and not self.ctx.engine.zstd:
            return self._err("创建 ZST 需要 zstd 组件（设置 → 组件）")
        dest_dir = body.get("destDir") or os.path.dirname(os.path.abspath(inputs[0]))
        if not os.path.isdir(dest_dir):
            return self._err("保存位置不存在")
        name = _archive_name(body, inputs)
        if name is None:
            return self._err('归档名无效，请使用可显示的字符重新命名', 400)
        target = os.path.join(dest_dir, _archive_leaf(name, fmt))
        par2_percent = int(body.get("par2Percent") or 0)
        if par2_percent and not self.ctx.engine.par2:
            return self._err("生成恢复记录需要 PAR2 组件（设置 → 组件）")
        scan = None
        try:
            scan = util.scan_inputs(inputs)
            _, need = scan
            parent_id = util.directory_identity(dest_dir)
            from .capacity import available
            free = available(dest_dir)
        except OSError:
            return self._err('无法核对输入或磁盘剩余空间，未创建任务')
        else:
            # T06：覆盖写不再先删旧集合。临时空间按“新集合 + 新 PAR2 +
            # 余量”检查；旧集合在切换前仍占磁盘（已体现在 free 中）。
            reserve = need + 64 * 1024 * 1024
            if not overwrite:
                # Budget for both copies even when APFS initially shares extents.
                reserve += need + 2 * ((need * max(0, min(50, par2_percent)) + 99) // 100)
            if overwrite:
                if par2_percent:
                    reserve += need + 2 * int(need * max(0, min(50, par2_percent)) / 100)
            if free < reserve:
                return self._err("磁盘剩余空间不足：还需要约 %s，可用 %s"
                                 % (util.human_size(reserve), util.human_size(free)))
        threads = int(body.get("threads") or 0)
        if threads < 0:
            return self._err("线程数不能为负数")
        opts = {
            "inputs": inputs,
            "_inputManifest": getattr(scan, 'manifest', None),
            "output": target,
            "format": fmt,
            "level": body.get("level", 3),
            "method": body.get("method", "auto"),
            "splitBytes": int(body.get("splitBytes") or 0),
            "password": body.get("password") or "",
            "encryptNames": bool(body.get("encryptNames", True)),
            "excludeMeta": bool(body.get("excludeMeta", True)),
            "solid": bool(body.get("solid", True)),
            "threads": threads,
            "par2Percent": max(0, min(50, par2_percent)),
            "par2Single": bool(body.get("par2Single")) and par2_percent > 0,
        }
        if fmt == "tar.zst":
            # zstd has no password support and cannot be split, so the options
            # simply do not apply -- say so once instead of silently ignoring.
            opts.update({"password": "", "encryptNames": False, "splitBytes": 0,
                         "method": "auto", "solid": False})
        pw = opts["password"]
        if pw and fmt == "zip" and opts["encryptNames"]:
            opts["encryptNames"] = False
        if overwrite:
            try:
                approval, preview = self._approve(target, body, scan=scan, claim=claim)
            except (ValueError, OSError, archtxn.TxnError):
                raise _ConfirmationRefused('目标或确认已变化，请先核对任务列表，再重新确认覆盖或另存') from None
            if preview:
                if 'pendingDeliveries' in preview:
                    return self._json(preview, 409)
                return self._json(preview)
        grouped = not overwrite and opts['splitBytes'] > 0
        if not overwrite:
            guard = self.ctx.manager.output_guard()
        with self.ctx.manager.locked():
            if not overwrite:
                target = self._volume_target(target) if grouped else self._unique_target(target, archive=True)
                blocked = guard.archive(target)
                if blocked:
                    return self._json(guard.warning(blocked),409)
            offline = getattr(self.ctx, 'offline', None)
            if offline is not None and offline._desk(body):
                opts['_outputLease'] = offline.scope.output
            planned = target + '.parts' if grouped else target
            reserved = os.path.realpath(planned)
            if self.ctx.manager.reserved(reserved):
                if overwrite:
                    raise _ConfirmationRefused('目标正被任务占用，请先核对任务列表，完成后重新确认覆盖')
                raise jobs_mod.Refused('target already reserved')
            opts["output"] = target
            label = "压缩 " + os.path.basename(planned)
            job = jobs_mod.Job("compress", label, subtitle=_join_inputs(inputs),
                               destPath=dest_dir, format=fmt.upper(), inputs=inputs,
                               space=(dest_dir, parent_id, reserve),
                               planned=planned, secrets=[pw],
                               heavy=jobs_mod.is_heavy_compress(opts),
                               request=jobs_mod.safe_request("compress", body))
            # T5：覆盖写会改掉这个路径，旧快照必须先失效。
            self._invalidate_index(target)
            prepared = (self.ctx.manager.overwrite_task(opts, target, approval) if overwrite
                        else self.ctx.manager.task('compress', opts))
            # Hand the job to the queue under the same lock that owns the
            # revision. Expiry is at dispatch, not at the start of preparation.
            if overwrite and (self.ctx._revision is not claim[0] or not self._isolated_destination(target)
                              or time.monotonic() >= claim[1][1]):
                raise _ConfirmationRefused('覆盖授权已失效，请先核对任务列表，再重新确认覆盖')
            self._submit_reserved(job, prepared, reserved)
            if not overwrite and job.request is not None:
                self._record_retry(job.id, "/api/compress", body)
        return self._json({"ok": True, "job": job.to_dict(), "target": planned,
                           "encrypted": bool(pw),
                           "par2": opts["par2Percent"],
                           "namesEncrypted": bool(pw and fmt != "zip" and opts["encryptNames"])})

    def _exchange_request(self, body, entry, claim):
        from . import merge_exchange
        manager = self.ctx.manager
        revision, previous = claim
        token = body.pop('mergeApproval', None)
        if (body.get('autoFolder', True) is not True or body.get('onExists') != 'merge'
                or body.get('overwrite') != 'overwrite' or 'entries' in body
                or not isinstance(body.get('destDir'),str) or not body['destDir']
                or (token is not None and (type(token) is not str or not previous or previous[0] != token))):
            raise ValueError('需要重新确认合并范围')
        dest = os.path.join(body['destDir'],_archive_stem(entry))
        output = getattr(self.ctx,'_private_output',None)
        password, saved = self._password(body,entry)
        plan = merge_exchange.preview(output,dest,entry,body,self.ctx.engine,password,saved)
        from . import custody
        pending = manager.pending_outputs()
        guard = custody.Guard(pending)
        blocked = guard.exchange(plan)
        if blocked:
            return None, guard.warning(blocked)
        members = sorted(map(str, plan.files))
        if not _exact_display([dest, *members], password):
            raise ValueError('无法完整显示合并范围')
        with manager.locked():
            manager.require_open()
            if (pending is not manager.pending_outputs() or revision is not self.ctx._merge_revision
                    or manager.reserved(os.path.realpath(dest))):
                raise ValueError('目标忙')
            if token is None:
                token = secrets.token_urlsafe(24)
                self.ctx._merge_preview = (token,time.monotonic()+90,plan)
                return None, dict(ok=False,code='confirm_merge',error='需要确认替换',dest=dest,
                                  members=members,mergeApproval=token)
            if time.monotonic() >= previous[1] or previous[2] != plan:
                raise ValueError('替换授权已失效')
            return (revision,plan,password,saved),None

    def _extract(self, body):
        # Consume every explicit token (including malformed attempts) before
        # resolving the source. Ordinary rename/skip cannot request a swap.
        explicit = 'mergeApproval' in body
        merge = body.get('onExists') == 'merge'
        required = explicit or (merge and getattr(self.ctx, 'offline', None) is not None)
        candidate = (merge and body.get('overwrite') == 'overwrite'
                     and body.get('autoFolder', True) is True)
        claim = self._claim_preview(merge=True) if required or candidate else None
        path = body.get("path") or ""
        if not path:
            return self._err("请选择压缩包")
        entry = self.ctx.engine.resolve(path)
        if not os.path.exists(entry):
            return self._err("文件不存在")
        # Legacy non-overwrite requests must not inherit an overwrite preference
        # or persist a boolean which retry-plan cannot interpret as a policy.
        if body.get('overwrite') is False:
            body = dict(body, overwrite='rename')
        elif 'overwrite' in body and body['overwrite'] not in ('rename', 'skip', 'overwrite', None, ''):
            return self._err('请重新选择同名文件处理方式')
        exchange = None
        if required or (candidate and os.path.isdir(os.path.join(
                body.get('destDir') or os.path.dirname(entry), _archive_stem(entry)))):
            try:
                if explicit and type(body['mergeApproval']) is not str:
                    raise ValueError
                exchange, proposal = self._exchange_request(body,entry,claim)
            except (ValueError, OSError, archtxn.RecoveryHold, eng.EngineError):
                raise _ConfirmationRefused('无法确认安全替换范围，请先核对任务列表，再重新确认合并或选择新目录') from None
            if proposal:
                return self._json(proposal,409)
        save_password = self._defer_password(body, entry)
        # Partial extraction: validate the selection before a job exists, so
        # bad input is a clean 400 instead of a job that fails after the UI
        # already navigated to the task page.  `entries` absent = whole archive
        # (the old behaviour); an empty list is NOT "whole archive".
        partial = "entries" in body
        entries = None
        if partial:
            entries, err = _validate_entries(body.get("entries"))
            if err:
                return self._err(err)
        password, saved = exchange[2:] if exchange else self._password(body, entry)
        with self.ctx.inspect_lock:
            cached = self.ctx.inspect_cache.pop(entry, None)
            current = self._archive_stat(entry)
            if (cached is not None and current is not None
                    and cached.get("stat") == current and not cached.get("needsPassword")):
                self.ctx.inspect_cache[entry] = cached
                info = cached
            else:
                info = self._inspect_archive_locked(entry, password, saved=saved)
        if partial:
            if (info.get("type") or "").lower() in ("zst", "tar.zst") or info.get("single"):
                return self._err("该格式不支持只解压选中项：zstd 是单流格式，只能整包解压")
            try:
                full = self.ctx.engine.list_entries(entry, password, saved=saved)
            except eng.EngineError as exc:
                return self._err(str(exc))
            if not full:
                # The cached inspect entry can be from a successful run with a
                # different password, so never trust info["needsPassword"] here:
                # an unlistable archive has no verifiable entries either way.
                return self._err("无法读取归档目录，无法校验所选条目（请先输入正确密码，或该压缩包为空）")
            if password and any('[REDACTED]' in name for name in entries):
                # A masked label can coincide with another real member. It is
                # never authority to select that member (or a whole subtree).
                return self._err('无法核对含脱敏标记的选择，请重新检查归档目录')
            # The API contract is "a selected directory means its whole
            # subtree"; drop descendants that are already covered by a selected
            # ancestor so redundant ancestor+descendant parameters are harmless.
            entries = _prune_covered_entries(entries, full)
            try:
                total = _selected_bytes(entries, full)
            except ValueError as exc:
                return self._err(str(exc))
        else:
            total = int(info.get("uncompressed") or 0)
        dest_root = body.get("destDir") or os.path.dirname(entry)
        root_kind = util.path_kind(dest_root)
        offline = getattr(self.ctx, 'offline', None)
        if offline is not None and root_kind != 'dir':
            return self._err('隔离目录已改变，请重新选择',409)
        if root_kind == "file":
            if body.get("onExists") == "rename":
                # "另建名称" at the root: use the suggested fresh sibling folder
                # as the destination root instead of touching the existing file.
                dest_root = self._unique_target(dest_root)
                root_kind = "missing"
            else:
                info = util.dest_type_error(dest_root, "root")
                info["dest"] = dest_root
                info["suggestion"] = self._unique_target(dest_root)
                return self._extract_fail(info)
        if root_kind == "missing":
            try:
                blocked = self.ctx.manager.prepare_output_root(dest_root)
                if blocked:
                    return self._json(blocked,409)
            except OSError as exc:
                return self._extract_fail(
                    util.os_error_info(exc, target=dest_root, creating=True))
            root_kind = util.path_kind(dest_root)
            if root_kind != "dir":
                return self._extract_fail(util.dest_type_error(dest_root, "root"))
        root_id = util.directory_identity(dest_root)
        # Even zero-length entries and unknown stream lengths need metadata.
        # A failed query is not evidence that the volume has room.
        reserve = max(0, int(total or 0)) + 64 * 1024 * 1024
        try:
            from .capacity import available
            free = available(dest_root)
        except OSError:
            return self._extract_fail(dict(code='space_unknown', target=dest_root,
                message='无法核对磁盘剩余空间，未创建任务', recovery='请检查目标磁盘是否可用，或更换保存位置。'))
        if free < reserve:
            detail = '需要约 %s，可用 %s' % (util.human_size(reserve), util.human_size(free))
            return self._extract_fail(dict(code='no_space', target=dest_root, detail=detail,
                message='磁盘剩余空间不足：还' + detail, recovery=util.recovery_for('no_space')))
        with self.ctx.manager.locked():
            role, planned = "root", "root"
            if body.get("autoFolder", True):
                stem = _archive_stem(entry)
                dest = os.path.join(dest_root, stem)
                role = "target"
                on_exists = str(body.get("onExists") or "")
                kind = util.path_kind(dest)
                if kind == "file":
                    # A regular file can never be merged into: it is not a
                    # folder.  Only a new name is safe; the old code let the
                    # job fail later with a raw EEXIST error.
                    if on_exists == "rename":
                        dest = self._unique_target(dest)
                        planned = "merge" if util.path_kind(dest) == "dir" else "fresh"
                    else:
                        info = util.dest_type_error(dest, "root")
                        info["dest"] = dest
                        info["suggestion"] = self._unique_target(dest)
                        return self._extract_fail(info)
                elif kind == "dir" or (kind == "missing"
                                       and self._target_exists(dest)):
                    if on_exists == "rename":
                        dest = self._unique_target(dest)
                        planned = "merge" if util.path_kind(dest) == "dir" else "fresh"
                    elif on_exists == "merge":
                        # A missing reservation may only be joined with the
                        # exact creator's receipt; never adopt a late folder.
                        if not _exact_display([dest], password):
                            return self._err('无法完整显示合并位置，请选择新目录', 409)
                        planned = "merge" if kind == "dir" else "pending"
                    else:
                        suggestion = self._unique_target(dest)
                        if not _exact_display([dest, suggestion], password):
                            return self._err('无法完整显示同名位置，请选择新目录', 409)
                        return self._json({
                            "ok": False, "code": "exists", "dest": dest,
                            "suggestion": suggestion,
                            "error": "已存在同名文件夹",
                            "recovery": util.recovery_for("exists"),
                            "target": dest,
                        }, 409)
                else:
                    planned = "fresh"
            else:
                dest = dest_root
                role, planned = "root", "root"
            identities = {dest_root: root_id}
            if getattr(self.ctx, 'offline', None) is not None and planned != 'fresh' and exchange is None:
                return self._err('目标变化，未确认合并，请重新选择',409)
            if planned == 'merge':
                identities[dest] = util.directory_identity(dest)
            opts = {
                "_directories": identities,
                "archive": entry,
                "dest": dest,
                "password": password,
                # 任务内预检要读到同一密码上下文的快照；密码来源（自带/钥匙串）
                # 是上下文的一部分，只在服务端知道。
                "_pwSaved": saved,
                "overwrite": body.get("overwrite") or self.ctx.settings.get("overwrite"),
                "format": info.get("type") or "",
                "totalBytes": total,
                # 服务端预检结论随任务下发；任务真正开始时再核对一次，
                # 防止预检后目标被替换（TOCTOU），不依赖前端判断。
                "_role": role,
                "_planned": planned,
                "_destRoot": dest_root,
            }
            if offline is not None and offline._desk(body):
                opts['_outputLease'] = offline.scope.output
            if entries:
                opts["entries"] = list(entries)
            if exchange is not None:
                revision, plan = exchange[:2]
                if planned != 'merge' or dest != str(plan.dest) or self.ctx._private_output is not plan.output:
                    raise _ConfirmationRefused('替换授权已失效，请先核对任务列表，再重新确认合并')
                opts['_exchange'] = plan
            label = "解压 " + os.path.basename(entry)
            job = jobs_mod.Job("extract", label, subtitle=os.path.basename(dest),
                                srcPath=entry, destPath=dest, planned=dest,
                                space=(dest_root, root_id, reserve),
                                mode=("merge" if planned in ("merge", "root", "pending")
                                     else "fresh"),
                               secrets=[password], save_password=save_password,
                               bucket=dest_root, total=total,
                               format=(info.get("label") or ""),
                               request=None if exchange else jobs_mod.safe_request("extract", body))
            reserved = os.path.realpath(dest)
            if planned == 'pending':
                self.ctx.manager.submit_merge(job, opts, reserved)
            else:
                prepared = self.ctx.manager.task('extract', opts)
                if exchange is not None and (revision is not self.ctx._merge_revision
                                             or time.monotonic() >= claim[1][1]):
                    raise _ConfirmationRefused('替换授权已失效，请先核对任务列表，再重新确认合并')
                self._submit_reserved(job, prepared, reserved)
            if exchange is None and job.request is not None:
                self._record_retry(job.id, "/api/extract", body, saved=saved)
        snapshot = job.to_dict()
        return self._json({"ok": True, "job": snapshot, "dest": dest,
                            "partial": len(entries) if entries else 0,
                           "savedPasswordUsed": saved, "passwordRemembered": snapshot.get("passwordRemembered", False)})

    def _test(self, body):
        path = body.get("path") or ""
        if not path:
            return self._err("请选择压缩包")
        entry = self.ctx.engine.resolve(path)
        password, saved = self._password(body, entry)
        job = jobs_mod.Job("test", "校验 " + os.path.basename(entry), secrets=[password],
                            save_password=self._defer_password(body, entry),
                           srcPath=entry, planned=entry,
                           format=(body.get("info") or {}).get("label", ""),
                           request=jobs_mod.safe_request("test", body))
        self.ctx.manager.submit(
            job, self.ctx.manager.task('test', entry, password))
        if job.request is not None:
            self._record_retry(job.id, "/api/test", body, saved=saved)
        snapshot = job.to_dict()
        return self._json({"ok": True, "job": snapshot,
                           "savedPasswordUsed": saved, "passwordRemembered": snapshot.get("passwordRemembered", False)})


# ----------------------------------------------------------------- small helpers
def _exact_display(paths, password):
    return all('[REDACTED]' not in path and not (password and password in path) for path in paths)


def _wire_response(obj, sensitive):
    """Keep protocol structure, not arbitrary keys from engine or user data."""
    if isinstance(obj, jobs_mod.JobSnapshot):
        return obj
    if not isinstance(obj, dict):
        return keyring.redact(obj, sensitive)
    result = {}
    for k, v in obj.items():
        if k == 'job' and isinstance(v, jobs_mod.JobSnapshot):
            result[k] = v
        elif k in ('approval', 'mergeApproval') and type(v) is str and re.fullmatch(r'[\w-]{32}', v):
            result[k] = v  # Random one-use token minted by the server.
        elif k == 'code' and isinstance(v, str) and v in {
                *util.ERROR_RECOVERY, 'confirm_merge', 'space_unknown', 'queue_frozen', 'commit_refused'}:
            result[k] = v
        elif k == 'info' and isinstance(v, dict):
            info = {}
            for field, data in v.items():
                if field == 'entries' and isinstance(data, list):
                    info[field] = [{a: keyring.redact(b, sensitive) for a,b in row.items()} for row in data]
                elif field == 'counts' and isinstance(data, dict):
                    info[field] = {a: keyring.redact(data[a], sensitive) for a in ('files','dirs') if a in data}
                else:
                    info[field] = keyring.redact(data, sensitive)
            result[k] = info
        else:
            result[k] = keyring.redact(v, sensitive)
    return result


def _archive_leaf(name, fmt):
    ext = _ext_for(fmt)
    return (name[:-len(ext)] if name.lower().endswith(ext) else name) + ext


def _archive_name(body, inputs):
    # An implicit name comes from the input leaf: validating only body['name']
    # would still allow a sealed ticket that cannot be inventoried after a crash.
    raw = body.get('name')
    if raw is None or raw == '':
        raw = _default_name(inputs)
    if type(raw) is not str or not raw.isprintable():
        return None
    name = util.sanitize_name(raw)
    return name if util.reviewable_archive_name(name) else None


def _default_name(inputs) -> str:
    if not inputs:
        return "归档"
    base = os.path.basename(inputs[0].rstrip("/")) or "归档"
    if len(inputs) == 1 and os.path.isfile(inputs[0]):
        base = os.path.splitext(base)[0]
    return base


def _join_inputs(inputs) -> str:
    if len(inputs) == 1:
        return os.path.basename(inputs[0].rstrip("/"))
    return f"{os.path.basename(inputs[0].rstrip('/'))} 等 {len(inputs)} 项"


def _archive_stem(path: str) -> str:
    name = os.path.basename(path)
    name = re.sub(r"\.(zip|7z|rar|tar|gz|bz2|xz|zst|tzst)\.\d{3}$", "", name, flags=re.I)
    name = re.sub(r"\.tar\.(zst|gz|bz2|xz)$", "", name, flags=re.I)
    name = re.sub(r"\.(zip|7z|rar|tar|gz|bz2|xz|zst|tzst)$", "", name, flags=re.I)
    name = re.sub(r"\.part\d+$", "", name, flags=re.I)
    return util.sanitize_name(name or "解压结果")


def _remove_target(target: str, engine) -> None:
    for f in engine.parts(engine.resolve(target)) or [target]:
        try:
            if os.path.exists(f):
                os.remove(f)
        except OSError:
            pass


# ------------------------------------------------- partial extract selection
_MAX_PARTIAL_ENTRIES = 1000
_ENTRY_WILDCARD = re.compile(r"[*?\[\]]")


def _validate_entries(raw):
    """Syntax-only validation of an /api/extract `entries` value.

    Returns (normalised entries, error).  Rules are deliberately strict and
    documented in docs/ENGINEERING-NOTES.md: archive paths use "/" only, no
    absolute paths, no "."/".."/empty segments, no wildcards (7-Zip would read
    them as patterns), no leading "-"/"@" (7-Zip would read them as switches or
    a list file), no duplicates, and an empty list never means "whole archive".
    """
    if not isinstance(raw, list):
        return None, "entries 必须是字符串列表"
    if not raw:
        return None, "entries 不能为空：整包解压请省略 entries"
    if len(raw) > _MAX_PARTIAL_ENTRIES:
        return None, f"一次最多选择 {_MAX_PARTIAL_ENTRIES} 个条目"
    out, seen = [], set()
    for item in raw:
        if not isinstance(item, str):
            return None, "entries 必须是字符串列表"
        if not item.strip():
            return None, "entries 不能包含空项"
        if "\x00" in item:
            return None, "entries 不能包含 NUL 字符"
        if any(ord(ch) < 0x20 or ord(ch) == 0x7f for ch in item):
            return None, "entries 不能包含控制字符"
        if "\\" in item:
            return None, "entries 只接受 / 作为路径分隔符"
        if item.startswith("/") or re.match(r"^[A-Za-z]:", item):
            return None, "entries 不能是绝对路径"
        if item[:1] in ("-", "@"):
            return None, "entries 不能以 - 或 @ 开头"
        if _ENTRY_WILDCARD.search(item):
            return None, "entries 不支持通配符"
        if item.endswith("/"):
            return None, "目录条目不要带结尾斜杠"
        if any(seg in ("", ".", "..") for seg in item.split("/")):
            return None, "entries 不能包含空段、. 或 .. 路径穿越"
        if item in seen:
            return None, "entries 含重复条目：" + item
        seen.add(item)
        out.append(item)
    return out, ""


def _prune_covered_entries(entries, full):
    """Remove descendants already covered by a selected ancestor directory.

    The public contract keeps "directory entry = whole subtree"; redundant
    ancestor+descendant parameters therefore mean the same thing and must not
    produce duplicate work or a rejection.
    """
    selected = set(entries)
    dirs = {(e.get("path") or "").rstrip("/") for e in full if e.get("isDir")}
    kept = []
    for name in entries:
        parts = name.split("/")
        covered = any(
            "/".join(parts[:i]) in selected and "/".join(parts[:i]) in dirs
            for i in range(1, len(parts)))
        if not covered:
            kept.append(name)
    return kept


def _selected_bytes(entries, full):
    """Membership + selected-size check. A selected directory covers its whole
    subtree (the engine's own rule for a directory name)."""
    known = {(e.get("path") or "").rstrip("/"): e for e in full}
    missing = [name for name in entries if name not in known]
    if missing:
        raise ValueError("条目不属于该压缩包：" + missing[0])

    selected = set(entries)

    def covered(path):
        norm = (path or "").rstrip("/")
        # Exact entry, then each ancestor: path-depth set lookups instead of
        # scanning every selected directory for every archive entry.
        while norm not in selected:
            slash = norm.rfind("/")
            if slash < 0:
                return False
            norm = norm[:slash]
        return True

    return sum(int(e.get("size") or 0) for e in full
               if not e.get("isDir") and covered(e.get("path") or ""))


class _ArcaHTTPServer(ThreadingHTTPServer):
    """A client that disconnects mid-request (e.g. a UI/probe closing its
    socket while the app shuts down) is not a server error.  Only these two
    connection-teardown exceptions are kept out of the log; every other
    uncaught exception still goes through socketserver's normal traceback."""

    def server_bind(self):
        # CI 首跑发现：HTTPServer.server_bind() 会调用 socket.getfqdn(host)
        # 做反向 DNS，在无 DNS / 受限网络环境可能阻塞数十秒，导致 headless
        # 启动超时。监听 127.0.0.1 时该名字只用于日志，跳过查询。
        socketserver.TCPServer.server_bind(self)
        host, port = self.server_address[:2]
        self.server_name = host
        self.server_port = port

    def handle_error(self, request, client_address):
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def confirm_app_update(ctx, timeout: float = 20.0) -> None:
    """确认待处理的 App 更新（T05）。

    由服务线程之外的后台线程调用：页面真正可用（/api/ui-ready 四项自检通过）
    才让 Updater 删除旧包；超时就保留旧包与恢复标记。headless 进程没有网页，
    永远不会收到 ui-ready，因此直接按"未就绪"处理，旧包留给下次启动或人工恢复。
    """
    updater = getattr(ctx, "app_updater", None)
    if updater is None or not updater.marker.exists():
        return
    if getattr(ctx, "headless", False):
        updater.startup(ready=False)
        return
    ready = ctx.ui_ready.wait(timeout)
    checks = dict(getattr(ctx, "ui_ready_checks", {}) or {})
    if not ready:
        print("[arca] 页面就绪确认超时（%.0fs），保留旧版本与恢复标记: %s"
              % (timeout, json.dumps(checks, ensure_ascii=False)), file=sys.stderr)
    updater.startup(ready=ready)


class Server:
    def __init__(self, ctx: AppContext):
        cls = type("BoundHandler", (Handler,), {"ctx": ctx})
        self.httpd = _ArcaHTTPServer(("127.0.0.1", 0), cls)
        self.httpd.daemon_threads = True
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    @property
    def port(self) -> int:
        return self.httpd.server_address[1]

    def start(self):
        self.thread.start()
        ctx = self.httpd.RequestHandlerClass.ctx
        updater = getattr(ctx, "app_updater", None)
        if updater is not None and updater.marker.exists():
            # 不阻塞窗口/网页创建：确认在后台等页面的 /api/ui-ready。
            threading.Thread(target=confirm_app_update, args=(ctx,),
                             daemon=True, name="arca-update-confirm").start()

    def stop(self):
        try:
            self.httpd.shutdown()
        except Exception:
            pass
        try:
            self.httpd.server_close()
        except Exception:
            pass
        try:
            self.thread.join(timeout=5)
        except Exception:
            pass
