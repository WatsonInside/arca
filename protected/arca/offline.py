"""Capabilities for one isolated application process. Not an OS sandbox."""
import hashlib
import os
from pathlib import Path
import re
import stat
import sys

from . import compat, layout
from .engine import Engine
from .settings import Settings


class FixtureScope:
    """Fixtures and, only in a verified resource host, this lease's fresh output."""
    def __init__(self):
        self.files = Path.home() / 'Fixtures'
        self.identity = layout.private(self.files)
        self.output = None

    def current_output(self):
        if self.output is not None:
            try:
                if self.output.permits(self.output.path/'check'):
                    return self.output.path
            except layout.Frozen:
                pass
            raise ValueError('本次输出目录已变化')

    def identity_of(self, value, *, directory=False):
        if type(value) is not str or not value or value.strip() != value or '\0' in value:
            return None
        path = Path(value)
        if str(path) != value or '..' in path.parts:
            return None
        if not path.is_relative_to(self.files):
            root = self.current_output()
            if root is None:
                return None
            if directory:
                if path != root:
                    return None
            elif (path.parent != root or path.name.startswith('.') or not path.name.isprintable()
                  or path.name not in os.listdir(root)):
                return None
            info = path.lstat()
            if not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                                  or info.st_dev != self.output.identity.st_dev or info.st_uid != os.getuid()):
                return None
            return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                    info.st_mtime_ns, info.st_ctime_ns)
        if not directory:
            try:
                (self.files / '.arca-import-pending').lstat()
            except FileNotFoundError:
                pass
            except OSError:
                return None
            else:
                return None
        return self._fixture_identity(path, directory)

    def input_identity(self, value):
        """A regular input, or a complete imported directory, never a destination.

        The panel keeps the tree stamp through confirmation. The queue independently
        scans and binds the full manifest at submission and again at dispatch.
        """
        from .fixture_import import ImportRejected, validate_name
        try:
            if type(value) is not str or not value or '\0' in value:
                return None
            path = Path(value)
            if str(path) != value or '..' in path.parts:
                return None
            if not path.is_relative_to(self.files):
                return self.identity_of(value)
            parts = path.relative_to(self.files).parts
            if not parts or len(parts) > 11:
                return None
            for part in parts:
                validate_name(part)
            try:
                (self.files / '.arca-import-pending').lstat()
            except FileNotFoundError:
                pass
            else:
                return None
            if (single := self.identity_of(value)) is not None:
                return single
            root = self.identity_of(value, directory=True)
            if root is None:
                return None
            manifest = hashlib.sha256()
            count = 0

            def visit(parent, depth):
                nonlocal count
                if depth > 11:
                    raise ValueError('directory depth')
                for leaf in sorted(os.listdir(parent)):
                    count += 1
                    if count > 900 or depth == 11:
                        raise ValueError('directory count')
                    child = parent / validate_name(leaf)
                    directory = stat.S_ISDIR(child.lstat().st_mode)
                    stamp = self._fixture_identity(child, directory)
                    if stamp is None:
                        raise ValueError('not an imported item')
                    manifest.update(os.fsencode(child) + b'\0' + repr(stamp).encode('ascii') + b'\0')
                    if directory:
                        visit(child, depth + 1)
                        if stamp != self._fixture_identity(child, True):
                            raise ValueError('changed directory')

            visit(path, len(parts))
            if root != self.identity_of(value, directory=True):
                return None
            try:
                (self.files / '.arca-import-pending').lstat()
            except FileNotFoundError:
                return (*root, manifest.digest())
        except (ImportRejected, OSError, ValueError, RuntimeError):
            return None

    def _fixture_identity(self, path, directory):
        # Also used for the importer's private, pre-commit verification.
        if not path.is_relative_to(self.files) or '..' in path.parts:
            return None
        current = self.files
        info = current.lstat()
        if (not os.path.samestat(info, self.identity) or info.st_mode != self.identity.st_mode
                or info.st_uid != self.identity.st_uid or current.resolve() != current):
            return None
        for part in path.relative_to(self.files).parts:
            if part.startswith('.'):
                return None
            current /= part
            info = current.lstat()
            if (stat.S_ISLNK(info.st_mode) or info.st_uid != os.getuid()
                    or info.st_dev != self.identity.st_dev
                    or stat.S_IMODE(info.st_mode) != (0o700 if stat.S_ISDIR(info.st_mode) else 0o600)):
                return None
        if directory:
            if not stat.S_ISDIR(info.st_mode):
                return None
        elif not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            return None
        return (info.st_dev, info.st_ino, info.st_mode, info.st_size,
                info.st_mtime_ns, info.st_ctime_ns)


class Offline:
    get_routes = frozenset('/api/' + name for name in (
        'meta', 'jobs', 'jobs/review', 'history', 'history/retention', 'settings', 'inbox'))
    tools = {'7zz': 'b190ccc5220ac0f77fd739bde72639ef6dcd0a4644e56729d70b850a017aa74d',
             'zstd': 'e08fffdd30bf383c668945dc93b5dd097480eb86ed368f38ca5185a30361a389'}

    def __init__(self, legacy):
        self.legacy = legacy
        self.scope = None
        self.blocked = []
        self.paths = ()
        if (not sys.flags.isolated or not sys.flags.no_site or not sys.dont_write_bytecode
                or sys.version_info[:3] not in ((3, 13, 12), (3, 13, 15))
                or {'Security', 'LocalAuthentication'} & sys.modules.keys()):
            raise RuntimeError('unsupported offline environment')
        sys.addaudithook(self.audit)

    def audit(self, event, args):
        if (event in ('os.system', 'os.exec', 'os.posix_spawn')
                or (event == 'subprocess.Popen' and args[0] not in self.paths)
                or (event in ('socket.bind', 'socket.connect', 'socket.getaddrinfo')
                    and (args[0] if event == 'socket.getaddrinfo' else args[1][0]) != '127.0.0.1')
                or (event == 'import' and args[0].split('.')[0] in ('Security', 'LocalAuthentication'))):
            self.blocked.append(event)
            raise RuntimeError('offline operation refused', event)

    def components(self):
        # The caller has verified the lease, selection, seal and settings home.
        print('components', flush=True)
        receipt = compat.receipt(self.legacy)
        if not receipt:
            raise RuntimeError('missing application receipt')
        # Identify the original copy, not the current donor. Never re-open old
        # history/settings to manufacture a freshness or synchronization claim.
        mode = 'empty' if receipt['schema'] == 'synthetic-empty-v1' else 'snapshot-only'
        if receipt['schema'] == 'synthetic-restore-v1':
            mode = 'restored'
        self.copy_summary = dict(mode=mode,
                                 receiptId=hashlib.sha256(compat.encode(receipt)).hexdigest(),
                                  initialRows=receipt['rows'], skippedSettings=receipt['skipped_settings'],
                                  unreadEntries=receipt['unread_entries'])
        if mode == 'restored':
            self.copy_summary['origin'] = receipt['checkpoint']
        self.scope = FixtureScope()
        vendor = layout.VENDOR
        layout.require(layout.tool_pins() == self.tools)
        paths = []
        for name, expected in self.tools.items():
            path = vendor / name
            if (path.resolve() != path or not path.is_file() or not os.access(path, os.X_OK)
                    or hashlib.sha256(path.read_bytes()).hexdigest() != expected):
                raise RuntimeError('unexpected bundled tool')
            paths.append(str(path))
        self.paths = tuple(paths)
        settings = Settings()
        if any(settings.get(k) is not False for k in ('checkEngineUpdates', 'checkAppUpdates', 'anonymousStats')):
            raise RuntimeError('non-offline settings')
        engine = Engine(pinned=self.paths)
        if engine.zz != self.paths[0] or engine.version in ('', '?') or not engine.zstd_version:
            raise RuntimeError('offline engine unavailable')
        return engine, settings

    @staticmethod
    def inventory(engine):
        return [dict(id=name, label=label, path=path, version=version, source='bundled')
                for name, label, path, version in [('7zz', '7-Zip', engine.zz, engine.version),
                                                   ('zstd', 'Zstandard', engine.zstd, engine.zstd_version)]]

    def _fixture(self, value, *, directory=False):
        return self.scope is not None and self.scope.identity_of(value, directory=directory) is not None

    def bind_output(self, output):
        if layout.PACKAGED:
            from .profile import PrivateOutput
            layout.require(type(output) is PrivateOutput and output.binding.home == self.legacy
                           and self.scope.output is None and output.permits(output.path/'check'))
            self.scope.output = output

    def _desk(self, body):
        root = self.scope.current_output()
        return root is not None and body.get('destDir') == str(root)

    @staticmethod
    def _ticket(value):
        return type(value) is str and re.fullmatch(r'[A-Za-z0-9_-]{32}', value) is not None

    def permits(self, path, body):
        if type(body) is not dict or body.get('remember', False) is not False:
            return False
        if path == '/api/jobs/retry-plan':
            return set(body) == {'id'} and type(body['id']) is str and bool(body['id'])
        if path in ('/api/ui-ready', '/api/job/cancel', '/api/job/remove', '/api/jobs/clear',
                    '/api/jobs/delivery', '/api/jobs/review/ack', '/api/history/retention'):
            return True
        try:
            if path in ('/api/compress', '/api/preflight', '/api/compress/preview'):
                if not self._desk(body):
                    return False
                items = body.get('inputs', [])
                if (type(items) is not list or self.scope is None
                        or not all(self.scope.input_identity(p) for p in items)):
                    return False
                # Do not add the same tree twice or allow overlapping selections.
                selected = {Path(p) for p in items}
                if len(selected) != len(items) or any(selected.intersection(p.parents) for p in selected):
                    return False
                if body.get('overwrite', False) is False:
                    return path != '/api/compress/preview' and 'approval' not in body
                return (body['overwrite'] is True and self._desk(body) and bool(items)
                        and all(Path(p).is_relative_to(self.scope.files) for p in items)
                        and body.get('format') in ('zip','7z') and type(body.get('name')) is str
                        and body['name'].isprintable() and body['name'].strip() == body['name']
                        and body.get('par2Percent',0) == 0 and 'mergeApproval' not in body
                        and ((path == '/api/compress/preview' and 'approval' not in body)
                             or (path == '/api/compress' and self._ticket(body.get('approval')))))
            if path == '/api/stat':
                return self.scope is not None and self.scope.input_identity(body.get('path')) is not None
            if path in ('/api/inspect', '/api/entries', '/api/verify-password', '/api/test'):
                return self._fixture(body.get('path'))
            if path == '/api/extract':
                if (not self._fixture(body.get('path')) or not self._desk(body)
                        or body.get('autoFolder', True) is not True or 'approval' in body):
                    return False
                if body.get('overwrite') == 'overwrite':
                    return (self._desk(body) and Path(body['path']).parent == self.scope.output.path
                            and Path(body['path']).suffix.lower() in ('.zip','.7z') and 'entries' not in body
                            and body.get('onExists') in (None,'rename','merge')
                            and ('mergeApproval' not in body or (body.get('onExists') == 'merge'
                                 and self._ticket(body['mergeApproval']))))
                return ('mergeApproval' not in body and body.get('overwrite') in (None,'rename','skip')
                        and body.get('onExists') != 'merge')
        except (ValueError, OSError, RuntimeError):
            return False
        return False

    def permits_plan(self, kind, request):
        # Both stored and in-memory requests need a fresh scope check before
        # retry_plan can stat anything. No fallback to a different request.
        if kind not in ('compress', 'extract', 'test'):
            return False
        if kind == 'compress' and not request.get('inputs'):
            return False
        return self.permits('/api/' + kind, request)
