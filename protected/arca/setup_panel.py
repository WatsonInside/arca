"""Offline setup for the isolated resource host. No startup, repair or fallback."""
import hashlib
import re
from queue import SimpleQueue, Empty
from threading import Thread

import AppKit as A
import Foundation as F
import objc

from . import compat, first_run, profile
from .layout import private, require

HOLD = '无法确认资料是否完整。请保留原件和全部现场，勿重复复制或新建。请联系维护者核对。'
BUSY = '资料正在使用。请先关闭写入程序，再重新核对。若有中断痕迹，请保留全部现场。'
POINT_NOTE = ('冷备份/恢复提示：从冷备份恢复只接受 Data 完全为空的新站点。'
              '若目标是恢复备份，请勿在本站点新建空资料或复制来源（都会占用 Data 使恢复被拒），'
              '请点下方“冷备份 / 从备份恢复…”或运行 checkpoint panel。')


def catalog(root):
    require(root == profile.root())
    stat = private(root)
    names = []
    for p in root.iterdir():
        require(len(names) < 64 and re.fullmatch('donor-[0-9a-f]{32}', p.name))
        private(p)
        names.append(p.name)
    return stat.st_dev, stat.st_ino, tuple(sorted(names))


def inspect_choice(root, initial, name):
    require(catalog(root) == initial)
    if name is None:
        require(not initial[2])
        return None, ('没有检测到来源。将新建一套独立的空资料，不会查找或读取旧资料。\n'
                      '注意：新建空资料会占用本站点 Data，此后无法在此从冷备份恢复；'
                      '若你本意是从冷备份恢复，请取消并改用下方“冷备份 / 从备份恢复…”。')
    require(name in initial[2])
    summary = compat.preview(root/name)
    encoded = compat.encode(summary)
    notice = (f'来源：{name}\n{first_run.NOTICE}\n'
              f"历史 {summary['rows']} 条，跳过设置 {summary['skipped_settings']} 项，未读 {summary['unread_entries']} 项。"
              '\n不复制已存口令、重试请求或诊断文字。\n核对摘要：' + hashlib.sha256(encoded).hexdigest())
    return encoded, notice


def commit(root, initial, name, reviewed):
    require(catalog(root) == initial)
    if name is None:
        require(not initial[2] and reviewed is None)
        first_run.create_empty(root)
    else:
        require(name in initial[2] and type(reviewed) is bytes)
        first_run.select(root, name, reviewed=reviewed)
    home = first_run.selected_home(root)
    if name is not None:
        require(home.name == 'legacy-' + name[6:])
    return None, '已完成首次设置。尚未启动服务，请关闭此窗口后另行启动。'


class SetupController(F.NSObject):
    @objc.python_method
    def setup(self, root):
        require(F.NSThread.isMainThread())
        self.root = root
        self.closed = False
        self.switch_to_point = False
        self.pending = self.timer = self.reviewed = self.source = None
        self.completed = SimpleQueue()
        mask = A.NSWindowStyleMaskTitled | A.NSWindowStyleMaskClosable | A.NSWindowStyleMaskNonactivatingPanel
        self.window = w = A.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            F.NSMakeRect(0, 0, 760, 365), mask, A.NSBackingStoreBuffered, False)
        w.setTitle_('Arca · 首次设置（隔离资料）')
        w.setReleasedWhenClosed_(False)
        w.setDelegate_(self)
        def add(view, frame):
            view.setFrame_(F.NSMakeRect(*frame))
            w.contentView().addSubview_(view)
            return view
        self.choices = add(A.NSPopUpButton.alloc().initWithFrame_pullsDown_(F.NSZeroRect, False), (18, 307, 724, 36))
        self.choices.setTarget_(self)
        self.choices.setAction_('changed:')
        self.text = add(A.NSTextField.wrappingLabelWithString_(''), (24, 155, 710, 140))
        self.stopped = add(A.NSButton.checkboxWithTitle_target_action_('已停止旧版及其他写入程序', self, 'changed:'), (22, 120, 710, 26))
        self.accept = add(A.NSButton.checkboxWithTitle_target_action_('已核对上述选择，同意仅执行这一次操作', self, 'changed:'), (22, 88, 710, 26))
        self.cancel = add(A.NSButton.buttonWithTitle_target_action_('取消', self, 'dismiss:'), (16, 20, 160, 40))
        self.action = add(A.NSButton.buttonWithTitle_target_action_('核对', self, 'advance:'), (492, 20, 250, 40))
        self.pointAction = add(A.NSButton.buttonWithTitle_target_action_(
            '冷备份 / 从备份恢复…', self, 'point:'), (184, 20, 300, 40))
        try:
            self.initial = catalog(root)
        except Exception:
            self.initial = None
            self.render('hold', HOLD)
        else:
            names = self.initial[2]
            self.choices.addItemsWithTitles_(['请选择资料来源', *names] if names else ['新建独立空资料'])
            base_notice = first_run.NOTICE if names else '先核对，再明确确认。取消不会创建资料。'
            self.render('preview', base_notice + '\n' + POINT_NOTE)
        return self

    @objc.python_method
    def render(self, state, text):
        self.step = state
        self.text.setStringValue_(text)
        self.choices.setEnabled_(state == 'preview' and bool(self.initial[2]))
        for box in (self.stopped, self.accept):
            box.setState_(A.NSControlStateValueOff)
            box.setEnabled_(state == 'confirm')
        self.cancel.setEnabled_(state != 'busy')
        self.cancel.setTitle_('关闭并保留现场' if state in ('done','hold') else '取消')
        self.pointAction.setEnabled_(state in ('preview', 'confirm') and not self.closed and self.pending is None)
        self.action.setTitle_({'preview':'核对选择','confirm':'确认复制一次' if self.source else '确认新建空资料',
                              'busy':'正在处理…'}.get(state, '无可执行操作'))
        self.changed_(None)

    @objc.python_method
    def allowed(self):
        if self.closed or self.pending is not None or self.step not in ('preview','confirm'):
            return False
        if self.initial[2] and self.choices.indexOfSelectedItem() < 1:
            return False
        if self.step == 'preview':
            return True
        return (self.stopped.state() == self.accept.state() == A.NSControlStateValueOn and
                (not self.initial[2] or self.choices.titleOfSelectedItem() == self.source))

    @objc.IBAction
    def changed_(self, sender):
        self.action.setEnabled_(self.allowed())

    @objc.IBAction
    def advance_(self, sender):
        if sender != self.action or not self.allowed():
            return
        initial, root = self.initial, self.root
        preview = self.step == 'preview'
        if preview:
            self.source = str(self.choices.titleOfSelectedItem()) if initial[2] else None
        name, reviewed, queue = self.source, self.reviewed, self.completed
        self.reviewed = None
        def work():
            try:
                result = inspect_choice(root, initial, name) if preview else commit(root, initial, name, reviewed)
                queue.put(('confirm' if preview else 'done', *result))
            except BlockingIOError:
                queue.put(('hold', None, BUSY))
            except Exception:
                queue.put(('hold', None, HOLD))
        self.pending = Thread(target=work, name='offline-setup', daemon=False)
        self.render('busy', '正在核对资料，请勿退出。')
        self.timer = F.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(.04, self, 'poll:', None, True)
        self.pending.start()

    @objc.IBAction
    def poll_(self, timer):
        if timer != self.timer or self.pending is None or self.pending.is_alive():
            return
        timer.invalidate()
        self.timer = None
        self.pending.join()
        self.pending = None
        try:
            state, self.reviewed, message = self.completed.get_nowait()
        except Empty:
            state, self.reviewed, message = 'hold', None, HOLD
        self.render(state, message)

    @objc.IBAction
    def dismiss_(self, sender):
        if not self.closed and self.pending is None:
            self.window.performClose_(sender)

    @objc.IBAction
    def point_(self, sender):
        if (sender != self.pointAction or not self.pointAction.isEnabled()
                or self.pending is not None or self.closed):
            return
        self.switch_to_point = True
        self.window.performClose_(sender)

    def windowShouldClose_(self, sender):
        return self.pending is None

    def windowWillClose_(self, notification):
        self.closed = True
        self.reviewed = None
        self.action.setEnabled_(False)
        self.pointAction.setEnabled_(False)


def display(app, controller):
    from .recovery_panel import display as loop
    loop(app, controller)


def present(root):
    app = A.NSApplication.sharedApplication()
    require(app.setActivationPolicy_(A.NSApplicationActivationPolicyAccessory))
    controller = SetupController.alloc().init().setup(root)
    try:
        display(app, controller)
    finally:
        controller.window.setDelegate_(None)
    if controller.switch_to_point:
        from . import point_panel
        point_panel.present(root)
        return
    if controller.step != 'done':
        raise SystemExit(5)
