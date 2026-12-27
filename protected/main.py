"""Dedicated child of Arca. Never run alongside the regular Python host."""
import os
from pathlib import Path
import sys


def main(argv, station):
    """Run once in the isolated interpreter; station is never inferred from HOME."""
    if (not __debug__ or not sys.flags.isolated or not sys.flags.no_site
            or not sys.dont_write_bytecode or os.getuid() != os.geteuid() or not os.getuid()
            or any(k == 'arca' or k.startswith('arca.') or k.split('.')[0] in
                   ('Security', 'LocalAuthentication') for k in sys.modules)):
        return 4
    os.umask(0o077)
    source = Path(__file__).absolute().parent
    sys.path.insert(0, str(source))
    from arca.job_state import Frozen
    from arca import layout
    try:
        args = list(argv)
        layout.require(type(station) is str and all(type(a) is str for a in args))
        layout.require(args in ([], ['--window'], ['--hidden'], ['--headless'], ['--check'],
                                ['new', '--confirm-empty']) or
                       (len(args) >= 2 and args[0] in ('checkpoint', 'recover')))
        fresh = layout.initialize(station, check_only=args == ['--check'])
        if args == ['--check']:
            print('Arca 1.4.0: runtime verified; no profile opened')
            return 0
        if not args or args == ['--window']:
            args = ['--first-window' if fresh else '--window']
        sys.argv[:] = [str(source / 'main.py'), *args]
        from arca.first_run import prepare
        if fresh and args == ['--headless']:
            # Do not consume a recovery destination or open a panel in headless mode.
            layout.require(not any(p.name.startswith('point-') for p in layout.DATA.parent.iterdir()))
            prepare(['new', '--confirm-empty'])
        prepared = prepare(args)
        if prepared is None:
            return 0
    except BlockingIOError:
        return 3
    except (Frozen, OSError, ValueError, TypeError, KeyError, OverflowError, RecursionError):
        print('无法核实 Arca 或受保护工作区。请选择专用的私有 APFS 文件夹；如有资料请保留现场，勿重复复制。', file=sys.stderr)
        return 4
    from arca.app import run
    run(prepared)
    return 0
