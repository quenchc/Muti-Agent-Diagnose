from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from threading import Barrier

import pytest

from app.modules.resources.storage import (
    BlobTooLarge,
    BlobUnavailable,
    LocalBlobStore,
    StoredBlob,
    configured_store,
)

PAYLOAD = b"abc"
DIGEST = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


def test_configured_store_persists_across_instances(tmp_path, monkeypatch):
    root = tmp_path / "data"
    monkeypatch.setenv("CXO_DATA_PATH", str(root))

    stored = configured_store().put(BytesIO(PAYLOAD), max_bytes=len(PAYLOAD))

    assert stored == StoredBlob(digest=DIGEST, byte_size=len(PAYLOAD))
    assert configured_store().read(stored.digest, stored.byte_size) == PAYLOAD
    assert (root / "blobs" / DIGEST).read_bytes() == PAYLOAD


def test_concurrent_uploads_publish_one_complete_blob(tmp_path):
    barrier = Barrier(4, timeout=10)

    def upload():
        store = LocalBlobStore(tmp_path)
        barrier.wait()
        stored = store.put(BytesIO(PAYLOAD), max_bytes=len(PAYLOAD))
        assert store.read(stored.digest, stored.byte_size) == PAYLOAD
        return stored

    with ThreadPoolExecutor(max_workers=4) as workers:
        results = list(workers.map(lambda _: upload(), range(4)))

    assert set(results) == {StoredBlob(digest=DIGEST, byte_size=len(PAYLOAD))}
    assert list((tmp_path / "blobs").iterdir()) == [tmp_path / "blobs" / DIGEST]


def test_upload_limit_consumes_only_one_byte_over_and_cleans_staging(tmp_path):
    store = LocalBlobStore(tmp_path)
    source = BytesIO(b"longer than the limit")

    with pytest.raises(BlobTooLarge):
        store.put(source, max_bytes=3)

    assert source.tell() == 4
    assert not [path for path in tmp_path.rglob("*") if path.is_file()]


@pytest.mark.parametrize("contents", [None, b"different length", b"abd"])
def test_read_rejects_missing_or_corrupt_blob(tmp_path, contents):
    store = LocalBlobStore(tmp_path)
    stored = store.put(BytesIO(PAYLOAD), max_bytes=len(PAYLOAD))
    path = tmp_path / "blobs" / stored.digest
    if contents is None:
        path.unlink()
    else:
        path.write_bytes(contents)

    with pytest.raises(BlobUnavailable):
        store.read(stored.digest, stored.byte_size)


@pytest.mark.parametrize(
    ("digest", "size"),
    [("../data", 3), (DIGEST.upper(), 3), (DIGEST, -1), (DIGEST, True), (DIGEST, 2)],
)
def test_read_rejects_invalid_identity(tmp_path, digest, size):
    store = LocalBlobStore(tmp_path)
    store.put(BytesIO(PAYLOAD), max_bytes=len(PAYLOAD))

    with pytest.raises(BlobUnavailable):
        store.read(digest, size)


def test_missing_storage_configuration_is_unavailable(monkeypatch):
    monkeypatch.delenv("CXO_DATA_PATH", raising=False)

    with pytest.raises(BlobUnavailable):
        configured_store()


def test_linked_blob_directory_is_rejected(tmp_path):
    root = tmp_path / "data"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    try:
        (root / "blobs").symlink_to(outside, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"Symlinks are unavailable: {exc}")

    with pytest.raises(BlobUnavailable):
        LocalBlobStore(root).put(BytesIO(PAYLOAD), max_bytes=len(PAYLOAD))

    assert not list(outside.iterdir())


def test_linked_blob_is_rejected_even_when_contents_match(tmp_path):
    store = LocalBlobStore(tmp_path)
    stored = store.put(BytesIO(PAYLOAD), max_bytes=len(PAYLOAD))
    path = tmp_path / "blobs" / stored.digest
    outside = tmp_path / "outside"
    outside.write_bytes(PAYLOAD)
    path.unlink()
    try:
        path.symlink_to(outside)
    except OSError as exc:
        pytest.skip(f"Symlinks are unavailable: {exc}")

    with pytest.raises(BlobUnavailable):
        store.read(stored.digest, stored.byte_size)
    with pytest.raises(BlobUnavailable):
        store.put(BytesIO(PAYLOAD), max_bytes=len(PAYLOAD))

    assert path.is_symlink()
    assert outside.read_bytes() == PAYLOAD
