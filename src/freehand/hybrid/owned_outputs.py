"""Write new non-executable outputs to a reviewed task worktree, never overwrite it."""
from __future__ import annotations

import hashlib
import os
import re
import secrets
import stat

_SAFE_OUTPUT = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}\.(?:md|txt|csv|json)")


def output_name(value):
    if not isinstance(value, str) or not _SAFE_OUTPUT.fullmatch(value):
        raise ValueError("Use one plain output filename ending in .md, .txt, .csv or .json.")
    return value


def write_new(root, name, text):
    name = output_name(name)
    if not isinstance(text, str) or not text.strip() or "\x00" in text or len(text.encode("utf-8")) > 65536:
        raise ValueError("Expected nonempty UTF-8 output of at most 64 KiB.")
    data = text.encode("utf-8")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    base = os.open(root, flags)
    try:
        try:
            os.mkdir("hybrid-output", mode=0o700, dir_fd=base)
        except FileExistsError:
            pass
        folder = os.open("hybrid-output", flags, dir_fd=base)
        try:
            if os.stat("hybrid-output", dir_fd=base, follow_symlinks=False).st_ino != os.fstat(folder).st_ino:
                raise ValueError("The output directory changed before writing.")
            temporary = ".pending-" + secrets.token_hex(12)
            handle = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=folder)
            try:
                with os.fdopen(handle, "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                # A same-directory hard link is an atomic no-replacement publish; it fails on any existing target.
                try:
                    os.link(temporary, name, src_dir_fd=folder, dst_dir_fd=folder, follow_symlinks=False)
                except FileExistsError:
                    raise ValueError("The approved destination already exists; nothing was overwritten.") from None
                with os.fdopen(os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=folder),
                               "rb") as stream:
                    current = os.fstat(stream.fileno())
                    if not stat.S_ISREG(current.st_mode) or stream.read(len(data) + 1) != data:
                        raise ValueError("The created output could not be independently verified.")
            finally:
                os.unlink(temporary, dir_fd=folder)
            check = os.stat("hybrid-output", dir_fd=base, follow_symlinks=False)
            if (check.st_dev, check.st_ino) != (os.fstat(folder).st_dev, os.fstat(folder).st_ino):
                raise ValueError("The output is no longer attached to the approved directory.")
        finally:
            os.close(folder)
    finally:
        os.close(base)
    return {"path": "hybrid-output/" + name, "version": "sha256:" + hashlib.sha256(data).hexdigest(),
            "size": len(data)}
