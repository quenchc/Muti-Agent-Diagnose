"""Versioned streaming tar payload inside an age envelope."""

import hashlib
import json
import re
import tarfile
from contextlib import nullcontext
from io import BytesIO

from app.modules.resources.storage import BlobUnavailable, LocalBlobStore, StoredBlob

CHUNK_SIZE = 4 * 1024**2
BLOB_PATH = re.compile(r"blobs/([a-f0-9]{64})")
FORMAT = "cxo-backup-v1"
MANIFEST = "manifest.json"
MAX_MANIFEST_BYTES = 128 * 1024**2


class BackupError(RuntimeError):
    pass


class HashingReader:
    def __init__(self, stream):
        self.stream = stream
        self.digest = hashlib.sha256()

    def read(self, size):
        payload = self.stream.read(size)
        self.digest.update(payload)
        return payload


def _add(tar, name, size, source):
    member = tarfile.TarInfo(name)
    member.size = size
    member.mode = 0o600
    tar.addfile(member, source)


def _dump_part(index):
    return f"database/{index:08d}.dump"


def write_archive(target, database, store: LocalBlobStore, manifest):
    checksum = hashlib.sha256()
    length = count = 0
    with tarfile.open(fileobj=target, mode="w|", format=tarfile.USTAR_FORMAT) as tar:
        while part := database.read(CHUNK_SIZE):
            if not count and not part.startswith(b"PGDMP"):
                raise BackupError("pg_dump produced an invalid custom-format stream")
            _add(tar, _dump_part(count), len(part), BytesIO(part))
            checksum.update(part)
            length += len(part)
            count += 1
        if not count:
            raise BackupError("pg_dump produced no data")

        for item in manifest["files"]:
            blob = StoredBlob(item["sha256"], item["size"])
            try:
                with store.open_blob(blob) as source:
                    checked = HashingReader(source)
                    _add(tar, item["path"], item["size"], checked)
                    if source.read(1) or checked.digest.hexdigest() != blob.digest:
                        raise BackupError(f"Blob checksum mismatch: {item['path']}")
            except (BlobUnavailable, OSError) as error:
                raise BackupError(f"Could not archive blob: {item['path']}") from error

        payload = json.dumps(
            manifest
            | {
                "format": FORMAT,
                "database": {"parts": count, "size": length, "sha256": checksum.hexdigest()},
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode()
        if len(payload) > MAX_MANIFEST_BYTES:
            raise BackupError("Backup manifest exceeds the supported size")
        _add(tar, MANIFEST, len(payload), BytesIO(payload))


def _hash_member(tar, member, digest, target=None):
    with tar.extractfile(member) as stream:
        if target is None:
            while block := stream.read(CHUNK_SIZE):
                digest.update(block)
        else:
            while block := stream.read(CHUNK_SIZE):
                digest.update(block)
                target.write(block)


def read_archive(source, *, database_target=None, blob_target=None):
    """Validate each member, optionally sending its bytes to explicit staging targets."""
    files = {}
    database = hashlib.sha256()
    count = length = 0
    manifest = None
    try:
        with tarfile.open(fileobj=source, mode="r|") as tar:
            for member in tar:
                if not member.isfile() or manifest is not None:
                    raise BackupError(f"Unexpected backup member: {member.name}")
                if not files and member.name == _dump_part(count) and 0 < member.size <= CHUNK_SIZE:
                    _hash_member(tar, member, database, database_target)
                    count += 1
                    length += member.size
                elif match := BLOB_PATH.fullmatch(member.name):
                    if member.name in files:
                        raise BackupError(f"Duplicate backup member: {member.name}")
                    checksum = hashlib.sha256()
                    with (
                        blob_target(match[1]) if blob_target is not None else nullcontext()
                    ) as output:
                        _hash_member(tar, member, checksum, output)
                    if checksum.hexdigest() != match[1]:
                        raise BackupError(f"Blob checksum mismatch: {member.name}")
                    files[member.name] = (member.size, match[1])
                elif member.name == MANIFEST and member.size <= MAX_MANIFEST_BYTES:
                    with tar.extractfile(member) as stream:
                        manifest = json.load(stream)
                else:
                    raise BackupError(f"Unexpected backup member: {member.name}")
        if not isinstance(manifest, dict) or manifest.get("format") != FORMAT:
            raise BackupError("Missing or unsupported backup manifest")
        if not count or manifest["database"] != {
            "parts": count,
            "size": length,
            "sha256": database.hexdigest(),
        }:
            raise BackupError("Database dump does not match the manifest")
        expected = {item["path"]: (item["size"], item["sha256"]) for item in manifest["files"]}
        if len(expected) != len(manifest["files"]) or files != expected:
            raise BackupError("Blob inventory does not match the backup manifest")
    except (tarfile.TarError, ValueError, KeyError, TypeError) as error:
        raise BackupError("Backup archive or manifest is invalid") from error
    return manifest
