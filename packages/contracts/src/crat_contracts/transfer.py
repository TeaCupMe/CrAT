"""Checks for a runner receiving a pinned file or resuming a result upload."""

from hashlib import sha256
from uuid import UUID

from .api import Assignment, UploadPlan
from .attempts import VersionRef
from .common import Artifact
from .measurements import ResultManifest


def verify_download(
    expected: VersionRef | Artifact, data: bytes, *, length: int, digest: str
) -> None:
    """Check the response metadata and the immutable reference before using the file."""
    if len(data) != length or (isinstance(expected, Artifact) and length != expected.size_bytes):
        raise ValueError("Unexpected file size")
    if digest != expected.sha256 or sha256(data).hexdigest() != digest:
        raise ValueError("File checksum mismatch")


def run_file(assignment: Assignment, kind: str) -> VersionRef | Artifact:
    match kind:
        case "firmware":
            return assignment.firmware
        case "scenario":
            return assignment.scenario
        case "profile":
            return assignment.profile
        case _:
            raise ValueError("Unknown file kind")


def part_count(size: int, block_size: int) -> int:
    return (size + block_size - 1) // block_size


def part_bounds(size: int, block_size: int, index: int) -> tuple[int, int]:
    if not 0 <= index < part_count(size, block_size):
        raise ValueError("Block index out of range")
    start = index * block_size
    return start, min(size, start + block_size)


def missing_blocks(
    plan: UploadPlan, manifest_bytes: bytes
) -> dict[tuple[UUID, int], tuple[int, int]]:
    """Resolve validated upload coordinates to half-open byte ranges."""
    if sha256(manifest_bytes).hexdigest() != plan.manifest_sha256:
        raise ValueError("Unexpected manifest hash")
    manifest = ResultManifest.model_validate_json(manifest_bytes)
    if manifest.run_id != plan.run_id:
        raise ValueError("Unexpected run")
    sizes = {item.object_id: item.size_bytes for item in manifest.objects}
    blocks: dict[tuple[UUID, int], tuple[int, int]] = {}
    for entry in plan.missing:
        if entry.object_id not in sizes:
            raise ValueError("Unknown object")
        for index in entry.indices:
            blocks[entry.object_id, index] = part_bounds(
                sizes[entry.object_id], plan.block_size_bytes, index
            )
    return blocks
