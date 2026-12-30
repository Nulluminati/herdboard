"""Safe reads of files that an agent wrote.

A path can exist and still not be a file that a reader can open: a FIFO waits for a writer, a device
is endless, and a symlink can point outside the folder. Open with `O_NOFOLLOW` and `O_NONBLOCK`, then
check the descriptor with `fstat`, so the type check and the read use the same file.
"""

from __future__ import annotations

import contextlib
import errno
import os
import stat
from pathlib import Path


class NotRegularFile(OSError):
    """A path is not a regular file, such as a FIFO, a folder or a symlink."""

    def __init__(self):
        super().__init__("not a regular file")


@contextlib.contextmanager
def open_regular(path: Path):
    """Open `path` as a binary stream when it is a regular file and not a symlink.

    Raises NotRegularFile for a symlink or another non-regular file, FileNotFoundError for a missing
    file, and OSError for other failures. The stream is closed when the context ends."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    except OSError as error:
        if error.errno == errno.ELOOP:
            raise NotRegularFile() from None
        raise
    with os.fdopen(descriptor, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise NotRegularFile()
        yield stream


def read_text_regular(path: Path, encoding: str = "utf-8", errors: str = "strict") -> str:
    """The text of `path` when it is a regular file and not a symlink.

    Raises NotRegularFile for a symlink or another non-regular file, FileNotFoundError for a missing
    file, and OSError for other failures."""
    with open_regular(path) as stream:
        return stream.read().decode(encoding, errors=errors)


def is_regular(path: Path) -> bool:
    """True when `path` is a regular file and not a symlink. Does not open the file, so it cannot block."""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except OSError:
        return False
