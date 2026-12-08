"""File storage for raw uploads.

Raw files are kept outside the database (they can be large) behind a small
interface, so the local-disk implementation used in development can later be
replaced by S3-compatible object storage without touching callers.

Files are *content-addressed*: the storage key contains the file's SHA-256
hash. Uploading identical bytes twice stores one file, and the key proves
which exact bytes a dataset version was built from.
"""

from __future__ import annotations

import hashlib
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Protocol

from insight_engine.core.errors import ValidationFailedError

CHUNK_SIZE = 1024 * 1024


@dataclass(frozen=True)
class StoredFile:
    key: str
    sha256: str
    size_bytes: int


class FileStorage(Protocol):
    def save(
        self, stream: BinaryIO, *, org_id: uuid.UUID, extension: str, max_bytes: int
    ) -> StoredFile: ...

    def path_for(self, key: str) -> Path: ...

    def delete(self, key: str) -> None: ...


class LocalFileStorage:
    """Stores files under ``<root>/uploads/<org_id>/<sha256>.<ext>``."""

    def __init__(self, root: str | Path) -> None:
        self._root = Path(root).resolve()

    def save(
        self, stream: BinaryIO, *, org_id: uuid.UUID, extension: str, max_bytes: int
    ) -> StoredFile:
        if not extension.isalnum():
            raise ValueError(f"invalid extension: {extension!r}")
        org_dir = self._root / "uploads" / str(org_id)
        org_dir.mkdir(parents=True, exist_ok=True)

        digest = hashlib.sha256()
        size = 0
        tmp_path = org_dir / f".tmp-{uuid.uuid4().hex}"
        try:
            with tmp_path.open("wb") as out:
                while chunk := stream.read(CHUNK_SIZE):
                    size += len(chunk)
                    # Enforce the limit while streaming: never buffer an
                    # oversized upload in memory or fill the disk with it.
                    if size > max_bytes:
                        raise ValidationFailedError(
                            f"File is larger than the {max_bytes // (1024 * 1024)} MB limit."
                        )
                    digest.update(chunk)
                    out.write(chunk)
            if size == 0:
                raise ValidationFailedError("The uploaded file is empty.")
            sha256 = digest.hexdigest()
            key = f"uploads/{org_id}/{sha256}.{extension}"
            final_path = self.path_for(key)
            if final_path.exists():
                tmp_path.unlink()  # identical content already stored
            else:
                os.replace(tmp_path, final_path)  # atomic rename
        finally:
            tmp_path.unlink(missing_ok=True)
        return StoredFile(key=key, sha256=sha256, size_bytes=size)

    def path_for(self, key: str) -> Path:
        path = (self._root / key).resolve()
        # Defence against path traversal ("../../etc/passwd" in a key).
        if not path.is_relative_to(self._root):
            raise ValueError("storage key escapes the storage root")
        return path

    def delete(self, key: str) -> None:
        self.path_for(key).unlink(missing_ok=True)


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()
