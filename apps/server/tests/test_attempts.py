from struct import pack

import pytest

from crat_server.attempts import image_error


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
    assert image_error(image)


def test_full_flash_and_empty_stack() -> None:
    assert image_error(pack("<II", 0x20005000, 0x0800FFFF) + bytes(65536 - 8)) is None
