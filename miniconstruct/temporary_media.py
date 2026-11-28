"""Filesystem ownership for temporary browser media (not canonical Project files)."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from threading import Lock
import time
import uuid

from miniconstruct.filesystem_safety import is_link_or_reparse, opened_path
from miniconstruct.models.workspace import MEDIA_UPLOAD_TOKEN_PATTERN


_TOKEN = re.compile(MEDIA_UPLOAD_TOKEN_PATTERN)
_METADATA_LIMIT = 4096
_EXPIRY_SECONDS = 24 * 60 * 60
_active_lock = Lock()
_active_tokens: set[str] = set()


def valid_token(token: str) -> bool:
    return _TOKEN.fullmatch(token) is not None


def _ordinary_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and not is_link_or_reparse(info) and info.st_nlink == 1


def _unchanged(before: os.stat_result, after: os.stat_result) -> bool:
    # Windows lstat and fstat may report different ctime values for the
    # same file after rename. The file ID, size and mtime are comparable.
    return (os.path.samestat(before, after)
            and (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
            and (os.name == "nt" or before.st_ctime_ns == after.st_ctime_ns))


def matches_payload(stream, digest: str, size: int) -> bool:
    """Check exact bytes without reading past the declared length plus one."""
    content = hashlib.sha256()
    remaining = size
    while chunk := stream.read(min(1024 * 1024, remaining + 1)):
        remaining -= len(chunk)
        if remaining < 0:
            return False
        content.update(chunk)
    return remaining == 0 and content.hexdigest() == digest


def _unique_fields(pairs):
    record = dict(pairs)
    if len(record) != len(pairs):
        raise ValueError("Duplicate upload metadata fields")
    return record


@contextmanager
def active_token():
    """Process-wide reservation; the lock is never held while streaming."""
    token = uuid.uuid4().hex
    with _active_lock:
        if token in _active_tokens:
            raise FileExistsError("Upload token is already active")
        _active_tokens.add(token)
    try:
        yield token
    finally:
        with _active_lock:
            _active_tokens.remove(token)


class UploadDirectory:
    """A checked, non-redirecting child of the configured (resolved) Projects root."""

    def __init__(self, root: Path, *, create: bool = False):
        self.path = root / ".media-uploads"
        # ProjectStore resolves the user-selected root at construction. Do not
        # adopt a redirect that appeared at that canonical path afterward.
        if self._resolved(root) != root:
            raise OSError("Projects root changed")
        if create:
            self.path.mkdir(exist_ok=True)
        self._identity = self._directory_stat()

    @staticmethod
    def _resolved(path):
        try:
            return path.resolve(strict=True)
        except RuntimeError as exc:
            raise OSError("Media staging path could not be resolved") from exc

    def _directory_stat(self) -> os.stat_result:
        info = self.path.lstat()
        if (not stat.S_ISDIR(info.st_mode) or is_link_or_reparse(info)
                or self._resolved(self.path) != self.path
                or not os.path.samestat(info, self.path.lstat())):
            raise OSError("Invalid media staging directory")
        return info

    def check(self):
        if not os.path.samestat(self._identity, self._directory_stat()):
            raise OSError("Media staging directory changed")

    def entry(self, name: str) -> os.stat_result:
        self.check()
        info = (self.path / name).lstat()
        if not _ordinary_file(info):
            raise OSError("Unsafe media staging entry")
        return info

    def check_handle(self, name, stream, expected=None):
        info = os.fstat(stream.fileno())
        if (not _ordinary_file(info)
                or (expected is not None and not _unchanged(expected, info))
                or (not os.path.samestat(info, self.entry(name)))):
            raise OSError("Media staging file changed")
        # Other POSIX hosts still require lstat/fstat identity and directory
        # containment; this existing handle-path primitive is Windows/Linux.
        if os.name == "nt" or sys.platform.startswith("linux"):
            actual = opened_path(stream)
            if actual.parent != self.path or actual.name != name:
                raise OSError("Media staging handle escaped its expected location")
        return info

    @contextmanager
    def read(self, name, expected):
        if not _unchanged(expected, self.entry(name)):
            raise OSError("Media staging file changed")
        # On POSIX, also avoid following a newly swapped link or blocking on a
        # FIFO that replaced an ordinary file between lstat and open.
        flags = getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with open(self.path / name, "rb", opener=lambda path, mode: os.open(path, mode | flags)) as stream:
            self.check_handle(name, stream, expected)
            yield stream

    def create(self, name, owned):
        """Caller closes the handle and only cleans entries it actually created."""
        self.check()
        stream = (self.path / name).open("xb")
        try:
            owned[name] = os.fstat(stream.fileno())
            self.check_handle(name, stream)
        except BaseException:
            stream.close()
            raise
        return stream

    def require_absent(self, name):
        self.check()
        try:
            (self.path / name).lstat()
        except FileNotFoundError:
            return
        raise FileExistsError("Media staging entry already exists")

    def publish(self, name, content, owned):
        # Keep the existing atomic publication, but avoid the unchecked
        # pathname-based write/replace/finally cleanup of general Project files.
        temporary = f".{name}.{uuid.uuid4().hex}.tmp"
        with self.create(temporary, owned) as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        self.require_absent(name)
        identity = owned[temporary]
        if not os.path.samestat(identity, self.entry(temporary)):
            raise OSError("Media staging metadata changed before publication")
        os.replace(self.path / temporary, self.path / name)
        owned[name] = owned.pop(temporary)
        if not os.path.samestat(identity, self.entry(name)):
            raise OSError("Media staging metadata changed during publication")

    def discard(self, name, expected, *, unchanged=False):
        current = self.entry(name)
        matches = _unchanged if unchanged else os.path.samestat
        if not matches(expected, current):
            raise OSError("Media staging entry changed before cleanup")
        (self.path / name).unlink()

    def discard_owned(self, owned):
        for name, info in owned.items():
            try:
                self.discard(name, info)
            except (OSError, ValueError, RuntimeError):
                # The original exception (including cancellation) wins. Never
                # clean a replacement entry or a now-unsafe staging directory.
                pass

    def record(self, name, info, limits):
        if not 0 < info.st_size <= _METADATA_LIMIT:
            raise ValueError("Invalid upload metadata size")
        with self.read(name, info) as stream:
            record = json.loads(stream.read(_METADATA_LIMIT + 1), object_pairs_hook=_unique_fields)
            if not _unchanged(info, os.fstat(stream.fileno())):
                raise OSError("Upload metadata changed during read")
        if not isinstance(record, dict) or record.keys() != {"kind", "mimeType", "sha256", "byteLength"}:
            raise ValueError("Invalid upload metadata fields")
        kind, mime, digest, size = (record[key] for key in ("kind", "mimeType", "sha256", "byteLength"))
        if (not isinstance(kind, str) or kind not in limits
                or not isinstance(mime, str) or not mime.startswith(f"{kind}/") or len(mime) > 128
                or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
                or type(size) is not int or not 0 < size <= limits[kind]):
            raise ValueError("Invalid upload metadata identity")
        return record

    def expire(self, limits):
        self.check()
        cutoff = time.time() - _EXPIRY_SECONDS
        for filename in self.path.iterdir():
            token = filename.name.removesuffix(".json")
            if filename.name == token or not valid_token(token):
                continue
            with _active_lock:
                if token in _active_tokens:
                    continue
            try:
                metadata = self.entry(filename.name)
                payload = self.entry(token)
                if max(metadata.st_mtime, payload.st_mtime) >= cutoff:
                    continue
                # A name alone is not ownership. Require a valid, intact pair.
                record = self.record(filename.name, metadata, limits)
                if payload.st_size != record["byteLength"]:
                    continue
                with self.read(token, payload) as stream:
                    if (not matches_payload(stream, record["sha256"], record["byteLength"])
                            or not _unchanged(payload, os.fstat(stream.fileno()))):
                        continue
                with _active_lock:
                    if token in _active_tokens or not _unchanged(metadata, self.entry(filename.name)):
                        continue
                    self.discard(token, payload, unchanged=True)
                    self.discard(filename.name, metadata, unchanged=True)
            except (OSError, ValueError, RuntimeError):
                # A missing, unsafe, unreadable or ambiguous pair is not ours
                # to remove. If the directory itself changed, abort the upload.
                self.check()
        self.check()


@dataclass(frozen=True)
class TemporaryMediaSource:
    directory: UploadDirectory
    token: str
    identity: os.stat_result

    def open(self):
        return self.directory.read(self.token, self.identity)
