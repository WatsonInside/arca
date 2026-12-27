"""Public names reserved by a new archive, not authority to remove any file."""
import os
from pathlib import Path
import re
import unicodedata


def key(value):
    return unicodedata.normalize('NFD', unicodedata.normalize('NFD', value).casefold())


def related(suffix):
    # Include orphan volumes and ambiguous .vol* records recognized by PAR2
    # discovery. Never infer that these are valid inputs for an overwrite.
    return suffix in ('', '.parts') or bool(re.fullmatch(
        r'(?:\.[0-9]{3,})?(?:\.vol.*)?\.par2|\.[0-9]{3,}', suffix, re.S))


def public_names(target):
    """One listing; fold to select, retain exact spellings for receipt equality.

    Includes directories and dangling symlinks. An unreadable parent is not an
    empty inventory. A snapshot does not fence writes by other processes.
    """
    path = Path(target)
    base = key(path.name)
    result = set()
    for name in os.listdir(path.parent):
        folded = key(name)
        if folded.startswith(base) and related(folded[len(base):]):
            result.add(name)
    return result
