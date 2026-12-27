"""Standalone AppKit recovery, deliberately separate from the server and live lease."""
from argparse import Namespace
import json
from pathlib import Path
from queue import SimpleQueue, Empty
from threading import Thread

import AppKit as A
import Foundation as F
import objc

from . import recovery_cli as cli


LABELS = {'preview': '核对现场', 'export': '另存保全副本', 'preview-copy': '复核副本',
          'keep-originals': '保留原件和暂存文件', 'forward': '保留旧件并安装新归档'}
NOTICE = '本工具不会重跑原任务。只有确认写入停止、明确文件归属时才继续；否则请关闭并保留现场。'


def describe(doc):
    lines = ['事务：' + doc['transaction'], doc['notice']]
    if 'pendingDeliveries' in doc:
        lines += [doc['warning'], '关联票据：' + '、'.join(json.dumps(t['id']) for t in doc['pendingDeliveries'])]
    if 'target' in doc:
        lines += ['目标：' + json.dumps(doc['target'], ensure_ascii=True),
                  f"阶段：{doc['phase']}    代次：{doc['generation']}    共 {doc['bytes']} 字节",
                  '清单：' + (doc['receipt'] or '当前阶段无活动清单'), '核对摘要：' + doc['digest']]
        if doc['resume']:
            lines.append('上次人工操作曾中断。须按当前现场重新确认。')
    if 'copy' in doc:
        lines.append('保全副本：' + str(Path.home() / doc['copy']))
    if doc.get('next') == 'forward':
        lines.append('确认后将保留旧件并完成新归档安装。请先自行检查副本内容。')
    elif doc.get('next') == 'keep-originals':
        lines.append('确认后原件留在原处，暂存文件单独保留，不发布。')
    elif 'decision' in doc:
        lines.append('已执行：' + LABELS[doc['decision']] + '。请关闭窗口后另行启动应用。')
    for src, (dest, stamp) in sorted(doc.get('members', {}).items()):
        # Quote control characters and direction overrides, not just newlines.
        lines.extend(['', json.dumps(src) + ' → ' + json.dumps(dest), f'{stamp[2]} 字节    SHA-256: {stamp[-1]}'])
    return '\n'.join(lines)


class Controller(F.NSObject):
    @objc.python_method
    def setup(self, legacy, kind=None):
        cli.require(F.NSThread.isMainThread())
        cli.require(kind in (None, 'merge', 'install'))
        self.kind = kind
        self.labels = LABELS if not kind else {k: LABELS[k] for k in ('preview', 'export', 'preview-copy')}
        if kind:
            self.labels['close-record'] = '仅记录中断并保留全部现场'
        self.legacy = legacy
        self.pending = None
        self.completed = SimpleQueue()
        self.closed = False
        self.doc = None
        self.timer = None
        mask = A.NSWindowStyleMaskTitled | A.NSWindowStyleMaskClosable | A.NSWindowStyleMaskNonactivatingPanel
        panel = A.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            F.NSMakeRect(0, 0, 820, 560), mask, A.NSBackingStoreBuffered, False)
        self.window = panel
        panel.setReleasedWhenClosed_(False)
        title = {None: '覆盖恢复', 'merge': '解压合并中断', 'install': '归档安装中断'}[kind]
        panel.setTitle_('Arca · ' + title + '（隔离资料）')
        panel.setHidesOnDeactivate_(False)
        panel.setDelegate_(self)
        def add(view, x, y, width, height):
            view.setFrame_(F.NSMakeRect(x, y, width, height))
            panel.contentView().addSubview_(view)
            return view
        add(A.NSTextField.labelWithString_(NOTICE), 20, 514, 780, 26)
        scroll = add(A.NSScrollView.alloc().init(), 20, 147, 780, 360)
        scroll.setHasVerticalScroller_(True)
        text = A.NSTextView.alloc().initWithFrame_(F.NSMakeRect(0, 0, 755, 360))
        text.setEditable_(False)
        text.setRichText_(False)
        text.setVerticallyResizable_(True)
        text.textContainer().setWidthTracksTextView_(True)
        scroll.setDocumentView_(text)
        self.text = text
        self.stopped = add(A.NSButton.checkboxWithTitle_target_action_(
            '已独立确认应用、编码器及其他写入进程均已停止', self, 'changed:'), 20, 105, 765, 28)
        self.checked = add(A.NSButton.checkboxWithTitle_target_action_(
            '已核对保全副本、目标及全部分卷，接受下列操作', self, 'changed:'), 20, 76, 765, 28)
        if kind:
            self.checked.setTitle_('已独立核对保全副本，理解只记录中断，不恢复、交付或清理文件')
        self.cancel = add(A.NSButton.buttonWithTitle_target_action_('关闭并保留现场', self, 'dismiss:'), 16, 18, 175, 40)
        self.action = add(A.NSButton.buttonWithTitle_target_action_('', self, 'advance:'), 514, 18, 290, 40)
        self.render('preview', '请先核对本次中断涉及的文件和收据。\n资料：' + legacy.name)
        return self

    @objc.python_method
    def render(self, step, message):
        self.step = step
        self.text.setString_(message)
        self.text.scrollRangeToVisible_(F.NSMakeRange(0, 0))
        self.action.setTitle_(self.labels.get(step, '处理中…' if step == 'busy' else '无可执行操作'))
        for box in (self.stopped, self.checked):
            box.setState_(A.NSControlStateValueOff)
        self.stopped.setEnabled_(step in ('export', 'keep-originals', 'forward', 'close-record'))
        self.checked.setEnabled_(step in ('keep-originals', 'forward', 'close-record'))
        self.cancel.setEnabled_(step != 'busy')
        self.changed_(None)

    @objc.python_method
    def allowed(self):
        if self.closed or self.pending is not None or self.step not in self.labels:
            return False
        if self.step in ('preview', 'preview-copy'):
            return True
        return (self.stopped.state() == A.NSControlStateValueOn and
                (self.step == 'export' or self.checked.state() == A.NSControlStateValueOn))

    @objc.IBAction
    def changed_(self, sender):
        self.action.setEnabled_(self.allowed())

    @objc.IBAction
    def advance_(self, sender):
        if sender != self.action or not self.allowed():
            return
        step, doc = self.step, self.doc
        preview = step in ('preview', 'preview-copy')
        opts = Namespace(action='preview' if preview else step,
                         writers_stopped=not preview, confirm=None if preview else doc['digest'],
                         copy=None if step in ('preview', 'export') else doc['copy'])
        legacy, queue, kind = self.legacy, self.completed, self.kind
        def perform():
            try:
                if kind:
                    from .incident import advance
                    result = advance(legacy, kind, step, doc)
                else:
                    result = cli.execute(legacy, opts)
            except Exception as error:
                notice = cli.failure(error)[1]
                if kind and step == 'close-record':
                    from .launch import _recover
                    notice += '\n可能已记录中断。勿再次提交。只读查询：' + _recover(kind + '-status', legacy) + ' --copy ' + doc['copy']
                elif kind and step in ('export', 'preview-copy'):
                    notice += '\n副本可能不完整或与现场不符。不要删除或覆盖：' + doc['copy']
                queue.put((None, notice))
            else:
                queue.put((result, None))
        self.doc = None
        self.pending = Thread(target=perform, name='offline-review', daemon=False)
        self.render('busy', '正在' + self.labels[step] + '。请等待操作结束，不要关闭进程。')
        self.pending.start()
        self.timer = F.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            .04, self, 'poll:', None, True)

    @objc.IBAction
    def poll_(self, timer):
        if self.pending is None or timer != self.timer or self.pending.is_alive():
            return
        timer.invalidate()
        self.timer = None
        self.pending.join()
        self.pending = None
        try:
            doc, failure = self.completed.get_nowait()
            if not failure:
                if self.kind:
                    from . import incident
                    message = incident.describe(self.kind, doc)
                else:
                    message = describe(doc)
                self.doc = doc
                self.render(doc.get('next', 'done'), message)
                return
        except (Empty, KeyError, TypeError, ValueError, OSError):
            failure = cli.failure(None)[1]
        self.render('hold', failure)

    @objc.IBAction
    def dismiss_(self, sender):
        if not self.closed and self.pending is None:
            self.window.performClose_(sender)

    def windowShouldClose_(self, sender):
        return self.pending is None

    def windowWillClose_(self, notification):
        self.closed = True
        self.doc = None
        self.action.setEnabled_(False)


def display(app, controller):
    controller.window.center()
    controller.window.orderFrontRegardless()
    while not controller.closed or controller.pending is not None:
        event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(
            A.NSEventMaskAny, F.NSDate.dateWithTimeIntervalSinceNow_(.05), F.NSDefaultRunLoopMode, True)
        if event is not None:
            app.sendEvent_(event)
        app.updateWindows()


def present(legacy, kind=None):
    app = A.NSApplication.sharedApplication()
    cli.require(app.setActivationPolicy_(A.NSApplicationActivationPolicyAccessory))
    controller = Controller.alloc().init().setup(legacy, kind)
    try:
        display(app, controller)
    finally:
        controller.window.setDelegate_(None)
    # Dismissing a preview is not recovery. No automatic launch afterwards.
    if controller.step != 'done':
        raise SystemExit(5)
