"""Deterministic virtual-only inputs shared with the demo service."""

from struct import pack
from uuid import UUID

from crat_contracts.hardware import Platform

from .simulation import Firmware

DEMO_LAB_ID = UUID("15aee64c-147f-4bef-894b-fcfc58f9e3fa")


def samples(platform: Platform) -> dict[Firmware, bytes]:
    # Two plausible vector words pass the same admission checks as all submissions.
    # The remaining bytes are a marker, not firmware for a physical device.
    header = pack("<II", platform.sram.start + platform.sram.size_bytes, platform.flash.start + 9)
    return {
        model: header + f"CrAT SIMULATION ONLY v1 {platform.id} {model.value}".encode("ascii")
        for model in (Firmware.REFERENCE, Firmware.PARTIAL)
    }


def identify(platform: Platform, image: bytes) -> Firmware:
    for model, sample in samples(platform).items():
        if image == sample:
            return model
    raise ValueError("Unknown virtual firmware")
