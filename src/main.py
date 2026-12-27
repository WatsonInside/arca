"""Arca launcher. Select the workspace before importing either app graph."""
from pathlib import Path
import sys

APP = Path(__file__).resolve().parent
RESOURCES = APP.parent


def protected(args):
    import fcntl
    import hashlib
    import json
    import runpy
    from workspace_pin import DIGEST
    if not args or not (sys.flags.isolated and sys.flags.no_site and sys.dont_write_bytecode):
        raise SystemExit('请从 Arca 应用打开受保护工作区。')
    executable = RESOURCES.parent / 'MacOS/Arca'
    lease = executable.open('rb')
    try:
        fcntl.flock(lease, fcntl.LOCK_SH | fcntl.LOCK_NB)
    except BlockingIOError:
        return 3
    path = RESOURCES / 'protected-manifest.json'
    data = path.read_bytes()
    if path.is_symlink() or hashlib.sha256(data).hexdigest() != DIGEST:
        raise SystemExit('受保护工作区资源清单不匹配，请使用完整的应用。')
    manifest = json.loads(data)
    root = RESOURCES / 'protected'
    if 'protected/main.py' not in manifest:
        raise SystemExit('缺少工作区入口。')
    for key, digest in manifest.items():
        f = RESOURCES / key
        if f.resolve() != f or not f.is_relative_to(RESOURCES) or hashlib.sha256(f.read_bytes()).hexdigest() != digest:
            raise SystemExit('工作区资源损坏，请重新获取应用。')
    sys.path[0] = str(root)
    entry = runpy.run_path(str(root / 'main.py'), run_name='arca_protected_entry')
    return entry['main'](args[1:], args[0])

if __name__ == "__main__":
    sys.path.insert(0, str(APP))
    if APP.name == 'app' and RESOURCES.name == 'Resources':
        sys.path.append(str(RESOURCES / 'python/lib/python3.13/site-packages'))
    if sys.argv[1:2] == ['--protected']:
        raise SystemExit(protected(sys.argv[2:]))
    from arca.app import run
    run(sys.argv)
