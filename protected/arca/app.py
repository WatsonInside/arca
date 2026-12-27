"""I01 nonactivating AppKit host. No system clipboard, launch or update actions."""
import json
import os
from pathlib import Path
import re
import secrets
import time
import unicodedata
import sys

from .layout import BRIDGE

# Never discover PyObjC through a writable application data directory.
if Path(sys.argv[0]).absolute() == Path(__file__).resolve().parents[1] / 'main.py':
    if not sys.flags.isolated or not sys.flags.no_site or BRIDGE.resolve(strict=True) != BRIDGE:
        raise SystemExit('isolated Python and local PyObjC required')
    sys.path.insert(1, str(BRIDGE))

import AppKit as A
import Foundation as F
import WebKit as W
import objc

from .leased_service import LeasedService
from .fixture_import import LocalImportSession, paths_from_urls
try:
    from .local_export import LocalExportSession
except Exception:
    LocalExportSession = None
from AppKit import NSMenu, NSMenuItem


PICKER_MAX_CHOICES = 1024
PICKER_MAX_VISITS = 4096
PICKER_MAX_DEPTH = 12
EXPORT_BRIDGE_METHODS = ('exportInfo', 'exportLocal', 'exportStatus', 'exportResult', 'cancelExport')


def _item(title, action, key='', mask=None):
    item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(title, action, key)
    if mask is not None:
        item.setKeyEquivalentModifierMask_(mask)
    return item


def build_menu(app_name: str, delegate):
    """Detached menu tree. Never replace the system or foreground menu."""
    main = NSMenu.alloc().init()
    for label in (app_name, '编辑'):
        parent = NSMenuItem.alloc().init()
        main.addItem_(parent)
        menu = NSMenu.alloc().init()
        menu.setTitle_(label)
        if label == app_name:
            settings = _item('设置…', 'openArcaSettings:', ',', 1 << 20)
            settings.setTarget_(delegate)
            menu.addItem_(settings)
            notices = _item('第三方组件与许可…', 'showNotices:')
            notices.setTarget_(delegate)
            menu.addItem_(notices)
        else:
            for args in [('撤销', 'undo:', 'z'), ('重做', 'redo:', 'Z', (1 << 20) | (1 << 17)),
                         ('全选', 'selectAll:', 'a')]:
                menu.addItem_(_item(*args))
        parent.setSubmenu_(menu)
    return main


def eval_js(ctx, js):
    view = ctx.web
    if view.endpoint and view.URL() and view.URL().absoluteString() == view.endpoint:
        view.evaluateJavaScript_completionHandler_(js, None)


class ArcaDelegate(F.NSObject):
    @objc.typedSelector(b'Q@:@')
    def applicationShouldTerminate_(self, sender):
        # This host pumps NSRunLoop itself. Do not let terminate: call exit()
        # ahead of the Python drain, including when the lease must stay held.
        self.request_stop()
        return A.NSTerminateCancel

    def windowWillClose_(self, notification):
        if self.ctx is not None and notification.object() == self.ctx.window:
            self.request_stop()

    @objc.IBAction
    def showNotices_(self, sender):
        if not self.ctx or not self.ctx.visible or self.ctx.window.attachedSheet() is not None:
            return
        from .layout import read_notices
        alert = A.NSAlert.alloc().init()
        alert.setMessageText_('第三方组件与许可')
        alert.addButtonWithTitle_('关闭')
        try:
            text = read_notices()
            scroll = A.NSScrollView.alloc().initWithFrame_(F.NSMakeRect(0, 0, 540, 330))
            scroll.setHasVerticalScroller_(True)
            view = A.NSTextView.alloc().initWithFrame_(scroll.contentView().bounds())
            view.setEditable_(False)
            view.setSelectable_(True)
            view.setVerticallyResizable_(True)
            view.setHorizontallyResizable_(False)
            view.textContainer().setWidthTracksTextView_(True)
            view.setString_(text)
            scroll.setDocumentView_(view)
            alert.setAccessoryView_(scroll)
        except Exception:
            alert.setInformativeText_('无法验证或显示许可，请检查安装包是否完整。')
        alert.runModal()

    @objc.IBAction
    def importToStation_(self, sender):
        self._run_local_action('both')

    @objc.IBAction
    def importFilesOnly_(self, sender):
        self._run_local_action('files')

    @objc.IBAction
    def importFolderOnly_(self, sender):
        self._run_local_action('folder')

    @objc.IBAction
    def exportResults_(self, sender):
        if (self.ctx and self.ctx.visible and self.ctx.exporter is not None
                and not self.ctx._export_busy() and self.ctx.window.attachedSheet() is None
                and not self.ctx.window.isMiniaturized()):
            eval_js(self.ctx, "window.ArcaLocalActions&&window.ArcaLocalActions.openExport();")

    @objc.python_method
    def _run_local_action(self, kind):
        ctx = self.ctx
        if (ctx and ctx.visible and ctx.importer is not None
                and not ctx._import_busy() and ctx.window.attachedSheet() is None
                and not ctx.window.isMiniaturized()):
            eval_js(ctx, "window.ArcaLocalActions&&window.ArcaLocalActions.importLocal(%s);" % json.dumps(kind))

    @objc.IBAction
    def revealMeridian_(self, sender):
        try:
            if (not self.ctx or not self.ctx.visible or self.ctx._import_busy()
                    or self.ctx.window.attachedSheet() is not None):
                raise ValueError()
            scope = self.ctx.view.scope
            root = scope.current_output() if scope is not None else None
            if (root is None or root.resolve() != root or not root.is_dir()
                    or not scope.identity_of(str(root), directory=True)):
                raise ValueError()
            A.NSWorkspace.sharedWorkspace().activateFileViewerSelectingURLs_(
                [F.NSURL.fileURLWithPath_(str(root))])
            eval_js(self.ctx, "toast('已在访达中选中本次输出目录（未直接打开文件夹）。', 'info')")
        except Exception:
            eval_js(self.ctx, "toast('请在窗口空闲且所有任务停止后再显示本次输出。', 'info')")

    @objc.IBAction
    def openArcaSettings_(self, sender):
        win = self.ctx.window if self.ctx and self.ctx.visible else None
        if win is not None and win.attachedSheet() is None and not win.isMiniaturized():
            eval_js(self.ctx, "document.getElementById('btn-settings')?.click();")

    def validateMenuItem_(self, menuItem):
        action = str(menuItem.action() or '')
        ctx = self.ctx
        if action in ('importToStation:', 'importFilesOnly:', 'importFolderOnly:'):
            return bool(ctx and ctx.visible and ctx.importer is not None
                        and not ctx._import_busy() and not ctx.window.isMiniaturized())
        if action == 'exportResults:':
            return bool(ctx and ctx.visible and ctx.exporter is not None
                        and not ctx._export_busy() and not ctx.window.isMiniaturized())
        if action == 'revealMeridian:':
            return bool(ctx and ctx.visible and not ctx._import_busy()
                        and not ctx.window.isMiniaturized())
        return True

    # Refuse Finder / LaunchServices / OS open-file events. Never read.
    def application_openFile_(self, sender, filename):
        return False

    def application_openFiles_(self, sender, filenames):
        try:
            sender.replyToOpenOrPrint_(getattr(A, 'NSApplicationDelegateReplyCancel', 0))
        except Exception:
            pass


def _selection(scope, paths):
    if scope is None or not 0 < len(paths) <= 256:
        return ()
    try:
        stamps = tuple(scope.identity_of(p) for p in paths)
        if None not in stamps and len(set(stamps)) == len(stamps):
            return tuple(zip(paths, stamps))
    except (OSError, RuntimeError, ValueError):
        pass
    return ()


def _files(sender, scope):
    # The drag's own pasteboard only. Never consult the general pasteboard.
    urls = sender.draggingPasteboard().readObjectsForClasses_options_(
        [F.NSURL], {A.NSPasteboardURLReadingFileURLsOnlyKey: True}) or []
    if not 0 < len(urls) <= 256:
        return ()
    result = []
    for url in urls:
        if not url.isFileURL() or url.host() not in ('', None, 'localhost') or not url.path():
            return ()
        result.append(str(url.path()))
    return _selection(scope, result)


class ArcaDropView(W.WKWebView):
    @objc.python_method
    def send(self, code):
        if not self.endpoint or not self.URL() or self.URL().absoluteString() != self.endpoint:
            return False
        self.evaluateJavaScript_completionHandler_(code, None)
        return True

    @objc.python_method
    def can_receive(self, sender):
        try:
            return bool(self.drop_host and self.endpoint and self.URL() and
                        self.URL().absoluteString() == self.endpoint and
                        sender.draggingSourceOperationMask() & A.NSDragOperationCopy and
                        sender.draggingPasteboard().availableTypeFromArray_(['public.file-url']))
        except Exception:
            return False

    def draggingEntered_(self, sender):
        return A.NSDragOperationCopy if self.can_receive(sender) else A.NSDragOperationNone

    def draggingUpdated_(self, sender):
        return self.draggingEntered_(sender)

    def draggingExited_(self, sender):
        self.preview = ()

    def prepareForDragOperation_(self, sender):
        return self.can_receive(sender)

    def performDragOperation_(self, sender):
        if not self.can_receive(sender):
            return False
        try:
            pb = sender.draggingPasteboard()
            urls = pb.readObjectsForClasses_options_([F.NSURL], {A.NSPasteboardURLReadingFileURLsOnlyKey: True}) or []
            if not 0 < len(urls) <= 64 or len(urls) != len(pb.pasteboardItems() or []):
                raise ValueError()
            paths = paths_from_urls(list(urls))
            host = self.drop_host
            if host.drop_pending is not None or host._import_busy():
                raise ValueError()
            host.drop_pending = tuple(paths)
            return True
        except Exception:
            self.send("toast('无法接收这批文件。请等待任务结束，或改用本机导入。', 'err')")
            return False


def _local_rules(port):
    # Filter in WebKit itself, including subresource loads. No shared default
    # rule store, and no navigation completion block crossing into Python.
    import tempfile
    folder = tempfile.mkdtemp(prefix='rules-',dir=Path.home())
    store = W.WKContentRuleListStore.storeWithURL_(F.NSURL.fileURLWithPath_(folder))
    allow = r'^http://127\.0\.0\.1:' + str(port) + '/'
    rules = [{'trigger': {'url-filter': '.*'}, 'action': {'type': 'block'}},
             {'trigger': {'url-filter': allow}, 'action': {'type': 'ignore-previous-rules'}}]
    replies = []
    def compiled(result, error):
        replies.append((result, error))
    store.compileContentRuleListForIdentifier_encodedContentRuleList_completionHandler_(
        'loopback', json.dumps(rules), compiled)
    deadline = time.monotonic()+5
    while not replies:
        if time.monotonic() > deadline:
            raise TimeoutError('WebKit rule compilation')
        F.NSRunLoop.currentRunLoop().runUntilDate_(F.NSDate.dateWithTimeIntervalSinceNow_(0.02))
    result, error = replies[0]
    if error is not None or result is None:
        raise RuntimeError('cannot restrict WebKit loads', error)
    return result


def _picker_stamp(scope, path, kind):
    """Stamp a candidate entry using the scope's canonical rules (never follow links)."""
    if kind == 'dest':
        return scope.identity_of(path, directory=True)
    if kind == 'archive':
        return scope.identity_of(path, directory=False)
    fn = getattr(scope, 'input_identity', None)
    if callable(fn):
        return fn(path)
    stamp = scope.identity_of(path, directory=False)
    if stamp:
        return stamp
    root = getattr(scope, 'files', None)
    if root is not None and os.path.normpath(str(path)) != os.path.normpath(str(root)):
        try:
            if os.path.isdir(str(path)) and not os.path.islink(str(path)):
                return scope.identity_of(str(path), directory=True)
        except OSError:
            return None
    return None


class LocalPicker:
    """Private, bounded catalog. Never start a system panel or follow a caller's directory."""
    def __init__(self, scope):
        self.scope = scope
        self.pending = None

    @staticmethod
    def _clean_name(name):
        return bool(name) and not name.startswith('.') and not any(
            unicodedata.category(c).startswith('C') for c in name)

    def _walk_fixtures(self, kind):
        root = str(self.scope.files)
        stack = [(root, '')]
        choices = []
        visited = 0
        while stack:
            current, rel_dir = stack.pop()
            try:
                with os.scandir(current) as it:
                    entries = sorted(it, key=lambda e: e.name)
            except OSError:
                # An unreadable subfolder cannot be listed item-by-item, but its
                # parent folder (if any) was already offered as a whole choice.
                continue
            for entry in entries:
                visited += 1
                if visited > PICKER_MAX_VISITS or len(choices) > PICKER_MAX_CHOICES:
                    return None
                if not self._clean_name(entry.name):
                    continue
                try:
                    is_dir = entry.is_dir(follow_symlinks=False)
                    is_file = entry.is_file(follow_symlinks=False)
                except OSError:
                    continue
                rel = rel_dir + entry.name if rel_dir else entry.name
                child_rel = rel_dir + entry.name + '/' if rel_dir else entry.name + '/'
                depth = rel.count('/') + 1
                if is_dir:
                    if kind == 'files':
                        stamp = _picker_stamp(self.scope, entry.path, kind)
                        if stamp:
                            choices.append(('./' + child_rel, entry.path, stamp))
                    if depth < PICKER_MAX_DEPTH:
                        stack.append((entry.path, child_rel))
                elif is_file and kind in ('files', 'archive'):
                    if kind == 'archive' and not entry.name.lower().endswith(('.zip', '.7z')):
                        continue
                    stamp = _picker_stamp(self.scope, entry.path, kind)
                    if stamp:
                        choices.append(('./' + rel, entry.path, stamp))
                if len(choices) > PICKER_MAX_CHOICES:
                    return None
        return choices

    def request(self, method, params):
        if self.scope is None or type(params) is not dict:
            return {'ok': False}
        try:
            if method == 'pick':
                self.pending = None
                kind = params.get('kind')
                if (kind not in ('files', 'archive', 'dest') or set(params) != {'kind', 'multiple'}
                        or params['multiple'] is not (kind == 'files')):
                    return {'ok': False}
                root = self.scope.files
                if not self.scope.identity_of(str(root), directory=True):
                    return {'ok': False}
                choices = []
                output = self.scope.current_output()
                if kind == 'dest':
                    if output is not None and self.scope.identity_of(str(output), directory=True):
                        choices.append(('本次输出', str(output), self.scope.identity_of(str(output), directory=True)))
                else:
                    choices = self._walk_fixtures(kind)
                    if choices is None:
                        return {'ok': False}
                    if kind == 'archive' and output is not None:
                        try:
                            with os.scandir(str(output)) as it:
                                out_entries = sorted(it, key=lambda e: e.name)
                        except OSError:
                            out_entries = []
                        out_visited = 0
                        for entry in out_entries:
                            out_visited += 1
                            if out_visited > PICKER_MAX_VISITS:
                                return {'ok': False}
                            if not self._clean_name(entry.name) or not entry.name.lower().endswith(('.zip', '.7z')):
                                continue
                            try:
                                if not entry.is_file(follow_symlinks=False):
                                    continue
                            except OSError:
                                continue
                            stamp = self.scope.identity_of(entry.path, directory=False)
                            if stamp and len(choices) < PICKER_MAX_CHOICES:
                                choices.append(('本次输出/' + entry.name, entry.path, stamp))
                    choices.sort(key=lambda c: c[0])
                if len(choices) > PICKER_MAX_CHOICES:
                    return {'ok': False}
                ticket = secrets.token_hex(16)
                self.pending = (ticket, kind, time.monotonic()+120, choices)
                return {'ok': True, 'ticket': ticket, 'labels': [c[0] for c in choices]}
            if method != 'choose' or not self.pending or params.get('ticket') != self.pending[0]:
                return {'ok': False}
            (_, kind, deadline, choices), self.pending = self.pending, None
            ids = params.get('indices')
            limit = PICKER_MAX_CHOICES if kind == 'files' else 1
            if (set(params) != {'ticket', 'indices'} or time.monotonic() >= deadline or type(ids) is not list
                    or not 0 < len(ids) <= limit
                    or not all(type(i) is int and 0 <= i < len(choices) for i in ids) or len(set(ids)) != len(ids)):
                return {'ok': False}
            paths = []
            for i in ids:
                _, path, stamp = choices[i]
                if not stamp or _picker_stamp(self.scope, path, kind) != stamp:
                    return {'ok': False}
                paths.append(path)
            return {'ok': True, 'paths': paths}
        except (OSError, RuntimeError, ValueError, TypeError):
            return {'ok': False}


def _run_open_panel(kind='both'):
    """NSOpenPanel for local files, folders or both; caller confirms before any copy."""
    if kind not in ('files', 'folder', 'both'):
        raise ValueError('invalid import panel kind')
    panel = A.NSOpenPanel.openPanel()
    # Use the system's natural starting location; never pin to home root or station paths.
    if kind == 'files':
        panel.setTitle_('选择要导入的本机普通文件')
        panel.setPrompt_('下一步')
        panel.setCanChooseFiles_(True)
        panel.setCanChooseDirectories_(False)
    elif kind == 'folder':
        panel.setTitle_('选择要导入的本机文件夹')
        panel.setPrompt_('下一步')
        panel.setCanChooseFiles_(False)
        panel.setCanChooseDirectories_(True)
    else:
        panel.setTitle_('选择要导入的本机文件或文件夹')
        panel.setPrompt_('下一步')
        panel.setCanChooseFiles_(True)
        panel.setCanChooseDirectories_(True)
    panel.setMessage_(
        '确认后将只读复制到工作区的导入目录，保留内部目录层级，同名不覆盖；源文件不改不删。'
        '不支持链接、文件包、云端未下载占位文件或隐藏项目。')
    panel.setAllowsMultipleSelection_(True)
    panel.setResolvesAliases_(False)
    panel.setTreatsFilePackagesAsDirectories_(False)
    panel.setShowsHiddenFiles_(False)
    if panel.runModal() != A.NSModalResponseOK:
        return None
    return paths_from_urls(list(panel.URLs() or ()))


def _format_bytes_zh(n):
    n = int(n)
    if n >= 1024 * 1024:
        return f'{n / (1024 * 1024):.2f} MiB'
    if n >= 1024:
        return f'{n / 1024:.1f} KiB'
    return f'{n} B'


def _confirm_import(summary):
    """Modal NSAlert; True only on explicit first-button confirmation."""
    alert = A.NSAlert.alloc().init()
    alert.setAlertStyle_(A.NSAlertStyleInformational)
    changed = summary.get('selectionChanged') is True
    alert.setMessageText_('所选项目的属性已变化，请重新核对' if changed else '确认只读复制所选项目到受保护工作区？')
    names = [str(x) for x in (summary.get('names') or ())]
    shown = '、'.join(names[:12]) + (f' 等 {len(names)} 项' if len(names) > 12 else '') if names else '所选项目'
    files = summary.get('fileCount')
    if type(files) is not int:
        files = int(summary.get('count', 0) or 0)
    folders = summary.get('folders')
    folders = int(folders) if type(folders) is int else 0
    dir_count = summary.get('dirCount')
    size_text = _format_bytes_zh(summary.get('bytes', 0) or 0)
    head = f'普通文件 {files} 个'
    if folders:
        head += f'、顶层文件夹 {folders} 个'
    if type(dir_count) is int and dir_count:
        head += f'（含目录共 {dir_count} 个）'
    lines = [
        f'将只读复制到工作区：{head}，共 {size_text}。保留文件夹内部目录层级。',
        f'所选项目：{shown}',
    ]
    if changed:
        lines.insert(0, '上次确认已失效，尚未复制。重新扫描发现属性时间变化，不能据此保证内容未变。不确定时请取消并检查原件。')
    skipped = summary.get('skippedCount')
    if type(skipped) is int and skipped > 0:
        lines.append(f'另有 {skipped} 个以“.”开头的隐藏项目将被跳过（不导入）。')
    budget = summary.get('maxImportBytes')
    if isinstance(budget, (int, float)) and budget > 0:
        lines.append(f'当前可导入约 {_format_bytes_zh(budget)}（已扣除磁盘安全余量）。')
    lines.append(
        '源文件只读复制，绝不修改、移动或删除；目录权限 0700、文件 0600；同名（含大小写或 Unicode 等价）一律不覆盖。\n'
        '拒绝符号链接/别名、硬链接、云端未下载占位文件、文件包及含控制字符名称；取消或失败仅撤回本次新建且已核对的副本。')
    alert.setInformativeText_('\n\n'.join(lines))
    alert.addButtonWithTitle_('取消')
    alert.addButtonWithTitle_('重新确认复制' if changed else '确认复制')
    return alert.runModal() == A.NSAlertSecondButtonReturn


def _run_export_open_panel():
    """NSOpenPanel choosing one external destination directory for finished results."""
    panel = A.NSOpenPanel.openPanel()
    panel.setTitle_('选择导出保存位置')
    panel.setMessage_(
        '导出已完成结果到此文件夹（保留内部目录层级，只读复制、不改动源结果）。'
        '同名项目一律拒绝、不覆盖也不自动改名；目标需保留至少 64 MiB 余量且不能位于站内目录。')
    panel.setPrompt_('导出到这里')
    panel.setCanChooseFiles_(False)
    panel.setCanChooseDirectories_(True)
    panel.setAllowsMultipleSelection_(False)
    panel.setResolvesAliases_(False)
    panel.setTreatsFilePackagesAsDirectories_(False)
    panel.setShowsHiddenFiles_(False)
    if panel.runModal() != A.NSModalResponseOK:
        return None
    return paths_from_urls(list(panel.URLs() or ()))


def _confirm_export(summary):
    """Modal NSAlert confirming target directory, item list and non-overwrite rules."""
    alert = A.NSAlert.alloc().init()
    alert.setAlertStyle_(A.NSAlertStyleInformational)
    alert.setMessageText_('确认导出所选已完成结果？')
    target_dir = str(summary.get('targetDir') or '所选目录')
    names = [str(x) for x in (summary.get('names') or ())]
    count = summary.get('count')
    if type(count) is not int:
        count = len(names)
    shown = '、'.join(names[:10]) + (f' 等 {len(names)} 项' if len(names) > 10 else '') if names else '所选结果'
    total_files = summary.get('totalFiles')
    files_text = f'{int(total_files)} 个文件' if type(total_files) is int else '结果文件'
    raw_bytes = summary.get('bytes')
    if not isinstance(raw_bytes, (int, float)):
        raw_bytes = summary.get('totalBytes', 0)
    size_text = _format_bytes_zh(raw_bytes or 0)
    alert.setInformativeText_(
        f'导出位置：\n{target_dir}\n\n'
        f'将导出 {count} 项（{files_text}，约 {size_text}）：\n{shown}\n\n'
        '• 保留内部目录层级，只读复制；站内原结果与接管状态保持不变。\n'
        '• 绝不覆盖：目标中已有同名（含大小写或 Unicode 等价）项目会直接拒绝，不合并、不自动改名。\n'
        '• 目标卷须保留至少 64 MiB 安全余量，空间不足会在写入前拒绝。\n'
        '• 取消或失败仅撤回本次新建且核对过的副本与空目录；若回滚不完整会标记 review 并列出剩余路径，请人工核对，切勿直接重试。')
    alert.addButtonWithTitle_('取消')
    alert.addButtonWithTitle_('确认导出')
    return alert.runModal() == A.NSAlertSecondButtonReturn


class ArcaBridge(F.NSObject, protocols=[objc.protocolNamed('WKScriptMessageHandler')]):
    def init(self):
        self = objc.super(ArcaBridge, self).init()
        if self is not None:
            self.picker = None
            self.importer = None
            self.exporter = None
            self.revealed_paths = {}
            self.export_ids = set()
        return self

    @objc.python_method
    def _track_export(self, method, params, result):
        if not isinstance(result, dict):
            return
        if method == 'exportLocal' and result.get('started'):
            eid = result.get('exportId')
            if isinstance(eid, str) and eid:
                if len(self.export_ids) >= 128:
                    self.export_ids.clear()
                self.export_ids.add(eid)
        if method not in ('exportStatus', 'exportResult'):
            return
        eid = params.get('exportId') if isinstance(params, dict) else None
        if not isinstance(eid, str) or eid not in self.export_ids:
            return
        res = result.get('result') if isinstance(result.get('result'), dict) else result
        if not isinstance(res, dict) or res.get('state') != 'done':
            return
        candidates = [p for p in (res.get('paths') or ()) if isinstance(p, str) and p]
        target_dir = res.get('targetDir')
        if isinstance(target_dir, str) and target_dir:
            candidates.append(target_dir)
        for path in candidates:
            if len(path) > 4096 or not os.path.isabs(path):
                continue
            try:
                canonical = str(Path(path).resolve())
            except OSError:
                continue
            self.revealed_paths[canonical] = True
        while len(self.revealed_paths) > 512:
            self.revealed_paths.pop(next(iter(self.revealed_paths)))

    @objc.python_method
    def _reveal_path(self, params, view):
        if (type(params) is not dict or set(params) != {'path'}
                or type(params.get('path')) is not str or not params['path']
                or len(params['path']) > 4096 or '\x00' in params['path']):
            return {'ok': False, 'code': 'params', 'error': '路径参数无效'}
        host = view.drop_host
        if host is None or not getattr(host, 'visible', False):
            return {'ok': False, 'code': 'hidden', 'error': '原生窗口未显示时不能在访达中定位'}
        try:
            canonical = str(Path(params['path']).resolve())
        except OSError:
            return {'ok': False, 'code': 'path', 'error': '无法核对目标路径'}
        if canonical in self.revealed_paths:
            try:
                A.NSWorkspace.sharedWorkspace().activateFileViewerSelectingURLs_(
                    [F.NSURL.fileURLWithPath_(canonical)])
                return {'ok': True, 'path': canonical}
            except Exception:
                return {'ok': False, 'code': 'reveal', 'error': '访达未能定位该路径（文件可能已移动或删除）'}
        scope = view.scope
        if scope is not None:
            try:
                output = scope.current_output()
                if (output is not None and canonical != str(Path(output).resolve())
                        and Path(canonical).parent == Path(output).resolve()
                        and scope.identity_of(canonical, directory=False)):
                    if host._import_busy():
                        return {'ok': False, 'code': 'busy', 'error': '任务或导入进行中，请稍后再显示本次输出文件'}
                    A.NSWorkspace.sharedWorkspace().activateFileViewerSelectingURLs_(
                        [F.NSURL.fileURLWithPath_(canonical)])
                    return {'ok': True, 'path': canonical}
            except OSError:
                pass
            except Exception:
                return {'ok': False, 'code': 'reveal', 'error': '访达未能定位该路径'}
        return {'ok': False, 'code': 'forbidden', 'error': '只能定位本次输出文件或本次会话已完成的导出结果'}

    def userContentController_didReceiveScriptMessage_(self, controller, message):
        view = message.webView()
        frame = message.frameInfo()
        if (not view or not view.endpoint or not view.URL() or view.URL().absoluteString() != view.endpoint
                or not frame.isMainFrame() or frame.request().URL().absoluteString() != view.endpoint
                or not isinstance(message.body(), str) or len(message.body()) > 8192):
            return
        try:
            request = json.loads(message.body())
        except (ValueError, RecursionError):
            return
        if (not isinstance(request, dict) or set(request) != {'id','method','params'}
                or type(request['id']) is not str or not re.fullmatch(r'r[0-9]{1,16}', request['id'])):
            return
        result = {'ok': False}
        method = request.get('method')
        params = request.get('params')
        if method == 'dragPaths' and params == {}:
            paths = [path for path, stamp in view.preview]
            if view.preview != _selection(view.scope, paths):
                view.draggingExited_(None)
                paths = []
            result = {'paths': paths}
        elif method in ('pick', 'choose') and self.picker:
            result = self.picker.request(method, params)
        elif method in ('localImportInfo', 'importLocal'):
            importer = getattr(self, 'importer', None)
            if importer is not None:
                result = importer.request(method, params)
            else:
                result = {'ok': False, 'code': 'unavailable',
                          'error': '本机文件导入不可用', 'visible': False}
        elif method == 'reveal':
            result = self._reveal_path(params, view)
        elif method == 'open':
            result = {'ok': False, 'code': 'unsupported',
                      'error': '受保护工作区不支持直接打开文件，请导出后在访达中核对。'}
        elif method in EXPORT_BRIDGE_METHODS:
            try:
                exporter = getattr(self, 'exporter', None)
                if exporter is None or type(params) is not dict:
                    result = {'ok': False, 'code': 'unavailable',
                              'error': '结果导出不可用（仅原生离线窗口且导出模块就绪时可用）'}
                elif method == 'exportLocal':
                    ids = params.get('jobIds')
                    if (set(params) != {'jobIds'} or type(ids) is not list
                            or not 1 <= len(ids) <= 32
                            or not all(type(x) is str and x and len(x) <= 256 for x in ids)
                            or len(set(ids)) != len(ids)):
                        result = {'ok': False, 'code': 'params', 'error': '导出项目参数无效'}
                    else:
                        result = exporter.request(method, params)
                else:
                    eid = params.get('exportId')
                    if set(params) - {'exportId'} or ('exportId' in params and (type(eid) is not str or not eid)):
                        result = {'ok': False, 'code': 'params', 'error': '导出编号参数无效'}
                    else:
                        result = exporter.request(method, params)
                self._track_export(method, params, result)
            except Exception:
                result = {'ok': False, 'code': 'error', 'error': '导出请求未完成，请稍后重试'}
        try:
            encoded = json.dumps(result)
        except (TypeError, ValueError):
            encoded = json.dumps({'ok': False, 'error': '返回结果格式异常'})
        view.send('window.__arcaReply(%s, %s)' % (json.dumps(request['id']), encoded))


class HiddenHost:
    def __init__(self, service, *, request_stop=None):
        if type(service) is not LeasedService or service.lease.state != 'running':
            raise ValueError('running isolated service required')
        service.lease.check()
        if not F.NSThread.isMainThread():
            raise RuntimeError('main thread required')
        service.ctx.settings.patch({'checkEngineUpdates': False, 'checkAppUpdates': False})
        app = A.NSApplication.sharedApplication()
        self.visible = sys.argv[1:] == ['--window']
        policy = A.NSApplicationActivationPolicyRegular if self.visible else A.NSApplicationActivationPolicyProhibited
        app.setActivationPolicy_(policy)
        rules = _local_rules(service.server.port)
        rect = F.NSMakeRect(0, 0, 1040, 760)
        self.window = A.NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, (A.NSWindowStyleMaskTitled | A.NSWindowStyleMaskClosable |
                   A.NSWindowStyleMaskResizable | A.NSWindowStyleMaskMiniaturizable) if self.visible else 0,
            A.NSBackingStoreBuffered, False)
        self.window.setReleasedWhenClosed_(False)
        config = W.WKWebViewConfiguration.alloc().init()
        config.setWebsiteDataStore_(W.WKWebsiteDataStore.nonPersistentDataStore())
        self.controller = config.userContentController()
        self.controller.addContentRuleList_(rules)
        self.bridge = ArcaBridge.alloc().init()
        self.controller.addScriptMessageHandler_name_(self.bridge, 'arca')
        self.view = view = ArcaDropView.alloc().initWithFrame_configuration_(rect, config)
        view.preview = ()
        view.scope = service.ctx.offline.scope if service.ctx.offline is not None else None
        self.bridge.picker = LocalPicker(view.scope)
        self._service = service
        self.importer = LocalImportSession(
            view.scope, visible=self.visible,
            open_panel=_run_open_panel, confirm=_confirm_import,
            is_busy=self._import_busy)
        self.bridge.importer = self.importer
        self.exporter = LocalExportSession(
            view.scope, visible=self.visible,
            open_panel=_run_export_open_panel, confirm=_confirm_export,
            is_busy=self._export_busy, session=service.ctx.session)
        self.bridge.exporter = self.exporter
        view.endpoint = f'http://127.0.0.1:{service.server.port}/?t={service.ctx.token}'
        view.unregisterDraggedTypes()
        self.drop_pending = None
        view.drop_host = self if self.visible else None
        if self.visible:
            view.registerForDraggedTypes_(['public.file-url'])
        self.window.setContentView_(view)
        self.delegate = ArcaDelegate.alloc().init()
        self.delegate.ctx = self
        self.web = view
        self.menu = build_menu('Arca', self.delegate)
        view.loadRequest_(F.NSURLRequest.requestWithURL_(F.NSURL.URLWithString_(view.endpoint)))
        self.application = None
        if request_stop is not None:
            if app.delegate() is not None or not callable(request_stop):
                raise RuntimeError('isolated application delegate required')
            self.delegate.request_stop = request_stop
            self.application = app
            self.window.setDelegate_(self.delegate)
            app.setDelegate_(self.delegate)
        if self.visible:
            self.window.setTitle_('Arca 1.4.0 · 受保护工作区')
            self.window.setContentMinSize_(F.NSMakeSize(820, 600))
            self.window.center()
            quit_item = _item('退出受保护工作区', 'terminate:', 'q')
            self.menu.itemAtIndex_(0).submenu().addItem_(quit_item)
            file_menu = NSMenu.alloc().initWithTitle_('文件')
            menu_rows = [
                ('导入文件或文件夹…', 'importToStation:', 'i', (1 << 20) | (1 << 17)),
                ('仅导入文件…', 'importFilesOnly:', '', 0),
                ('导入文件夹…', 'importFolderOnly:', '', 0),
                None,
                ('导出已完成结果到所选位置…', 'exportResults:', '', 0),
                None,
                ('在访达中显示本次输出', 'revealMeridian:', 'r', (1 << 20) | (1 << 17)),
            ]
            for row in menu_rows:
                if row is None:
                    file_menu.addItem_(NSMenuItem.separatorItem())
                    continue
                label, action, key, mask = row
                item = _item(label, action, key, mask if mask else None)
                item.setTarget_(self.delegate)
                file_menu.addItem_(item)
            file_item = NSMenuItem.alloc().init()
            file_item.setSubmenu_(file_menu)
            self.menu.insertItem_atIndex_(file_item, 1)
            window_menu = NSMenu.alloc().initWithTitle_('窗口')
            window_menu.addItem_(_item('关闭窗口', 'performClose:', 'w'))
            window_menu.addItem_(_item('最小化', 'performMiniaturize:', 'm'))
            parent = NSMenuItem.alloc().init()
            parent.setSubmenu_(window_menu)
            self.menu.addItem_(parent)
            app.setMainMenu_(self.menu)
            app.finishLaunching()

    def _import_busy(self):
        if not self.visible or self.importer is None or self._service is None:
            return True
        win = self.window
        if win is None or not win.isVisible() or win.isMiniaturized():
            return True
        if win.attachedSheet() is not None:
            return True
        service = self._service
        try:
            if service.lease.state != 'running' or getattr(service.ctx, 'headless', True):
                return True
            session = getattr(service.ctx, 'session', None)
            if session is not None and hasattr(session, 'call'):
                snap = session.call('jobs_snapshot')
            else:
                manager = service.ctx.manager
                snap = manager.jobs_snapshot()
            if not isinstance(snap, dict):
                return True
            if (int(snap.get('active', 0) or 0) > 0
                    or bool(snap.get('recoveryHold'))
                    or bool(snap.get('queuePaused'))):
                return True
        except Exception:
            return True  # fail shut when busy state cannot be verified
        return False

    def _export_busy(self):
        """Host gate for export panel/copy; worker thread never calls this."""
        if not self.visible or self.exporter is None or self._service is None:
            return True
        win = self.window
        if win is None or not win.isVisible() or win.isMiniaturized():
            return True
        if win.attachedSheet() is not None:
            return True
        service = self._service
        try:
            if service.lease.state != 'running' or getattr(service.ctx, 'headless', True):
                return True
            session = getattr(service.ctx, 'session', None)
            if session is not None and hasattr(session, 'call'):
                snap = session.call('jobs_snapshot')
            else:
                manager = service.ctx.manager
                snap = manager.jobs_snapshot() if manager is not None else None
            if not isinstance(snap, dict):
                return True
            if (int(snap.get('active', 0) or 0) > 0
                    or bool(snap.get('recoveryHold'))):
                return True
        except Exception:
            return True
        return False

    def pump(self):
        with objc.autorelease_pool():
            self._pump_once()

    def _pump_once(self):
        event = self.application.nextEventMatchingMask_untilDate_inMode_dequeue_(
            A.NSEventMaskAny, F.NSDate.dateWithTimeIntervalSinceNow_(0.03), F.NSDefaultRunLoopMode, True)
        if event is not None:
            self.application.sendEvent_(event)
        self.application.updateWindows()
        if self.drop_pending is not None:
            paths, self.drop_pending = self.drop_pending, None
            # A drop offers a batch, never authority to copy it. Use the same
            # confirmation and guarded commit as the picker, outside drag tracking.
            drop = LocalImportSession(self.view.scope, visible=self.visible,
                        open_panel=lambda *args, **kwargs: list(paths), confirm=_confirm_import,
                        is_busy=self._import_busy)
            try:
                result = drop.request('importLocal', {})
                if result.get('code') == 'review':
                    self.view.send("toast('导入状态待核对。请暂停操作，保留工作区和源文件，勿重试。','err')")
                elif not result.get('ok'):
                    msg = str(result.get('error') or '未导入。请检查文件类型、名称和动态额度，或改用本机导入。')
                    self.view.send('toast(%s,\'err\')' % json.dumps(msg, ensure_ascii=True))
                elif result.get('cancelled'):
                    self.view.send("toast('已取消拖入，未复制文件。','info')")
                else:
                    imported = [p for p in (result.get('paths') or ()) if isinstance(p, str)]
                    self.view.send(
                        "toast('已只读复制到工作区，正在核对并加入列表…','ok');"
                        "window.ArcaLocalActions&&window.ArcaLocalActions.addImported(%s);"
                        % json.dumps(imported, ensure_ascii=True))
            finally:
                drop.close()

    def close(self):
        exporter, self.exporter = getattr(self, 'exporter', None), None
        self.bridge.exporter = None
        if self.application is not None:
            self.window.setDelegate_(None)
            if self.application.delegate() == self.delegate:
                self.application.setDelegate_(None)
            self.application = None
        self.view.endpoint = None
        self.view.preview = ()
        self.drop_pending = None
        self.view.drop_host = None
        self.view.scope = None
        self.bridge.picker = None
        self._service = None
        if self.importer is not None:
            self.importer.close()
            self.importer = None
        self.bridge.importer = None
        if exporter is not None:
            try:
                exporter.close(timeout=2.0)
            except TypeError:
                exporter.close()
            except Exception:
                pass
        self.view.stopLoading()
        self.delegate.ctx = None
        self.menu = None
        self.controller.removeScriptMessageHandlerForName_('arca')
        self.window.close()


def run(argv):
    """Release launcher ABI. Only the provisioned, offline I01 profile is supported."""
    from .launch import launch
    if not all(Path(m.__file__).resolve().is_relative_to(BRIDGE) for m in (A, F, W, objc)):
        raise SystemExit('unverified PyObjC location')
    with objc.autorelease_pool():
        launch(argv, HiddenHost, F)
