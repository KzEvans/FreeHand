"""Content provenance for one explicitly selected, workspace-relative file.

An artifact is evidence data, not a command, URI, capability, or grant to read related files. A
digest verifies current bytes, not provenance outside the workspace, and does not preserve old versions.
"""
from __future__ import annotations

import codecs
import hashlib
import os
import re
import stat
import unicodedata
from contextlib import ExitStack
from pathlib import Path

MAX_FILE_BYTES = 16 * 1024 * 1024
MAX_PAGE_BYTES = 16 * 1024
MIN_PAGE_BYTES = 4
_CHUNK = 128 * 1024
_VERSION = re.compile(r"sha256:[0-9a-f]{64}\Z")
_SECRET_NAME = re.compile(
    r"(?:^|[^a-z0-9])(?:auth|authentication|authorization|credentials?|secrets?|tokens?|"
    r"passwords?|passwd|cookies?|keys?|keychain|keyring|keystore|netrc|dotenv|env|"
    r"homedir|account[_ -]?session|service[_ -]?account|gitconfig)(?:$|[^a-z0-9])"
)
_SECRET_SUFFIX = (".pem", ".key", ".pfx", ".p12", ".pkcs8", ".jks", ".gpg", ".kdbx", ".tfstate", ".keychain-db")
_SECRET_TEXT = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\b(?:sk-(?:proj-|ant-)?|gh[pousr]_|github_pat_|AKIA|AIza|xox[baprs]-)[A-Za-z0-9_-]{16,}\b|"
    r"\b(?:api[_ -]?key|(?:access|refresh|oauth|auth|session)[_ -]?token|"
    r"client[_ -]?secret|(?:account[_ -]?)?password|credentials?)['\"]?\s*[:=]\s*['\"]?[A-Za-z0-9/+_=\-.]{12,}|"
    r"\bAuthorization\s*:\s*(?:Bearer|Basic)\s+[A-Za-z0-9/+_.=-]{12,}",
    re.IGNORECASE,
)
_BINARY_TEXT = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f\x7f]")


class ArtifactError(ValueError):
    """Selection, sharing policy or file access does not permit this artifact operation."""


class ArtifactChanged(ArtifactError):
    """The selected source is no longer the pinned content or changed during an operation."""


def _parts(relative: str) -> tuple[str, ...]:
    if not isinstance(relative, str) or not relative or "\\" in relative:
        raise ArtifactError("Choose one workspace-relative file path.")
    try:
        encoded = relative.encode("utf-8")
    except UnicodeError:
        raise ArtifactError("Invalid file path encoding.") from None
    parts = tuple(relative.split("/"))
    if len(encoded) > 1024 or len(parts) > 16:
        raise ArtifactError("File path exceeds selection bounds.")
    for part in parts:
        canonical = unicodedata.normalize("NFKC", part).casefold()
        if (not part or canonical.startswith(".") or part != part.strip()
                or "/" in canonical or "\\" in canonical or ":" in canonical
                or not canonical.strip() or len(part.encode("utf-8")) > 255
                or any(unicodedata.category(char) in {"Cc", "Cf"} for char in part)):
            raise ArtifactError("Hidden, absolute, ambiguous or parent paths are not permitted.")
        stem = canonical.split(".", 1)[0]
        compact = re.sub(r"[^a-z0-9]", "", stem)
        if (_SECRET_NAME.search(canonical) or canonical.endswith(_SECRET_SUFFIX)
                or compact.startswith(("idrsa", "ided25519", "iddsa", "knownhosts", "privatekey", "secretsettings"))
                or compact.endswith(("authconfig", "authsettings", "apikey", "secretkey", "credentials"))
                or compact in {"authenticationsettings", "awsauth", "sshconfig", "apisecrets", "gitauth"}):
            raise ArtifactError("Credential, authentication and secret configuration files are not artifacts.")
    return parts


def _version(value: str) -> str:
    if not isinstance(value, str) or not _VERSION.fullmatch(value):
        raise ArtifactError("Supply an exact SHA-256 artifact version.")
    return value


def _identity(info):
    return info.st_dev, info.st_ino


def _signature(info):
    return _identity(info), info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_nlink, stat.S_IFMT(info.st_mode)


def _snapshot(root: str | Path, relative: str, *, content: bool = False):
    parts = _parts(relative)
    if not all(hasattr(os, flag) for flag in ("O_DIRECTORY", "O_NOFOLLOW", "O_NONBLOCK")):
        raise ArtifactError("Safe, no-follow file access is unavailable on this host.")
    root = Path(root).absolute()
    common_flags = os.O_RDONLY | os.O_NOFOLLOW | getattr(os, "O_CLOEXEC", 0)
    dir_flags = common_flags | os.O_DIRECTORY
    file_flags = common_flags | os.O_NONBLOCK
    try:
        with ExitStack() as fds:
            root_fd = os.open(root, dir_flags)
            fds.callback(os.close, root_fd)
            parent = root_fd
            links = []
            for part in parts[:-1]:
                child = os.open(part, dir_flags, dir_fd=parent)
                fds.callback(os.close, child)
                links.append((parent, part, _identity(os.fstat(child))))
                parent = child
            name = parts[-1]
            planned = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not stat.S_ISREG(planned.st_mode) or planned.st_nlink != 1:
                raise ArtifactError("Select an ordinary file, not a symlink, hardlink or special item.")
            if planned.st_size > MAX_FILE_BYTES:
                raise ArtifactError("Selected artifact exceeds the 16 MiB hashing limit.")
            fd = os.open(name, file_flags, dir_fd=parent)
            fds.callback(os.close, fd)
            before = os.fstat(fd)
            if _signature(before) != _signature(planned):
                raise ArtifactChanged("Selected artifact changed before reading.")
            digest = hashlib.sha256()
            blocks = [] if content else None
            remaining = MAX_FILE_BYTES + 1
            while remaining > 0:
                block = os.read(fd, min(_CHUNK, remaining))
                if not block:
                    break
                remaining -= len(block)
                digest.update(block)
                if blocks is not None:
                    blocks.append(block)
            size = MAX_FILE_BYTES + 1 - remaining
            if size > MAX_FILE_BYTES:
                raise ArtifactChanged("Selected artifact grew while reading.")
            after = os.fstat(fd)
            named = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if (_signature(before) != _signature(after) or _signature(after) != _signature(named)
                    or size != after.st_size):
                raise ArtifactChanged("Selected artifact changed while reading.")
            for outer, part, opened in links:
                check = os.stat(part, dir_fd=outer, follow_symlinks=False)
                if not stat.S_ISDIR(check.st_mode) or _identity(check) != opened:
                    raise ArtifactChanged("Artifact directory changed while reading.")
            if _identity(os.stat(root, follow_symlinks=False)) != _identity(os.fstat(root_fd)):
                raise ArtifactChanged("Workspace root changed while reading.")
    except OSError:
        raise ArtifactError("File is unavailable in the selected workspace or was replaced.") from None
    info = {"path": "/".join(parts), "version": "sha256:" + digest.hexdigest(), "size": size}
    return info, b"".join(blocks) if blocks is not None else None


def capture(root: str | Path, relative: str) -> dict:
    """Hash a single selected regular file (including binary files); return only path, version and bytes."""
    return _snapshot(root, relative)[0]


def recheck(root: str | Path, relative: str, *, version: str) -> dict:
    """Check whether the same path still contains the selected content. Missing files raise, not match."""
    expected = _version(version)
    current = capture(root, relative)
    return {**current, "matches": current["version"] == expected}


def excerpt(root: str | Path, relative: str, *, version: str, offset: int = 0,
            limit: int = 4096) -> dict:
    """Read a bounded literal UTF-8 page of the pinned artifact; offsets and sizes are bytes.

    Offsets must be at code-point boundaries. A short page before a multibyte code point still
    advances; a later page rejects if content changed. Never evaluate the returned text as a command.
    """
    expected = _version(version)
    if type(offset) is not int or not 0 <= offset <= MAX_FILE_BYTES:
        raise ArtifactError("Invalid byte offset.")
    if type(limit) is not int or not MIN_PAGE_BYTES <= limit <= MAX_PAGE_BYTES:
        raise ArtifactError("Excerpt limits must be 4–16384 bytes.")
    info, body = _snapshot(root, relative, content=True)
    if info["version"] != expected:
        raise ArtifactChanged("Artifact changed; select and pin the current version before reading.")
    size = len(body)
    if offset > size or offset < size and body[offset] & 0xc0 == 0x80:
        raise ArtifactError("Byte offset is beyond EOF or does not start a UTF-8 code point.")
    try:
        # Verify encoding and detect probable secrets across page boundaries before returning any bytes.
        # Incremental decoding avoids keeping a full second text copy of a large artifact.
        decoder = codecs.getincrementaldecoder("utf-8")("strict")
        carry = ""
        for start in range(0, size, _CHUNK):
            window = carry + decoder.decode(body[start:start + _CHUNK])
            if _BINARY_TEXT.search(window) or _SECRET_TEXT.search(window):
                raise ArtifactError("This file is not eligible for text extraction.")
            carry = window[-512:]
        trailing = carry + decoder.decode(b"", final=True)
        if _BINARY_TEXT.search(trailing) or _SECRET_TEXT.search(trailing):
            raise ArtifactError("This file is not eligible for text extraction.")
    except UnicodeError:
        raise ArtifactError("Only valid UTF-8 files can be excerpted.") from None
    end = min(offset + limit, size)
    while end < size and body[end] & 0xc0 == 0x80:
        end -= 1
    return {**info, "offset": offset, "next_offset": end if end < size else None, "has_more": end < size,
            "text": body[offset:end].decode("utf-8")}
