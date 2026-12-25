"""Content-addressed runtime copies: bind metadata must not name host installs."""

from __future__ import annotations

import errno
import hashlib
import os
import shutil
import tempfile
from pathlib import Path

from aubg.adapters.base import AdapterError

EXCLUDED = {"site-packages", "dist-packages", "__pycache__"}


def _inside(link: Path, source: Path) -> bool:
    """Whether a link names a regular file that the copy of ``source`` holds anyway."""
    real = Path(os.path.realpath(link))
    tree = Path(os.path.realpath(source))
    if not real.is_file() or not real.is_relative_to(tree):
        return False
    return EXCLUDED.isdisjoint(real.relative_to(tree).parts)


def _files(source: Path) -> list[Path]:
    """The regular files of ``source``. Debian's and Ubuntu's Python has two links in its
    library. A link to a file in the same tree is copied as that file. One that leads
    out of the tree (``sitecustomize.py`` to ``/etc``), into a left-out folder or to
    nothing is left out: the sandbox never holds what it names."""
    if source.is_file():
        return [source]
    files = []
    for directory, dirs, names in os.walk(source):
        dirs[:] = sorted(name for name in dirs if name not in EXCLUDED)
        if any((Path(directory) / name).is_symlink() for name in dirs):
            raise AdapterError("runtime directory symlinks are not supported")
        for name in sorted(names):
            path = Path(directory) / name
            if path.is_symlink():
                if _inside(path, source):
                    files.append(path)
                continue
            if not path.is_file():
                raise AdapterError("runtime must contain only regular files")
            files.append(path)
    return files


def _digest(source: Path, files: list[Path]) -> str:
    digest = hashlib.sha256()
    for path in files:
        relative = path.relative_to(source).as_posix() if source.is_dir() else "file"
        digest.update(relative.encode() + b"\0")
        with path.open("rb") as stream:
            while chunk := stream.read(1024 * 1024):
                digest.update(chunk)
    return digest.hexdigest()


def stage(source: Path, root: Path) -> Path:
    """Copy once by content hash, never expose the source path in mountinfo."""
    source = source.resolve()
    cache = root / "runtime"
    if cache.is_symlink():
        raise AdapterError("runtime cache must not be a symlink")
    cache.mkdir(mode=0o700, exist_ok=True)
    if cache.stat().st_uid != os.getuid() or cache.stat().st_mode & 0o077:
        raise AdapterError("runtime cache must be private and owned by this user")
    files = _files(source)
    key = _digest(source, files)
    destination = cache / key
    if destination.exists():
        if destination.is_symlink():
            raise AdapterError("runtime cache entry must not be a symlink")
        return destination / "payload"
    pending = Path(tempfile.mkdtemp(prefix="stage-", dir=cache))
    payload = pending / "payload"
    try:
        if source.is_dir():
            payload.mkdir()
            for path in files:
                target = payload / path.relative_to(source)
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(path, target)
        else:
            shutil.copyfile(source, payload)
        # A CLI update racing this copy cannot silently produce a mixed release.
        if _digest(payload, _files(payload)) != key:
            raise AdapterError("runtime changed while staging; refusing launch")
        if payload.is_dir():
            for path in payload.rglob("*"):
                path.chmod(0o555 if path.is_dir() else 0o444)
            payload.chmod(0o555)
        else:
            payload.chmod(0o555)
        try:
            pending.rename(destination)
        except OSError as exc:
            if (
                exc.errno not in {errno.EEXIST, errno.ENOTEMPTY}
                or not destination.is_dir()
                or destination.is_symlink()
            ):
                raise
            # Another trusted harness published the identical content.
    finally:
        if pending.exists():
            for path in pending.rglob("*"):
                if path.is_dir():
                    path.chmod(0o700)
            shutil.rmtree(pending)
    return destination / "payload"
