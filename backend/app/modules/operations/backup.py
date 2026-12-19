"""Local backup creation, verification and retention."""

import errno
import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import tempfile
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime
from pathlib import Path
from time import monotonic
from uuid import uuid4

from psycopg.conninfo import conninfo_to_dict, make_conninfo

from app.database import _conninfo, database_connection
from app.modules.models.context_budget import TOKENIZER_REPO, TOKENIZER_REVISION, TOKENIZER_SHA256
from app.modules.models.local_inference import (
    BGE,
    BGE_WEIGHTS,
    BGE_WEIGHTS_SHA256,
    RERANKER,
    RERANKER_WEIGHTS,
    RERANKER_WEIGHTS_SHA256,
)
from app.modules.operations import maintenance
from app.modules.operations.backup_archive import BackupError, read_archive, write_archive
from app.modules.operations.recovery_models import FEATURES, visual_models
from app.modules.resources.storage import (
    BlobUnavailable,
    LocalBlobStore,
    _directory_info,
    _regular_file,
)

BACKUP_NAME = re.compile(r"cxo-(\d{8}T\d{12}Z)-[a-f0-9]{12}\.tar\.age")
DEFAULT_WAIT_SECONDS = 600
DEFAULT_BACKUP_DIR = Path("/srv/cxo-diag/backups")

_BLOB_VERSIONS = """
    SELECT blob_digest, 'document_version', id::text, version_no FROM document_version
    UNION ALL
    SELECT pdf_digest, 'report_version', id::text, version_no
      FROM report_version WHERE pdf_digest IS NOT NULL
    UNION ALL
    SELECT cache.blob_digest, 'report_pdf_cache', version.id::text, version.version_no
      FROM report_pdf_cache AS cache JOIN report_version AS version
      ON cache.report_version_id = version.id
    ORDER BY 1, 2, 3, 4
"""


def backup_directory(data: Path, target: Path) -> Path:
    if not data.is_absolute() or not target.is_absolute():
        raise BackupError("Data and backup directories must be absolute paths")
    data, target = data.resolve(), target.resolve()
    if data == target or data in target.parents or target in data.parents:
        raise BackupError("Data and backup must use separate, non-nested directories")
    try:
        for path in (data, target):
            for directory in (*reversed(path.parents), path):
                _directory_info(directory, create=False)
    except (BlobUnavailable, OSError) as error:
        raise BackupError("Data and backup directories must exist and be accessible") from error
    if os.path.samefile(data, target):
        raise BackupError("Data and backup must use separate directories")
    return target


def check_space(target: Path, estimate: int) -> None:
    needed = (estimate * 3 + 1) // 2
    available = shutil.disk_usage(target)[2]
    if available < needed:
        raise BackupError(f"Insufficient backup space: need {needed} bytes, have {available}")


def _estimate(connection):
    return connection.execute(
        """
        SELECT pg_database_size(current_database())
             + COALESCE((SELECT sum(byte_size + 1024)::bigint FROM file_blob), 0)
             + 10240
        """
    ).fetchone()[0]


def _check_database_space(connection, target):
    # pg_database_size may scan many files. Limit the longer timeout to this check,
    # including when the maintenance connection is in autocommit mode.
    with connection.transaction():
        connection.execute("SET LOCAL statement_timeout = '15s'")
        check_space(target, _estimate(connection))


def preflight(data: Path, target: Path) -> Path:
    target = backup_directory(data, target)
    with database_connection() as connection:
        _check_database_space(connection, target)
    return target


def _model_metadata():
    root = Path(os.environ.get("CXO_MODEL_CACHE", "/var/lib/cxo-models"))
    models = []
    for repo, revision, filename, known in (
        (f"BAAI/{BGE[0]}", BGE[1], BGE_WEIGHTS, BGE_WEIGHTS_SHA256),
        (f"BAAI/{RERANKER[0]}", RERANKER[1], RERANKER_WEIGHTS, RERANKER_WEIGHTS_SHA256),
        (TOKENIZER_REPO, TOKENIZER_REVISION, "tokenizer.json", TOKENIZER_SHA256),
    ):
        relative = Path("weights") / repo.split("/")[-1] / revision / filename
        hf_snapshot = (
            root
            / "huggingface"
            / "hub"
            / ("models--" + repo.replace("/", "--"))
            / "snapshots"
            / revision
            / filename
        )
        source = root / relative
        if not source.is_file():
            source = hf_snapshot
        if source.is_file():
            with source.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            status = "present" if actual == known else "checksum_mismatch"
        else:
            status = "missing"
        models.append(
            {
                "model": repo,
                "revision": revision,
                "path": relative.as_posix(),
                "sha256": known,
                "status": status,
                "feature": FEATURES[repo],
            }
        )
    for entry in visual_models():
        source = root / entry["path"]
        status = "missing"
        if source.is_file():
            with source.open("rb") as stream:
                actual = hashlib.file_digest(stream, "sha256").hexdigest()
            status = "present" if actual == entry["sha256"] else "checksum_mismatch"
        models.append(entry | {"status": status})
    return models


def file_inventory(connection):
    versions = defaultdict(list)
    for digest, kind, version_id, version_no in connection.execute(_BLOB_VERSIONS):
        versions[digest].append({"type": kind, "id": version_id, "version": version_no})
    return [
        {"path": f"blobs/{digest}", "size": size, "sha256": digest, "versions": versions[digest]}
        for digest, size in connection.execute(
            "SELECT digest, byte_size FROM file_blob ORDER BY digest"
        )
    ]


def _manifest(connection, started, hint, models):
    revision = connection.execute("SELECT version_num FROM alembic_version").fetchone()[0]
    return {
        "created_at": started.isoformat(),
        "revision": revision,
        "database_bytes": connection.execute(
            "SELECT pg_database_size(current_database())"
        ).fetchone()[0],
        "passphrase_hint": hint,
        "files": file_inventory(connection),
        "models": models,
        "external_credentials": {"DEEPSEEK_API_KEY": "reconfiguration_required"},
    }


@contextmanager
def _child(args, **options):
    with subprocess.Popen(args, **options) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            if process.stdin:
                with suppress(OSError):
                    process.stdin.close()


def _dump_arguments(snapshot):
    params = conninfo_to_dict(_conninfo())
    password = params.pop("password", None)
    env = os.environ.copy()
    env.pop("DEEPSEEK_API_KEY", None)
    if password is not None:
        env["PGPASSWORD"] = password
    return [
        "pg_dump",
        "--no-password",
        "--format=custom",
        "--lock-wait-timeout=5s",
        "--snapshot",
        snapshot,
        "--dbname",
        make_conninfo(**params),
    ], env


def _age_program():
    program = shutil.which("age-stream")
    if not program:
        raise BackupError("age-stream executable is missing")
    return program


def _send_passphrase(stream, passphrase):
    secret = passphrase.encode("utf-8")
    if not 0 < len(secret) <= 4096:
        raise BackupError("Enter a non-empty passphrase of up to 4096 UTF-8 bytes")
    stream.write(struct.pack(">I", len(secret)))
    stream.write(secret)
    stream.flush()


def _encrypt(output, data, manifest, passphrase, snapshot):
    dump_args, dump_env = _dump_arguments(snapshot)
    with _child(
        [_age_program(), "encrypt"],
        stdin=subprocess.PIPE,
        stdout=output,
        stderr=subprocess.DEVNULL,
    ) as age:
        try:
            _send_passphrase(age.stdin, passphrase)
            with _child(
                dump_args,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                env=dump_env,
            ) as dump:
                write_archive(age.stdin, dump.stdout, LocalBlobStore(data), manifest)
                if dump.wait() != 0:
                    raise BackupError("pg_dump did not complete successfully")
            age.stdin.close()
        except OSError as error:
            # Windows can report a closed child pipe as EINVAL instead of EPIPE.
            if error.errno == errno.EPIPE or (os.name == "nt" and error.errno == errno.EINVAL):
                raise BackupError("age encryption stopped before archiving completed") from error
            raise
        if age.wait() != 0:
            raise BackupError("age encryption failed")


@contextmanager
def _staged(target: Path) -> Iterator[tuple[object, Path]]:
    with tempfile.NamedTemporaryFile(
        mode="w+b",
        dir=target,
        prefix=".cxo-",
        suffix=".partial",
        delete=False,
    ) as stream:
        path = Path(stream.name)
        try:
            yield stream, path
        finally:
            stream.close()
            path.unlink(missing_ok=True)


def _publish(stream, temporary, final):
    stream.flush()
    os.fsync(stream.fileno())
    stream.close()
    os.replace(temporary, final)


def create_backup(data, target, passphrase, hint, wait_seconds):
    target = preflight(data, target)
    _age_program()
    if not shutil.which("pg_dump"):
        raise BackupError("pg_dump executable is missing")
    models = _model_metadata()
    with maintenance.maintenance_session() as window:
        requested = monotonic()
        window.wait(wait_seconds)
        print(f"Maintenance drain completed in {monotonic() - requested:.2f}s.", flush=True)
        connection = window.connection
        _check_database_space(connection, target)
        started = datetime.now(UTC)
        final = target / f"cxo-{started:%Y%m%dT%H%M%S%fZ}-{uuid4().hex[:12]}.tar.age"
        with _staged(target) as (output, temporary):
            # The dump and file inventory describe exactly the same database snapshot.
            with connection.transaction():
                connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
                snapshot = connection.execute("SELECT pg_export_snapshot()").fetchone()[0]
                manifest = _manifest(connection, started, hint, models)
                _encrypt(output, data, manifest, passphrase, snapshot)
            _publish(output, temporary, final)
    return final


def _backup_file(target: Path, name: str) -> Path:
    if not BACKUP_NAME.fullmatch(name):
        raise BackupError("Select a backup filename listed by cxo-maint list")
    path = target / name
    try:
        _regular_file(path)
    except (BlobUnavailable, OSError) as error:
        raise BackupError(f"Backup is missing or unsafe: {name}") from error
    return path


def _mark_path(path):
    return path.with_suffix(".age.verified.json")


def _fingerprint(info):
    return [info.st_size, info.st_mtime_ns, info.st_ctime_ns, info.st_dev, info.st_ino]


def verify_backup(
    target: Path, name: str, passphrase: str, *, database_target=None, blob_target=None
):
    path = _backup_file(target, name)
    before = _fingerprint(path.stat())
    with _child(
        [_age_program(), "decrypt", str(path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    ) as age:
        try:
            _send_passphrase(age.stdin, passphrase)
            age.stdin.close()
            manifest = read_archive(
                age.stdout, database_target=database_target, blob_target=blob_target
            )
        except (BackupError, BrokenPipeError) as error:
            with suppress(BrokenPipeError):
                age.stdin.close()
            for _ in iter(lambda: age.stdout.read(1024 * 1024), b""):
                pass
            if age.wait() != 0:
                raise BackupError(
                    "age decryption failed (wrong passphrase or damaged backup)"
                ) from error
            raise
        for _ in iter(lambda: age.stdout.read(1024 * 1024), b""):
            pass
        if age.wait() != 0:
            raise BackupError("age decryption failed (wrong passphrase or damaged backup)")
    if _fingerprint(_regular_file(path)) != before:
        raise BackupError("Backup changed during verification")
    with _staged(target) as (stream, temporary):
        stream.write(
            json.dumps(
                {
                    "file": before,
                    "verified_at": datetime.now(UTC).isoformat(),
                }
            ).encode()
        )
        _publish(stream, temporary, _mark_path(path))
    return manifest


def describe_backup(path):
    info = _regular_file(path)
    verified_at = None
    try:
        mark = _mark_path(path)
        if stat.S_ISREG(mark.lstat().st_mode) and not mark.is_symlink():
            data = json.loads(mark.read_bytes())
            if data["file"] == _fingerprint(info):
                verified_at = data["verified_at"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    stamp = BACKUP_NAME.fullmatch(path.name)[1]
    created_at = datetime.strptime(stamp, "%Y%m%dT%H%M%S%fZ").replace(tzinfo=UTC)
    return {
        "name": path.name,
        "created_at": created_at.isoformat(),
        "size": info.st_size,
        "verified_at": verified_at,
    }


def list_backups(target):
    results = []
    for path in sorted(target.iterdir(), reverse=True):
        if BACKUP_NAME.fullmatch(path.name):
            with suppress(BlobUnavailable, OSError, ValueError):
                results.append(describe_backup(path))
    return results


def clean_backups(target, names, preview, confirm):
    if len(names) != len(set(names)):
        raise BackupError("List each backup only once")
    paths = [_backup_file(target, name) for name in names]
    before = [_fingerprint(_regular_file(path)) for path in paths]
    preview([describe_backup(path) for path in paths])
    if not confirm():
        return 0
    try:
        current = [_fingerprint(_regular_file(path)) for path in paths]
    except (BlobUnavailable, OSError):
        current = []
    if before != current:
        raise BackupError("Backup selection changed after preview; repeat the cleanup")
    for path in paths:
        path.unlink()
        _mark_path(path).unlink(missing_ok=True)
    return len(paths)
