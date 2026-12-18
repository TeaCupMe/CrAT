"""Immutable local blobs and PostgreSQL metadata. Never trust caller-supplied filenames."""

import hashlib
import os
import stat
import tempfile
from collections.abc import Generator
from contextlib import AbstractContextManager, ExitStack, contextmanager
from pathlib import Path
from typing import IO, Protocol
from uuid import UUID, uuid4

from sqlalchemy import Connection, Engine, text

from crat_contracts.common import Artifact

from .rest import ApiProblem

CHUNK = 256 * 1024


class IntegrityError(ValueError):
    """The size or SHA-256 digest differs from the expected metadata."""


class BlobStore(Protocol):
    def put(
        self,
        source: IO[bytes],
        *,
        max_bytes: int,
        expected_sha256: str | None = None,
        expected_size: int | None = None,
    ) -> Artifact: ...

    def verified(self, artifact: Artifact) -> AbstractContextManager[IO[bytes]]: ...

    def discard(self, object_id: UUID) -> None: ...


def _copy(source: IO[bytes], target: IO[bytes], limit: int) -> tuple[int, str]:
    size = 0
    digest = hashlib.sha256()
    while data := source.read(min(CHUNK, limit - size + 1)):
        size += len(data)
        if size > limit:
            raise IntegrityError("Превышен допустимый размер объекта")
        digest.update(data)
        target.write(data)
    return size, digest.hexdigest()


class LocalFiles:
    def __init__(self, root: Path):
        self.root = root.resolve()
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)

    def put(
        self,
        source: IO[bytes],
        *,
        max_bytes: int,
        expected_sha256: str | None = None,
        expected_size: int | None = None,
    ) -> Artifact:
        if max_bytes < 0 or (expected_size is not None and not 0 <= expected_size <= max_bytes):
            raise IntegrityError("Недопустимый размер объекта")
        limit = expected_size if expected_size is not None else max_bytes
        fd, filename = tempfile.mkstemp(dir=self.root, prefix=".part-")
        path = Path(filename)
        try:
            with os.fdopen(fd, "wb") as staged:
                size, digest = _copy(source, staged, limit)
                if expected_size is not None and size != expected_size:
                    raise IntegrityError("Размер объекта не совпадает")
                if expected_sha256 is not None and digest != expected_sha256:
                    raise IntegrityError("SHA-256 объекта не совпадает")
                artifact = Artifact(object_id=uuid4(), size_bytes=size, sha256=digest)
                staged.flush()
                os.fsync(staged.fileno())
            # Both operations publish a complete file and fail if the name is taken.
            destination = self.root / artifact.object_id.hex
            if os.name == "nt":
                path.rename(destination)
            else:
                os.link(path, destination)
                try:
                    directory = os.open(self.root, os.O_RDONLY)
                    try:
                        os.fsync(directory)
                    finally:
                        os.close(directory)
                except OSError:
                    destination.unlink()
                    raise
            return artifact
        finally:
            path.unlink(missing_ok=True)

    def discard(self, object_id: UUID) -> None:
        (self.root / object_id.hex).unlink(missing_ok=True)

    @contextmanager
    def verified(self, artifact: Artifact) -> Generator[IO[bytes], None, None]:
        path = self.root / artifact.object_id.hex
        if not stat.S_ISREG(path.lstat().st_mode):
            raise IntegrityError("Ожидается обычный файл")
        flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
        # Check a snapshot before exposing any bytes, even if the original changes later.
        with tempfile.SpooledTemporaryFile(max_size=4 * CHUNK, mode="w+b") as snapshot:
            with os.fdopen(os.open(path, flags), "rb") as source:
                size, digest = _copy(source, snapshot, artifact.size_bytes)
            if size != artifact.size_bytes or digest != artifact.sha256:
                raise IntegrityError("Повреждение объекта: размер или SHA-256 не совпадает")
            snapshot.seek(0)
            yield snapshot


def configured_files() -> LocalFiles:
    directory = os.getenv("CRAT_ARTIFACT_ROOT")
    if not directory or not Path(directory).is_absolute():
        raise ApiProblem(503, "unavailable")
    return LocalFiles(Path(directory))


class Artifacts:
    def __init__(self, connection: Connection, files: BlobStore):
        self.db = connection
        self.files = files

    def get(self, object_id: UUID) -> Artifact:
        row = (
            self.db.execute(
                text("""
            SELECT object_id, size_bytes, sha256 FROM artifacts
            WHERE object_id = :id AND deleted_at IS NULL
        """),
                {"id": object_id},
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            raise KeyError(object_id)
        return Artifact.model_validate(row)

    def find_by_sha256(self, digest: str) -> list[Artifact]:
        rows = self.db.execute(
            text("""
            SELECT object_id, size_bytes, sha256 FROM artifacts
            WHERE sha256 = :digest AND deleted_at IS NULL ORDER BY object_id
        """),
            {"digest": digest},
        ).mappings()
        return [Artifact.model_validate(row) for row in rows]

    def verified(
        self, object_id: UUID, *, expected_sha256: str | None = None
    ) -> AbstractContextManager[IO[bytes]]:
        artifact = self.get(object_id)
        if expected_sha256 is not None and artifact.sha256 != expected_sha256:
            raise IntegrityError("SHA-256 не соответствует идентификатору объекта")
        return self.files.verified(artifact)


class ArtifactWriter(Artifacts):
    def __init__(self, connection: Connection, files: BlobStore, cleanup: ExitStack):
        super().__init__(connection, files)
        self._cleanup = cleanup

    def put(
        self,
        source: IO[bytes],
        *,
        max_bytes: int,
        expected_sha256: str | None = None,
        expected_size: int | None = None,
    ) -> Artifact:
        artifact = self.files.put(
            source,
            max_bytes=max_bytes,
            expected_sha256=expected_sha256,
            expected_size=expected_size,
        )
        self._cleanup.callback(self.files.discard, artifact.object_id)
        self.db.execute(
            text("""
            INSERT INTO artifacts (object_id, size_bytes, sha256)
            VALUES (:object_id, :size_bytes, :sha256)
        """),
            artifact.model_dump(),
        )
        return artifact


@contextmanager
def artifact_transaction(engine: Engine, files: BlobStore) -> Generator[ArtifactWriter, None, None]:
    """Share writer.db with other repositories. Only this context commits the transaction."""
    with engine.begin() as conn, ExitStack() as cleanup:
        yield ArtifactWriter(conn, files, cleanup)
        # Once COMMIT is attempted its outcome may be unknown to us. Keep the files
        # in that case: an orphan can be reconciled, a lost committed object cannot.
        cleanup.pop_all()
