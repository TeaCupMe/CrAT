"""Shared H2 validation. Trust anchors come from the release or the source checkout."""

import re
from hashlib import sha256
from pathlib import Path

from crat_runner.jlink_capture import PLATFORM, check_identity
from crat_runner.pi_inventory import pinned
from crat_scenario.image import MAX_FIRMWARE_BYTES, image_error

TRIAL_PREFIX = "pa1-brr136-"
PAIR = ("reference", "partial")


class CheckError(ValueError):
    pass


def read_bounded(path: Path, limit: int) -> bytes:
    if path.is_symlink():
        raise CheckError("not_regular")
    with pinned(path) as selected:
        if not selected.is_file() or not 0 < selected.stat().st_size <= limit:
            raise CheckError("invalid_size")
        with selected.open("rb") as stream:
            data = stream.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise CheckError("invalid_size")
    return data


def parse_manifest(data: bytes, *, pa1_brr136: bool = False) -> dict[str, str]:
    checksums: dict[str, str] = {}
    prefix = re.escape(TRIAL_PREFIX) if pa1_brr136 else ""
    pattern = re.compile(r"([0-9a-f]{64})  " + prefix + r"([a-z]+)\.bin")
    for row in data.decode("ascii").splitlines():
        match = pattern.fullmatch(row)
        if not match or match[2] in checksums:
            raise CheckError("invalid_baseline")
        checksums[match[2]] = match[1]
    if any(key not in checksums for key in PAIR) or len(set(checksums.values())) != len(checksums):
        raise CheckError("invalid_baseline")
    return checksums


def validate_pair(
    directory: Path, manifest: bytes, *, pa1_brr136: bool = False
) -> dict[str, bytes]:
    checksums = parse_manifest(manifest, pa1_brr136=pa1_brr136)
    prefix = TRIAL_PREFIX if pa1_brr136 else ""
    pair: dict[str, bytes] = {}
    for key in PAIR:
        data = read_bounded(directory / (prefix + key + ".bin"), MAX_FIRMWARE_BYTES)
        if data[8:].startswith(b"CrAT SIMULATION ONLY"):
            raise CheckError("virtual_image")
        if image_error(data, PLATFORM):
            raise CheckError("invalid_vectors")
        if sha256(data).hexdigest() != checksums[key]:
            raise CheckError("unknown_" + key)
        pair[key] = data
    return pair


def verify_readback(key: str, image: bytes, records: Path) -> None:
    if key not in PAIR:
        raise CheckError("unknown_role")
    idcode = read_bounded(records / f"{key}.idcode.bin", 4)
    size_kib = read_bounded(records / f"{key}.flash-kib.bin", 2)
    try:
        check_identity(idcode, size_kib)
    except ValueError as error:
        raise CheckError("unexpected_target") from error
    if read_bounded(records / f"{key}.readback.bin", MAX_FIRMWARE_BYTES) != image:
        raise CheckError("readback_mismatch_" + key)
