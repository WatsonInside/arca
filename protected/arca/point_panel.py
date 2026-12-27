"""Human cold backup/restore panel. Never starts, resumes or retries the service.

Cold backup reads only an already selected profile while writers are stopped.
Cold restore writes only into a completely empty Data directory and requires the
operator's independent digest, never one prefilled from the backup directory.
All operations go through checkpoint.operate (per-step nonblocking station lock);
a failed attempt ends in a non-retryable hold that preserves the scene.
"""
import errno
import os
from queue import SimpleQueue, Empty
import re
import stat
from threading import Thread

import AppKit as A
import Foundation as F
import objc

from . import checkpoint, first_run
from .layout import private, require

BACKUP_LABEL = '备份当前站点（冷备份）'
RESTORE_LABEL = '从备份恢复到空站点'
POINT_PLACEHOLDER = '请选择备份编号（point-…）'
DIGEST_PLACEHOLDER = '粘贴另行保管的 64 位摘要（SHA-256）'

HOLD = '无法确认备份或当前资料的一致性。未继续执行写入；请保留原资料、已有备份与全部现场，核对后另行处理，勿覆盖或清理现场。'
BUSY = '资料正在使用或另一备份/核对操作正在进行。请关闭本窗口并保留现场，先退出所有相关写入程序，稍后另行打开；请勿并行重试。'
SPACE = ('可用磁盘空间不足，备份或恢复未完成。请保留原资料、原备份与全部残件，'
         '勿删除标记、清理现场或在原站点重试；待核对空间后另选全新空站点处理。')
CHECK_HOLD = ('备份核对未通过：可能备份损坏、编号与内容不符，或输入的摘要不是该备份的独立摘要。'
              '尚未向当前站点 Data 写入任何资料。请与另行保管的 64 位摘要逐位核对'
              '（备份目录内的清单或收据不能替代独立摘要）；仍不符请保留全部现场并停止。')
RESTORE_HOLD = ('恢复未完成或结果未能确认。本站点可能残留部分恢复内容：请保留整个站点全部现场，'
                '切勿在此继续写入、启动服务、删除文件或重试恢复。请核对原备份与独立摘要后，另选一个全新空站点重新操作。')
PARTIAL = ('当前站点存在未完成的选择或恢复痕迹（如选择未决标记、已开始标记或缺失选定记录）。'
           '本站点不能再用于冷备份或冷恢复，也不可删除标记强行清空。'
           '请保留全部现场；核对原备份与独立摘要后，另选全新空站点。')
UNSELECTED = ('受保护工作区既没有已选定并封存的资料，Data 也不为空。'
              '面板不会据此猜测意图，冷备份与冷恢复均已禁用。'
              '若要恢复冷备份，请另选全新的空工作区。'
              '切勿删除现有来源或文件来强行腾出空目录。')
BACKUP_UNAVAILABLE = ('当前站点没有已选定并封存的资料，不能冷备份。'
                      '若要从备份恢复，请在上方选择“从备份恢复到空站点”（仅限 Data 完全为空的站点）；'
                      '若要做首次设置，请关闭本窗口后使用 setup。')

BOX_TITLES = {
    'backup-confirm': (
        '已退出所有写入程序（应用、编码器及其他进程），确认当前无人写入资料',
        '已另行记录上方核对摘要，理解备份不含口令库且不自动执行任何任务',
    ),
    'restore-confirm': (
        '已确认所有相关程序退出，且本站点 Data 完全为空、不覆盖现有资料',
        '已从独立记录核对上述摘要一致，理解不自动重试且待交付须人工核对',
    ),
}
ACTION_TITLES = {
    'backup-intro': '核对当前快照',
    'backup-confirm': '确认备份一次',
    'restore-input': '核对备份与摘要',
    'restore-confirm': '确认恢复到空站点',
    'busy': '正在处理…',
    'done': '已完成，请关闭窗口',
}


def parse_digest(value):
    """Normalize outer whitespace and hex case of a user-supplied 64-hex digest."""
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return text if re.fullmatch(checkpoint.HASH, text) else None


def discover_points(station):
    """List checkpoint point-* directory names only; never read backup contents."""
    private(station)
    names = set()
    for entry in station.iterdir():
        mode = entry.lstat().st_mode
        if re.fullmatch(checkpoint.CODE, entry.name) and stat.S_ISDIR(mode):
            names.add(entry.name)
    return tuple(sorted(names))


def overview_ok(result):
    return (type(result) is dict
            and all(type(result.get(k)) is int and result[k] >= 0
                    for k in ('history', 'overflow', 'pending', 'files', 'bytes'))
            and isinstance(result.get('digest'), str)
            and re.fullmatch(checkpoint.HASH, result['digest']) is not None
            and isinstance(result.get('notice'), str))


def overview_text(result):
    return (f"历史 {result['history']} 条，溢出历史 {result['overflow']} 条，待交付 {result['pending']} 项。\n"
            f"文件 {result['files']} 个，合计 {result['bytes']} 字节。")


def backup_intro_text():
    return (
        '冷备份（先只读核对，再一次写入）的对象：本站点已选定并封存的资料。\n'
        '1. 开始前必须先退出本应用、编码器及其他写入进程。面板每一步都使用非阻塞独占站点锁，'
        '若资料正在使用会直接提示占用并停止，不会排队等待或强行写入。\n'
        '2. 点击“核对当前快照”只做只读预览，不创建备份；核对后须把 64 位摘要另行记录到独立位置，'
        '再勾选两项确认才会执行一次备份。\n'
        '3. 备份写入 Data 同级目录下的 point-… 文件夹（绝不放进 Data），不改动原资料与旧来源；'
        '备份不含口令库、已存口令、旧版原件或临时会话。\n'
        '4. 本面板绝不启动服务、不联网、不自动重试历史任务。若要恢复备份，请在上方切换到'
        '“从备份恢复到空站点”（仅限 Data 完全为空的站点）。'
    )


def backup_confirm_text(result):
    return (
        '只读核对完成（尚未写入任何备份）。请先把下方 64 位核对摘要另行保存到与备份分开的位置：\n'
        f"核对摘要：{result['digest']}\n"
        f"{overview_text(result)}\n\n"
        '下一步点击“确认备份一次”将创建一个新的 point-… 冷备份：不覆盖已有备份、不改动原资料、不启动服务。\n'
        '日后恢复只能在另一处全新且 Data 完全为空的站点进行，并凭你独立保管的这个摘要核对；'
        '不能覆盖恢复到已有资料的站点。'
    )


def restore_input_text(codes, root_empty):
    if root_empty:
        head = '恢复前提已满足：本站点 Data 当前完全为空。恢复只写入本站点的全新身份，不覆盖现有资料，完成后也不自动启动服务。'
    else:
        head = ('【禁止在此站点恢复】当前站点 Data 非空（已有资料或来源文件）。冷恢复绝不覆盖现有数据，'
                '因此本站点上的核对与恢复按钮已禁用。切勿删除其中任何文件来强行清空；'
                '如确需恢复，请关闭本窗口，在另一处全新且 Data 完全为空的站点重新打开本面板。')
    lines = [
        head,
        '',
        '操作步骤（必须人工逐项完成）：',
        '1. 在左侧“备份编号”下拉框中主动选择一个 point-… 备份（面板默认停留在占位项，不替你预选任何备份）。'
        '备份文件夹须位于本站点 Data 的同级目录，不能放进 Data。vault-… 是整站保全目录，不是冷备份，不能在此恢复。',
        '2. 在右侧输入框粘贴你另行独立保管的 64 位摘要。本面板绝不从备份目录预填摘要：'
        '备份内的清单与完成收据只能自证一致，不能替代你独立保存的摘要。',
        '3. 点击“核对备份与摘要”做只读核对（不向 Data 写入）。核对一致后还须复核内容统计并勾选两项确认，才会执行一次恢复。',
        '',
        '边界说明：恢复不包含已存口令或口令库；历史中断可重试任务的请求已清除（绝不自动重试）；'
        '待交付文件按新路径重建收据，不等于已交付，首次启动后仍须人工核对。'
        '若恢复中途失败，本站点作废并保留全部残件现场，不可原地清理或续做，须换全新空站点。',
    ]
    if not codes:
        lines.append('当前提示：在本站点 Data 的同级目录下尚未发现任何 point-… 冷备份文件夹。'
                     '如需恢复，请先将完整备份文件夹以 0700 权限放到该位置（不要放进 Data），再关闭并重新打开本面板。')
    return '\n'.join(lines)


def restore_confirm_text(result, code, token):
    return (
        '只读核对通过：备份清单、各分块内容与收据均与你提供的独立摘要一致（尚未恢复，Data 仍未写入）。\n'
        f'备份编号：{code}\n'
        f'核对摘要：{token}\n'
        f'{overview_text(result)}\n\n'
        '确认恢复前请逐条理解：\n'
        '1. 摘要一致证明备份内容完整且匹配你另存的摘要；但若备份与摘要被同一人同时篡改替换，则无额外防伪保证。'
        '请勿把备份目录内文件里的摘要当作独立摘要。\n'
        '2. 仅恢复到当前 Data 完全为空的站点，使用全新实例与目录身份，不覆盖现有资料，原备份与旧站点保持不变。\n'
        '3. 恢复后不自动启动服务、不自动重试任何任务；待交付项仍须人工核对；不含口令库。\n'
        '4. 一旦恢复失败或中断，必须保留本站点全部残件与现场，不可清理或原地重试，只能另换全新空站点重来。\n\n'
        '请勾选下方两项确认后再点击“确认恢复到空站点”（按钮无回车快捷键，防误触）。'
    )


def saved_done_text(result):
    return (
        '冷备份已完成（尚未启动服务，不会自动运行任何任务）。\n'
        f"备份编号：{result['code']}\n"
        f"核对摘要：{result['digest']}\n"
        f"{overview_text(result)}\n\n"
        f"{result['notice']}\n"
        '请立即将备份编号与核对摘要记录到独立位置（与 point-… 备份文件夹分开保管），切勿只保存在备份目录内。\n'
        '日后恢复请在另一处全新且 Data 完全为空的站点打开本面板，选择“从备份恢复到空站点”。现在可关闭本窗口。'
    )


def restored_done_text(result, code, token):
    return (
        '冷恢复已完成并复核（尚未启动服务，不会自动运行任何任务）。\n'
        f'来源备份编号：{code}\n'
        f'核对摘要：{token}（与恢复前确认的独立摘要一致）\n'
        f"{overview_text(result)}\n\n"
        f"{result['notice']}\n"
        '请关闭本窗口。首次启动服务后请人工核对待交付文件与设置；历史中断任务不会自动重试，'
        '须核对输入、范围与目标后另建任务。原备份与旧站点均未改动。'
    )


class PointController(F.NSObject):
    @objc.python_method
    def setup(self, root):
        require(F.NSThread.isMainThread())
        self.root = root
        self.station = root.parent
        self.closed = False
        self.pending = self.timer = self.reviewed = self.outcome = None
        self.can_backup = False
        self.point_codes = ()
        self.completed = SimpleQueue()
        mask = A.NSWindowStyleMaskTitled | A.NSWindowStyleMaskClosable | A.NSWindowStyleMaskNonactivatingPanel
        self.window = w = A.NSPanel.alloc().initWithContentRect_styleMask_backing_defer_(
            F.NSMakeRect(0, 0, 880, 660), mask, A.NSBackingStoreBuffered, False)
        w.setTitle_('Arca · 冷备份与恢复（隔离资料）')
        w.setReleasedWhenClosed_(False)
        w.setHidesOnDeactivate_(False)
        w.setDelegate_(self)
        def add(view, frame):
            view.setFrame_(F.NSMakeRect(*frame))
            w.contentView().addSubview_(view)
            return view
        add(A.NSTextField.labelWithString_(
            '人工冷备份/冷恢复：绝不启动服务、不自动重试、不联网；核对摘要必须与备份分开保管。'), (20, 624, 840, 24))
        self.modes = add(A.NSPopUpButton.alloc().initWithFrame_pullsDown_(F.NSZeroRect, False), (20, 580, 420, 32))
        self.modes.addItemsWithTitles_([BACKUP_LABEL, RESTORE_LABEL])
        self.modes.setTarget_(self)
        self.modes.setAction_('changed:')
        self.points = add(A.NSPopUpButton.alloc().initWithFrame_pullsDown_(F.NSZeroRect, False), (20, 536, 300, 28))
        self.points.setTarget_(self)
        self.points.setAction_('changed:')
        self.digestField = add(A.NSTextField.alloc().initWithFrame_(F.NSZeroRect), (332, 536, 528, 28))
        self.digestField.setStringValue_('')
        self.digestField.setPlaceholderString_(DIGEST_PLACEHOLDER)
        self.digestField.setEditable_(True)
        self.digestField.setSelectable_(True)
        self.digestField.setContinuous_(True)
        self.digestField.setTarget_(self)
        self.digestField.setAction_('changed:')
        scroll = add(A.NSScrollView.alloc().initWithFrame_(F.NSZeroRect), (20, 206, 840, 316))
        scroll.setHasVerticalScroller_(True)
        scroll.setAutohidesScrollers_(True)
        text = A.NSTextView.alloc().initWithFrame_(F.NSMakeRect(0, 0, 815, 316))
        text.setEditable_(False)
        text.setSelectable_(True)
        text.setRichText_(False)
        text.setVerticallyResizable_(True)
        text.textContainer().setWidthTracksTextView_(True)
        scroll.setDocumentView_(text)
        self.text = text
        self.stopped = add(A.NSButton.checkboxWithTitle_target_action_('', self, 'changed:'), (20, 164, 840, 26))
        self.accept = add(A.NSButton.checkboxWithTitle_target_action_('', self, 'changed:'), (20, 130, 840, 26))
        self.cancel = add(A.NSButton.buttonWithTitle_target_action_('取消', self, 'dismiss:'), (16, 20, 190, 40))
        self.action = add(A.NSButton.buttonWithTitle_target_action_('核对', self, 'advance:'), (554, 20, 310, 40))
        self.action.setKeyEquivalent_('')

        try:
            private(root)
            private(self.station)
            entries = list(root.iterdir())
            require(len(entries) <= 256)
            has_started = os.path.lexists(root/'started')
            has_selection = os.path.lexists(root/'selection')
            pending_marker = os.path.lexists(root/'selection.pending')
            selected = False
            if has_selection and not pending_marker:
                try:
                    first_run.selected_home(root)
                    selected = True
                except Exception:
                    selected = False
            self.refresh_points(keep=None)
            if pending_marker or (not selected and (has_started or has_selection)):
                self.render('hold', PARTIAL)
            elif selected:
                self.can_backup = True
                self.modes.selectItemAtIndex_(0)
                self.render('backup-intro', backup_intro_text())
            elif not entries:
                self.modes.selectItemAtIndex_(1)
                self.render('restore-input', restore_input_text(self.point_codes, True))
            else:
                self.render('hold', UNSELECTED)
        except Exception:
            self.can_backup = False
            self.render('hold', HOLD)
        return self

    @objc.python_method
    def selected_code(self):
        try:
            if self.points.indexOfSelectedItem() < 1:
                return None
            value = self.points.titleOfSelectedItem()
            if value is None:
                return None
            code = str(value)
        except Exception:
            return None
        return code if re.fullmatch(checkpoint.CODE, code) else None

    @objc.python_method
    def typed_token(self):
        try:
            return parse_digest(self.digestField.stringValue())
        except Exception:
            return None

    @objc.python_method
    def root_empty(self):
        try:
            with os.scandir(self.root) as entries:
                for _ in entries:
                    return False
            return True
        except OSError:
            return False

    @objc.python_method
    def refresh_points(self, keep=None):
        selected = keep if keep is not None else self.selected_code()
        codes = discover_points(self.station)
        self.points.removeAllItems()
        self.points.addItemsWithTitles_([POINT_PLACEHOLDER, *codes])
        self.point_codes = codes
        if selected in codes:
            self.points.selectItemAtIndex_(1 + codes.index(selected))
        else:
            self.points.selectItemAtIndex_(0)

    @objc.python_method
    def render(self, state, text):
        self.step = state
        self.text.setString_(text)
        self.text.scrollRangeToVisible_(F.NSMakeRange(0, 0))
        live = not self.closed and self.pending is None
        interactive = state in ('backup-intro', 'restore-input')
        confirming = state in ('backup-confirm', 'restore-confirm')
        self.modes.setEnabled_(interactive and live)
        in_restore = state in ('restore-input', 'restore-confirm')
        self.points.setHidden_(not in_restore)
        self.digestField.setHidden_(not in_restore)
        restore_input = state == 'restore-input' and live
        self.points.setEnabled_(restore_input)
        self.digestField.setEnabled_(restore_input)
        if state in BOX_TITLES:
            first, second = BOX_TITLES[state]
            self.stopped.setTitle_(first)
            self.accept.setTitle_(second)
        for box in (self.stopped, self.accept):
            box.setState_(A.NSControlStateValueOff)
            box.setEnabled_(confirming and live)
        self.cancel.setEnabled_(state != 'busy' and not self.closed)
        self.cancel.setTitle_('关闭' if state == 'done' else ('关闭并保留现场' if state == 'hold' else '取消'))
        self.action.setTitle_(ACTION_TITLES.get(state, '无可执行操作'))
        self.changed_(None)

    @objc.python_method
    def allowed(self):
        try:
            if self.closed or self.pending is not None:
                return False
            mode = self.modes.indexOfSelectedItem()
            step = self.step
            if step == 'backup-intro':
                return self.can_backup and mode == 0 and not self.root_empty()
            if step == 'backup-confirm':
                return (mode == 0 and isinstance(self.reviewed, str)
                        and re.fullmatch(checkpoint.HASH, self.reviewed) is not None
                        and self.stopped.state() == self.accept.state() == A.NSControlStateValueOn
                        and not self.root_empty())
            if step == 'restore-input':
                code = self.selected_code()
                return (mode == 1 and code is not None and code in self.point_codes
                        and self.typed_token() is not None and self.root_empty())
            if step == 'restore-confirm':
                return (mode == 1 and type(self.reviewed) is tuple and len(self.reviewed) == 2
                        and self.selected_code() == self.reviewed[0]
                        and self.typed_token() == self.reviewed[1]
                        and self.stopped.state() == self.accept.state() == A.NSControlStateValueOn
                        and self.root_empty())
        except Exception:
            return False
        return False

    @objc.IBAction
    def changed_(self, sender):
        if (sender is self.modes and not self.closed and self.pending is None
                and self.step in ('backup-intro', 'restore-input')):
            mode = self.modes.indexOfSelectedItem()
            if mode == 0:
                self.render('backup-intro', backup_intro_text() if self.can_backup else BACKUP_UNAVAILABLE)
            else:
                self.refresh_points()
                self.render('restore-input', restore_input_text(self.point_codes, self.root_empty()))
            return
        self.action.setEnabled_(self.allowed())

    @objc.IBAction
    def advance_(self, sender):
        if sender != self.action or not self.allowed():
            return
        step = self.step
        if step == 'backup-intro':
            kind, op_args, expected = 'preview', ['preview'], (None, None)
        elif step == 'backup-confirm':
            token = self.reviewed
            kind, op_args, expected = 'save', ['save', token, '--writers-stopped'], (None, token)
        elif step == 'restore-input':
            code, token = self.selected_code(), self.typed_token()
            kind, op_args, expected = 'check', ['check', code, token], (code, token)
        else:
            code, token = self.reviewed
            kind, op_args, expected = 'restore', ['restore', code, token, '--new-empty-only'], (code, token)
        queue = self.completed
        def work():
            try:
                result = checkpoint.operate(op_args)
            except BlockingIOError:
                queue.put(('busy', None, kind, expected))
            except OSError as exc:
                tag = 'space' if exc.errno in (errno.ENOSPC, errno.EDQUOT) else 'fail'
                queue.put((tag, None, kind, expected))
            except Exception:
                queue.put(('fail', None, kind, expected))
            else:
                queue.put(('ok', result, kind, expected))
        self.reviewed = None
        self.pending = Thread(target=work, name='cold-point-panel', daemon=False)
        self.render('busy', '正在核对或执行冷操作，请勿退出或强制结束进程；完成前窗口不可关闭。')
        self.timer = F.NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            .04, self, 'poll:', None, True)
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
            tag, result, kind, expected = self.completed.get_nowait()
        except Empty:
            tag, result, kind, expected = 'fail', None, 'restore', (None, None)
        if tag == 'busy':
            self.render('hold', BUSY)
            return
        if tag == 'space':
            self.render('hold', SPACE)
            return
        if tag != 'ok' or not overview_ok(result):
            self.render('hold', self.failure_text(kind))
            return
        code, token = expected
        state = result.get('state')
        if kind == 'preview' and state == 'preview':
            self.reviewed = result['digest']
            self.render('backup-confirm', backup_confirm_text(result))
        elif kind == 'check' and state == 'verified' and result['digest'] == token:
            self.reviewed = (code, token)
            self.render('restore-confirm', restore_confirm_text(result, code, token))
        elif kind == 'save' and state == 'saved' and result['digest'] == token:
            if not isinstance(result.get('code'), str) or not re.fullmatch(checkpoint.CODE, result['code']):
                self.render('hold', HOLD)
                return
            self.outcome = 'saved'
            self.render('done', saved_done_text(result))
        elif kind == 'restore' and state == 'restored' and result['digest'] == token:
            self.outcome = 'restored'
            self.render('done', restored_done_text(result, code, token))
        else:
            self.render('hold', self.failure_text(kind))

    @objc.python_method
    def failure_text(self, kind):
        if kind == 'restore':
            return RESTORE_HOLD
        if kind == 'check':
            return CHECK_HOLD
        return HOLD

    @objc.IBAction
    def dismiss_(self, sender):
        if not self.closed and self.pending is None:
            self.window.performClose_(sender)

    def windowShouldClose_(self, sender):
        return self.pending is None

    def windowWillClose_(self, notification):
        self.closed = True
        self.reviewed = None
        self.action.setEnabled_(False)
        self.points.setEnabled_(False)
        self.digestField.setEnabled_(False)
        self.modes.setEnabled_(False)
        for box in (self.stopped, self.accept):
            box.setEnabled_(False)
            box.setState_(A.NSControlStateValueOff)


def display(app, controller):
    # Nonactivating panel: present without taking foreground focus or running app.run().
    controller.window.center()
    controller.window.orderFrontRegardless()
    while not controller.closed or controller.pending is not None:
        event = app.nextEventMatchingMask_untilDate_inMode_dequeue_(
            A.NSEventMaskAny, F.NSDate.dateWithTimeIntervalSinceNow_(.05), F.NSDefaultRunLoopMode, True)
        if event is not None:
            app.sendEvent_(event)
        app.updateWindows()


def present(root):
    app = A.NSApplication.sharedApplication()
    require(app.setActivationPolicy_(A.NSApplicationActivationPolicyAccessory))
    controller = PointController.alloc().init().setup(root)
    try:
        display(app, controller)
    finally:
        controller.window.setDelegate_(None)
        if controller.timer is not None and controller.pending is None:
            controller.timer.invalidate()
            controller.timer = None
    if controller.step != 'done' or controller.outcome not in ('saved', 'restored'):
        raise SystemExit(5)
