from struct import pack

import pytest

from crat_scenario.hardware import get_platform
from crat_scenario.image import image_error

F103 = get_platform("stm32f103c8t6")
F411 = get_platform("stm32f411ceu6")


@pytest.mark.parametrize(
    "image",
    [
        b"",
        b"not bin",
        bytes(8),
        b"\x7fELF" + bytes(16),
        pack("<II", 0x20000000, 0x08000009) + bytes(2),
        pack("<II", 0x20005004, 0x08000009) + bytes(2),
        pack("<II", 0x20004FFF, 0x08000009) + bytes(2),
        pack("<II", 0x20005000, 0x08000008) + bytes(2),
        pack("<II", 0x20005000, 0x08000007) + bytes(2),
        pack("<II", 0x20005000, 0x08000009) + bytes(1),
        pack("<II", 0x20005000, 0x0800000B) + bytes(2),
        pack("<II", 0x20005000, 0x08000009) + bytes(65536 - 7),
    ],
)
def test_reject_invalid_vector_table(image: bytes) -> None:
    assert image_error(image, F103)


def test_full_flash_and_empty_stack() -> None:
    assert image_error(pack("<II", 0x20005000, 0x0800FFFF) + bytes(65536 - 8), F103) is None


def test_f411_stack_does_not_relax_delivery_or_reset_bounds() -> None:
    last = pack("<II", 0x20020000, 0x0800FFFF) + bytes(65536 - 8)
    assert image_error(last, F411) is None
    assert image_error(last, F103)
    assert image_error(last + b"x", F411)
    assert image_error(b"", F411)
    for stack in (0x20000000, 0x2001FFFF, 0x20020004):
        assert image_error(pack("<II", stack, 0x08000009) + bytes(2), F411)
    for reset in (0x08000007, 0x08000008, 0x0800000B, 0x08010001):
        assert image_error(pack("<II", 0x20020000, reset) + bytes(2), F411)
