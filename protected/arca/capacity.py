"""Estimate capacity from the actual destination; never use a lab drive path."""
import errno
import os

_FLAGS = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC


def _free(fd):
    fs = os.fstatvfs(fd)
    if fs.f_frsize <= 0 or fs.f_bavail < 0:
        raise OSError(errno.EIO, 'unknown space')
    return fs.f_bavail * fs.f_frsize


def available(path, *, external=False):
    """Keep 6 GiB on the workspace volume, including for same-volume exports.

    External export also checks its own 64 MiB floor and handles ENOSPC. As
    with every sparse volume, logical free space is not a reservation on the
    underlying device; the user must keep that device mounted and provisioned.
    """
    fd = os.dup(path) if type(path) is int else os.open(path, _FLAGS)
    try:
        station = True
        if external:
            from .layout import DATA, private
            station = os.fstat(fd).st_dev == private(DATA).st_dev
        return max(0, _free(fd) - ((6 << 30) if station else 0))
    finally:
        os.close(fd)
