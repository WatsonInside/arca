"""Native menu only: never accept a workspace path from the HTTP API."""
import os
from pathlib import Path
import stat
import subprocess
import threading

COMMANDS = {'create': (), 'open': (), 'backup': ('checkpoint', 'panel'),
            'recover': ('recover', 'panel')}


def launch(ctx, selected, action):
    from .appupdate import bundle_path
    station = Path(selected)
    bundle = bundle_path()
    if bundle is None or not station.is_absolute() or station.resolve() != station or any(
            part.lower().endswith('.app') for part in station.parts):
        raise ValueError('请选择本机上的普通文件夹，不要使用链接或应用目录。')
    command = COMMANDS[action]
    updater = ctx.app_updater
    with updater.lock:
        if updater.installer and updater.installer.snapshot()['phase'] != 'error':
            raise ValueError('请先完成应用更新并重新打开 Arca。')
        if running(ctx):
            raise ValueError('已有工作区窗口在运行，请先退出该窗口。')
        if action == 'create':
            station.mkdir(mode=0o700, exist_ok=False)
        info = station.lstat()
        if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid()
                or stat.S_IMODE(info.st_mode) != 0o700):
            raise ValueError('请选取你创建的独立私有工作区，不要直接选取资料目录。')
        if action != 'create' and not ((station/'Data').is_dir() and (station/'Control').is_dir()
                or action == 'open' and any(station.glob('point-*'))):
            raise ValueError('未找到工作区或备份点。新建时请使用“新建受保护工作区”。')
        proc = subprocess.Popen([bundle/'Contents/MacOS/Arca', '--protected', station, *command],
            env={'PATH': '/usr/bin:/bin:/usr/sbin:/sbin', **{k: str(station) for k in
                ('HOME', 'CFFIXED_USER_HOME', 'ARCA_HOME', 'ARCA_BUILD_DIR', 'TMPDIR')}},
            cwd=station, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL, close_fds=True)
        ctx.workspace_child = proc
        return proc


def running(ctx):
    child = getattr(ctx, 'workspace_child', None)
    return child is not None and child.poll() is None


def notice(text):
    from AppKit import NSAlert
    box = NSAlert.alloc().init()
    box.setMessageText_('Arca · 受保护工作区')
    box.setInformativeText_(text)
    box.runModal()


def choose(ctx, action, on_main):
    from AppKit import NSOpenPanel, NSSavePanel
    if running(ctx):
        notice('请先退出已打开的工作区，再备份、恢复或打开其他工作区。')
        return
    if action == 'create':
        panel = NSSavePanel.savePanel()
        panel.setNameFieldStringValue_('Arca 工作区')
        panel.setPrompt_('新建')
        panel.setMessage_('选择本地 APFS 磁盘上的新位置。只处理主动导入的副本；设置、任务和备份与日常模式分开。不会覆盖已有项目。')
    else:
        panel = NSOpenPanel.openPanel()
        panel.setCanChooseFiles_(False)
        panel.setCanChooseDirectories_(True)
        panel.setAllowsMultipleSelection_(False)
        panel.setResolvesAliases_(False)
        panel.setMessage_('选择工作区根目录，不要选择其中的 Data 或 Control。' +
            ('从备份恢复时，请选仅含完整 point-… 的新私有目录。' if action == 'open' else '只处理此工作区，不处理日常模式的资料。'))
    if panel.runModal() != 1:
        return
    try:
        child = launch(ctx, str(panel.URL().path()), action)
    except FileExistsError:
        return notice('该位置已存在，没有替换任何项目。请选择新名称。')
    except (ValueError, OSError) as error:
        return notice(str(error))

    def wait():
        code = child.wait()
        if code:
            on_main(lambda: notice('工作区正在使用，请先退出其他窗口。' if code == 3 else
                f'工作区未正常结束（{code}）。请保留原目录，核实本地 APFS、可用空间与私有权限；如有异常请先检查故障记录。'))
    threading.Thread(target=wait, daemon=True).start()
