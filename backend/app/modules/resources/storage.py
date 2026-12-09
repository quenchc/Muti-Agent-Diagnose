import hashlib
import os
import re
import stat
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO

_CHUNK_SIZE = 64 * 1024
_DIGEST_PATTERN = re.compile(r"[0-9a-f]{64}")
_READ_FLAGS = (
    os.O_RDONLY
    | getattr(os, "O_BINARY", 0)
    | getattr(os, "O_NOFOLLOW", 0)
    | getattr(os, "O_NONBLOCK", 0)
)


class BlobTooLarge(Exception):
    pass


class BlobUnavailable(Exception):
    pass


@dataclass(frozen=True, slots=True)
class StoredBlob:
    digest: str
    byte_size: int


class LocalBlobStore:
    """Store immutable files at ``blobs/<SHA-256>`` under the data directory."""

    def __init__(self, root: Path):
        self._directory = Path(os.path.abspath(root)) / "blobs"

    def put(self, source: BinaryIO, *, max_bytes: int) -> StoredBlob:
        if type(max_bytes) is not int or max_bytes < 0:
            raise ValueError("max_bytes must be a non-negative integer")

        try:
            directory = self._check_directories(create=True)
            staged_path = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb", prefix=".upload-", dir=self._directory, delete=False
                ) as staged:
                    staged_path = Path(staged.name)
                    blob = _write_blob(source, staged, max_bytes)
                    staged.flush()
                    os.fsync(staged.fileno())
                    staged_info = os.fstat(staged.fileno())

                self._check_blob_directory(directory)
                if not os.path.samestat(staged_info, _regular_file(staged_path)):
                    raise BlobUnavailable("Staged blob changed during upload")
                try:
                    target = self._directory / blob.digest
                    # Both operations publish atomically and fail if the target already exists.
                    if os.name == "nt":
                        staged_path.rename(target)
                    else:
                        os.link(staged_path, target, follow_symlinks=False)
                except FileExistsError:
                    for _ in self._verified_chunks(blob):
                        pass
                return blob
            finally:
                if staged_path is not None:
                    self._check_blob_directory(directory)
                    staged_path.unlink(missing_ok=True)
        except OSError as exc:
            raise BlobUnavailable("Blob storage is unavailable") from exc

    def read(self, digest: str, byte_size: int) -> bytes:
        if (
            not isinstance(digest, str)
            or _DIGEST_PATTERN.fullmatch(digest) is None
            or type(byte_size) is not int
            or byte_size < 0
        ):
            raise BlobUnavailable("Invalid blob metadata")

        try:
            return b"".join(self._verified_chunks(StoredBlob(digest, byte_size)))
        except OSError as exc:
            raise BlobUnavailable("Blob storage is unavailable") from exc

    def remove(self, digest: str) -> None:
        if not _DIGEST_PATTERN.fullmatch(digest):
            raise BlobUnavailable("Invalid blob digest")
        try:
            directory = self._check_directories()
            path = self._directory / digest
            _regular_file(path)
            self._check_blob_directory(directory)
            path.unlink()
        except FileNotFoundError:
            pass

    @contextmanager
    def open_blob(self, blob: StoredBlob) -> Iterator[BinaryIO]:
        """Open an immutable blob for a caller that validates its streamed checksum."""
        if not _DIGEST_PATTERN.fullmatch(blob.digest):
            raise BlobUnavailable("Invalid blob digest")
        self._check_directories()
        path = self._directory / blob.digest
        expected = _regular_file(path)
        with os.fdopen(os.open(path, _READ_FLAGS), "rb") as source:
            opened = os.fstat(source.fileno())
            if not os.path.samestat(expected, opened) or opened.st_size != blob.byte_size:
                raise BlobUnavailable("Blob size or identity does not match metadata")
            yield source

    def _check_directories(self, *, create: bool = False) -> os.stat_result:
        for parent in reversed(self._directory.parents):
            _directory_info(parent, create=create)
        return _directory_info(self._directory, create=create)

    def _check_blob_directory(self, expected: os.stat_result) -> None:
        if not os.path.samestat(expected, self._check_directories()):
            raise BlobUnavailable("Blob directory changed during upload")

    def _verified_chunks(self, blob: StoredBlob) -> Iterator[bytes]:
        checksum = hashlib.sha256()
        remaining = blob.byte_size

        with self.open_blob(blob) as source:
            while remaining and (chunk := source.read(min(_CHUNK_SIZE, remaining))):
                remaining -= len(chunk)
                checksum.update(chunk)
                yield chunk

            if remaining or source.read(1) or checksum.hexdigest() != blob.digest:
                raise BlobUnavailable("Blob contents do not match metadata")


def configured_store() -> LocalBlobStore:
    root = os.environ.get("CXO_DATA_PATH")
    if not root:
        raise BlobUnavailable("CXO_DATA_PATH is not configured")
    return LocalBlobStore(Path(root))


def _write_blob(source: BinaryIO, target: BinaryIO, max_bytes: int) -> StoredBlob:
    checksum = hashlib.sha256()
    byte_size = 0
    while True:
        chunk = source.read(min(_CHUNK_SIZE, max_bytes - byte_size + 1))
        if not isinstance(chunk, bytes):
            raise TypeError("Blob source must be a binary stream")
        if not chunk:
            return StoredBlob(checksum.hexdigest(), byte_size)
        byte_size += len(chunk)
        if byte_size > max_bytes:
            raise BlobTooLarge("Blob exceeds the byte limit")
        checksum.update(chunk)
        target.write(chunk)


def _directory_info(path: Path, *, create: bool) -> os.stat_result:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not create:
            raise
        path.mkdir(mode=0o700, exist_ok=True)
        info = path.lstat()
    if _is_link(info) or not stat.S_ISDIR(info.st_mode):
        raise BlobUnavailable("Unsafe blob directory")
    return info


def _regular_file(path: Path) -> os.stat_result:
    info = path.lstat()
    if _is_link(info) or not stat.S_ISREG(info.st_mode):
        raise BlobUnavailable("Unsafe blob file")
    return info


def _is_link(info: os.stat_result) -> bool:
    attributes = getattr(info, "st_file_attributes", 0)
    return stat.S_ISLNK(info.st_mode) or bool(attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT)
