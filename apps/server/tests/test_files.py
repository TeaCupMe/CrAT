import hashlib
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pytest

from crat_server.artifacts import CHUNK, IntegrityError, LocalFiles


def test_stream_and_verified_snapshot(tmp_path: Path) -> None:
    files = LocalFiles(tmp_path)
    data = bytes(range(256)) * 5000
    digest = hashlib.sha256(data).hexdigest()
    saved = files.put(
        BytesIO(data), max_bytes=len(data), expected_size=len(data), expected_sha256=digest
    )
    assert saved.size_bytes == len(data) and saved.sha256 == digest
    path = tmp_path / saved.object_id.hex
    with files.verified(saved) as snapshot:
        path.write_bytes(b"x" * len(data))
        assert snapshot.read() == data
    with pytest.raises(IntegrityError, match="SHA-256"), files.verified(saved):
        pytest.fail("Corrupt data must never be exposed")
    path.write_bytes(b"x")
    with pytest.raises(IntegrityError), files.verified(saved):
        pytest.fail("Truncated object")
    path.unlink()
    with pytest.raises(FileNotFoundError), files.verified(saved):
        pytest.fail("Missing object")


def test_invalid_writes_leave_no_files(tmp_path: Path) -> None:
    files = LocalFiles(tmp_path)
    with pytest.raises(IntegrityError):
        files.put(BytesIO(b"abc"), max_bytes=3, expected_sha256="0" * 64)
    with pytest.raises(IntegrityError):
        files.put(BytesIO(b"abc"), max_bytes=4, expected_size=4)
    with pytest.raises(IntegrityError):
        files.put(BytesIO(b"abc"), max_bytes=2)
    with pytest.raises(IntegrityError):
        files.put(BytesIO(b"abc"), max_bytes=2, expected_size=3)
    assert not list(tmp_path.iterdir())


def test_partial_read_error_and_collision(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    class Broken(BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            if self.tell():
                raise OSError("interrupted")
            return super().read(size)

    files = LocalFiles(tmp_path)
    with pytest.raises(OSError, match="interrupted"):
        files.put(Broken(b"1" * CHUNK), max_bytes=CHUNK + 1)
    assert not list(tmp_path.iterdir())
    fixed = uuid4()
    monkeypatch.setattr("crat_server.artifacts.uuid4", lambda: fixed)
    original = files.put(BytesIO(b""), max_bytes=0)
    with pytest.raises(FileExistsError):
        files.put(BytesIO(b"data"), max_bytes=4)
    assert list(tmp_path.iterdir()) == [tmp_path / fixed.hex]
    with files.verified(original) as snapshot:
        assert snapshot.read() == b""
