"""Offline first-choice observations only. Never repair a selection or start a service."""
from contextlib import closing
import json
import os
import re
import sqlite3

from arca import compat, first_run, layout, profile
from arca.job_state import Frozen
from arca.job_sqlite import Store
from arca.shared_lock import LeaseBinding, shared_lock
from arca.layout import require, private


def _names(path, limit):
    names = set()
    with os.scandir(path) as entries:
        for entry in entries:
            require(len(names) < limit and entry.name not in names)
            names.add(entry.name)
    return names


def observe():
    layout.verify_runtime()
    root = profile.root()
    control = root.parent / 'Control'
    private(control)
    require(all(os.environ.get(k) == str(control) for k in first_run.KEYS))
    names = _names(root, 256)
    require('started' in names)
    key = compat.read(root / 'started', 64).decode('ascii')
    require(re.fullmatch('(donor|empty)-[0-9a-f]{32}', key))
    home = root / ('legacy-' + key[6:])
    folder = root / ('run-' + key[6:])
    app = compat.app_home(home)
    donors = {n for n in names if re.fullmatch('donor-[0-9a-f]{32}', n)}
    require(key in donors if key.startswith('donor-') else not donors)
    for name in donors:
        private(root / name)
    rest = names - donors - {'started'}
    markers = rest & {'selection', 'selection.pending'}
    require(len(markers) <= 1)
    locations = rest - markers
    phases = [set(), {app.name}, {app.name, home.name}, {app.name, home.name, folder.name}]
    require(locations in phases and (not markers or locations == phases[-1]))
    for name in locations:
        private(root / name)
    if not locations:
        return 'started-only'
    if home.name not in locations:
        return 'settings-root-present'
    parts = _names(home, 5)
    require(parts <= {'Library', 'snapshot', 'commit.seal', 'ready.pending', 'ready'})
    if 'ready' not in parts:
        require(not markers)
        if 'ready.pending' not in parts:
            return 'profile-unpublished'
        require(folder.name in locations)
        profile.boundary(home)
        require(compat.read(home/'ready.pending', 1024) == profile.publication(home))
        return 'profile-marker-pending'
    require('ready.pending' not in parts and folder.name in locations)
    profile.boundary(home)
    profile.published(home)
    if not markers:
        return 'profile-marker-only'
    if 'selection.pending' in markers:
        require(compat.read(root/'selection.pending', 2048) == compat.encode(first_run.record(home)))
        expected = 'synthetic-empty-v1' if key.startswith('empty-') else 'synthetic-copy-v1'
        require(compat.receipt(home)['schema'] == expected)
        return 'selection-marker-pending'
    require(first_run.selected_home(root) == home)
    # No authority to promote a pending selection. Only the already-selected
    # case is eligible for a separate, non-announcing database readback.
    with shared_lock(home) as check:
        require(first_run.selected_home(root) == home)
        require((home/'snapshot'/'instance.lock').stat().st_size == 0)
        require(not _names(app/'Fixtures', 0) and _names(app, 2) == {'Fixtures','Library'})
        require(_names(app/profile.LEGACY_SLOT, 1) == {'settings.json'})
        settings = compat.decode(compat.read(app/profile.LEGACY_SLOT/'settings.json', 262144))
        require(type(settings) is dict and settings.get('passwordAuth') in ('off', 'touchid'))
        with closing(Store(LeaseBinding(home, check), review_only=True)) as store:
            image = store.load_confirmed()
            require(not (image.active or image.releases or image.deliveries or image.overflow))
            rows = compat.receipt(home)['rows']
            require(type(rows) is int and image.generation == len(image.history) == rows)
            store.seal.verify(rows=True)
            require(first_run.selected_home(root) == home)
    return 'selected-store-readback'


def main(args):
    try:
        require(args == ['first-preview'])
        phase = observe()
        code = 0
    except BlockingIOError:
        phase, code = 'busy', 3
    except (Frozen, OSError, sqlite3.Error, TypeError, KeyError, ValueError, IndexError,
            RecursionError, OverflowError, AttributeError):
        phase, code = 'unverified', 5
    print(json.dumps(dict(schema=1, observed=phase, next='hold', restart=False, repair=False), sort_keys=True))
    return code
