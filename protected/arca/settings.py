"""Persisted preferences."""
from __future__ import annotations

from contextlib import contextmanager
import json
import os
import threading

from . import util

DEFAULTS = {
    "format": "7z",
    "level": 3,
    "method": "auto",
    "splitId": "none",
    "splitBytes": 0,
    "excludeMeta": True,
    "overwrite": "rename",
    "encryptNames": True,
    "appearance": "system",
    "suppressSound": False,
    "passwordAuth": "off",
    "rarPath": "",
    "threads": 0,
    "autoFolder": True,
    "appUpdateRepo": "WatsonInside/arca",
    "appSkipVersion": "",
    # Engine updates: check quietly on launch, and remember a version the user
    # asked not to be nagged about.
    "checkEngineUpdates": True,
    "checkAppUpdates": True,
    "engineSkipVersion": "",
    # "稍后" is a snooze, not a decision: remember until when (epoch seconds).
    "engineSnoozeVersion": "",
    "engineSnoozeUntil": 0,
    # Recovery records are opt-in: 0 means off, otherwise the redundancy
    # percentage used by par2.
    "par2Percent": 0,
    # Finder 右键服务：空字符串表示跟随上面的默认格式；autoStart=False 时
    # 只把文件放进队列，等用户按开始。
    "serviceFormat": "",
    # Finder 右键压缩默认进压缩设置页（文件已就位，由用户确认格式后再开始）；
    # 想一键直压的用户在设置里打开这个开关。
    "serviceAutoStart": False,
    # 匿名使用统计：默认开（安装/日活各一条 GET），可随时关。首次启动先呈现
    # 选择（允许/不允许），未做选择前不发送——statsPrompted 就是"已做过选择"。
    "anonymousStats": True,
    "statsPrompted": False,
}

ALLOWED = set(DEFAULTS) - {"appSkipVersion"}


class ProtectionUnavailable(OSError):
    pass


@contextmanager
def credential_policy(settings):
    if not isinstance(settings, Settings):
        # Plain configuration mappings have no mutable Settings transaction.
        yield settings.get('passwordAuth', 'off')
        return
    # Do not hold a settings lock across a system prompt or take a credential
    # lock from a settings writer. Refuse overlapping changes, never queue them.
    with settings._lock:
        settings._require_ready()
        auth = settings._data['passwordAuth']
        settings._active += 1
    try:
        yield auth
    finally:
        with settings._lock:
            settings._active -= 1


def _unique(pairs):
    values = dict(pairs)
    if len(values) != len(pairs):
        raise ValueError('duplicate settings key')
    return values


class Settings:
    def __init__(self):
        self._path = util.state_path("settings.json")
        self._lock = threading.RLock()
        self._pending = os.fspath(self._path) + '.auth-pending'
        self._frozen = False
        self._active = 0
        self._invalid = False
        self._require_ready()
        try:
            with open(self._path, encoding='utf-8') as stream:
                raw = json.load(stream, object_pairs_hook=_unique)
        except FileNotFoundError:
            if os.path.lexists(self._path):
                raise ProtectionUnavailable('设置路径无效') from None
            raw = {}
        except (ValueError, RecursionError) as exc:
            raise ProtectionUnavailable('设置损坏，无法确认密码保护状态') from exc
        self._invalid = not isinstance(raw, dict) or raw.get('passwordAuth', 'off') not in ('off', 'touchid')
        self._data = dict(DEFAULTS)
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k in DEFAULTS and (k != "passwordAuth" or v in ("off", "touchid")):
                    self._data[k] = v
        from .appupdate import valid_repo
        if not valid_repo(self._data["appUpdateRepo"]):
            self._data["appUpdateRepo"] = ""
        self._data["rarPath"] = self._data.get("rarPath") or ""

    def _require_ready(self):
        if self._invalid:
            raise ProtectionUnavailable('密码保护设置无效，已暂停凭据操作和设置写入')
        if not self._frozen:
            try:
                os.lstat(self._pending)
            except FileNotFoundError:
                return
            self._frozen = True
        raise ProtectionUnavailable('密码保护设置提交未确认，保留现场，暂停读取和写入')

    def _commit(self, candidate):
        # Called under the settings lock. An interrupted protection change must
        # also stop a cold reader, even if the new JSON name is already visible.
        self._require_ready()
        transition = candidate['passwordAuth'] != self._data['passwordAuth']
        if transition:
            if self._active:
                raise ProtectionUnavailable('正在处理密码，请结束后重新确认设置')
            self._frozen = True
            directory = os.path.dirname(os.path.abspath(self._path))
            with open(self._pending, 'xb') as intent:
                intent.write(b'auth-transition-v1\n')
                intent.flush()
                os.fsync(intent.fileno())
            util._fsync_directory(directory)
        if util.write_json(self._path, candidate, strict=True) is not True:
            raise OSError('设置写入未确认')
        if transition:
            # This is the commit point: the settings file and directory are
            # already synced. A lost unlink can only result in a cold hold.
            os.unlink(self._pending)
            util._fsync_directory(directory)
        self._data = candidate
        self._frozen = False

    def all(self) -> dict:
        with self._lock:
            self._require_ready()
            return dict(self._data)

    def get(self, key, default=None):
        with self._lock:
            # Legacy scalar display fallback is not permission for a provider.
            if key == 'passwordAuth' and not self._invalid:
                self._require_ready()
            return self._data.get(key, DEFAULTS.get(key, default))

    def dismiss_app_version(self, value):
        from .appupdate import version
        version(value)
        with self._lock:
            self._commit({**self._data, 'appSkipVersion': value})

    def patch(self, values: dict) -> dict:
        from .appupdate import valid_repo
        if "appUpdateRepo" in (values or {}) and not valid_repo(values["appUpdateRepo"]):
            raise ValueError("GitHub 仓库格式应为 owner/repo")
        with self._lock:
            data = dict(self._data)
            for k, v in (values or {}).items():
                if k in ALLOWED and (k != "passwordAuth" or v in ("off", "touchid")):
                    data[k] = v
            self._commit(data)
            return dict(data)
