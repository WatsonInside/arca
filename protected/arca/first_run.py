"""Offline entry: explicit snapshot, then reopen only the sealed selection."""
import hashlib
import os
import re
import sys
import uuid

from . import compat, layout, profile
from .layout import require, private
from .rollback_ticket import save, sync_dir

KEYS = ('HOME','TMPDIR','CFFIXED_USER_HOME','ARCA_HOME','ARCA_BUILD_DIR')
NOTICE = ('仅复制一次，可能不是最新状态；不改旧资料，之后独立保存，不自动执行历史任务。\n'
          '只复制兼容设置和历史记录。未完成任务日志不导入，请保留旧资料并另行核对。')


def record(legacy):
    profile.boundary(legacy)
    profile.published(legacy)
    receipt = compat.receipt(legacy)
    app = compat.app_home(legacy)
    require(receipt and compat.dirs(app) == receipt['app'])
    private(app)
    info = private(app/'Fixtures')
    return dict(profile=legacy.name, schema=1, fixtures=[info.st_dev,info.st_ino],
                receipt=hashlib.sha256(compat.encode(receipt)).hexdigest(),
                publication=hashlib.sha256(profile.publication(legacy)).hexdigest())


def publish_selection(home, check, *, restored=False):
    root = home.parent
    app = compat.app_home(home)
    private(app)
    if restored:
        require(compat.receipt(home)['schema'] == 'synthetic-restore-v1')
        private(app/'Fixtures')
    else:
        (app/'Fixtures').mkdir(mode=0o700)
    sync_dir(app)
    selected = record(home)
    check()
    save(root/'selection.pending',compat.encode(selected))
    from .private_output import _rename_set
    fd = os.open(root,os.O_DIRECTORY|os.O_RDONLY|os.O_NOFOLLOW)
    try:
        _rename_set(fd,'selection.pending','selection')
    finally:
        os.close(fd)
    sync_dir(root)
    check()
    require(selected_home(root) == home)


def selected_home(root):
    require(not os.path.lexists(root/'selection.pending'))
    key = compat.read(root/'started',64).decode('ascii')
    require(re.fullmatch('(?:donor|empty|reset)-[0-9a-f]{32}',key))
    legacy = root/('legacy-'+key[6:])
    require(compat.read(root/'selection',2048) == compat.encode(record(legacy)))
    expected = {'empty':'synthetic-empty-v1', 'donor':'synthetic-copy-v1',
                'reset':'synthetic-restore-v1'}[key[:5]]
    require(compat.receipt(legacy)['schema'] == expected)
    return legacy


def create_empty(root):
    # The explicit clean-start branch is never a fallback for an unreadable
    # donor, a torn selection or a lost lease. Claim first, then create.
    require(not any(root.iterdir()))
    token = uuid.uuid4().hex
    key = ('empty-'+token).encode('ascii')
    save(root/'started',key)
    home = root/('legacy-'+token)
    app = compat.app_home(home)
    prefs, skipped = compat.preferences({})
    require(not skipped)
    settings = compat.prepare_settings(app,prefs)
    receipt = compat.empty_receipt(home)
    profile._prepare(home,compat.encode(receipt))
    def check():
        require(compat.read(root/'started',64) == key and compat.receipt(home) == receipt
                and compat.read(settings,262144) == compat.encode(prefs))
    check()
    profile._publish(home)
    publish_selection(home,check)
    print('已新建独立空资料，未读取旧资料，尚未启动。')


def select(root, name, *, reviewed=None):
    require(re.fullmatch('donor-[0-9a-f]{32}', name))
    legacy = root/('legacy-'+name[6:])
    # Do not adopt another installation, even if the selection record was lost.
    require(all(re.fullmatch('donor-[0-9a-f]{32}',p.name) for p in root.iterdir()))
    def reserve(step):
        # Already holding the donor lock, before the first destination write.
        # The exclusive record arbitrates *different* donors as well.
        if step == 'validated':
            save(root/'started',name.encode('ascii'))
    home, status = compat.import_once(root/name, barrier=reserve, reviewed=reviewed)
    require(home == legacy and status == 'imported')
    with compat.donor_lock(home) as (identity, check):
        receipt = compat.receipt(home)
        app = compat.app_home(home)
        require(receipt and receipt['donor'] == identity and compat.dirs(app) == receipt['app'])
        publish_selection(home,check)
    print(NOTICE)
    print('复制完成，尚未启动。记录、跳过设置、未读项：',receipt['rows'],receipt['skipped_settings'],receipt['unread_entries'])


def prepare(args):
    # This branch verifies the packaged runtime itself. It must never fall
    # through to setup, service publication or the mutable recovery entry.
    if args[:1] == ['first-preview']:
        from .first_check import main
        raise SystemExit(main(args))
    layout.verify_runtime()
    root = profile.root()
    scratch = root.parent/'Control'
    private(scratch)
    require(all(os.environ.get(k) == str(scratch) for k in KEYS))
    if (args in (['--first-window'], ['--window']) and not any(root.iterdir())
            and any(re.fullmatch('point-[0-9a-f]{32}', p.name) for p in root.parent.iterdir())):
        # Do not consume an empty destination before the restore panel opens.
        args = ['checkpoint', 'panel']
    if args == ['--first-window']:
        # Only a brand-new, dedicated station can take this branch.
        create_empty(root)
        args = sys.argv[1:] = ['--window']
    if args == ['--check']:
        print('Arca 1.4.0: runtime verified; no profile opened')
        return None
    if args in (['--window'], ['--hidden']):
        require(os.path.lexists(root/'selection'))
        args = []
    if args == ['checkpoint', 'panel']:
        sys.path.insert(1, str(layout.BRIDGE))
        from .point_panel import present
        present(root)
        return None
    if args[:1] == ['checkpoint']:
        from .checkpoint import main
        raise SystemExit(main(args[1:]))
    if args == ['setup']:
        sys.path.insert(1, str(layout.BRIDGE))
        from .setup_panel import present
        present(root)
        return None
    if args == ['new','--confirm-empty']:
        create_empty(root)
        return None
    if args[:1] == ['copy']:
        require(len(args)==4 and args[2:] == ['--accept-snapshot-only',args[1]])
        select(root,args[1])
        return None
    require(args in ([],['--headless']) or args[:1]==['recover'])
    if not os.path.lexists(root/'selection'):
        require(not args and all(re.fullmatch('donor-[0-9a-f]{32}',p.name) for p in root.iterdir()))
        if not any(root.iterdir()):
            print('尚未选择。若要新建空资料：new --confirm-empty')
            print('若计划从冷备份恢复到此站点：保持 Data 完全为空（切勿执行 new --confirm-empty、copy 或先进 setup 新建），'
                  '运行 checkpoint panel 打开人工冷备份/恢复窗口，凭另行保管的独立摘要核对恢复。')
            try:
                backups = sorted(p.name for p in root.parent.iterdir()
                                 if re.fullmatch(r'point-[0-9a-f]{32}', p.name) and not p.is_symlink() and p.is_dir())
            except OSError:
                backups = []
            if backups:
                print(f'已在站点目录发现 {len(backups)} 个冷备份文件夹（point-…），可在 checkpoint panel 中选定并核对。')
            else:
                print('当前站点目录尚未发现 point-… 冷备份文件夹；如有备份请放在 Data 同级目录（勿放进 Data），摘要须独立保管。')
        else:
            print(NOTICE)
            print('尚未选择。请先核对备份来源。')
            print('冷备份/恢复提示：对已选定资料做冷备份或向全新空站点恢复，请运行 checkpoint panel（未选定站点不可直接冷备份）。')
        return None
    legacy = selected_home(root)
    app = compat.app_home(legacy)
    if args[:1] == ['recover']:
        require(not any(a.startswith('--profile') or a=='--' for a in args))
    else:
        port = app/('port-'+uuid.uuid4().hex+'.json')
        print('requested',port.name,flush=True)
        args = [*args,'--port-file',str(port)]
    os.environ.update(dict.fromkeys(KEYS,str(app)))
    return [sys.argv[0],*args,'--profile',legacy.name]
