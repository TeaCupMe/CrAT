"""Shared checks for a raw lab image linked at the platform's Flash origin."""

from struct import unpack_from

from crat_contracts.hardware import Platform

# Lab 1 has the same transfer limit on both boards, regardless of Flash capacity.
MAX_FIRMWARE_BYTES = 65_536


def image_error(image: bytes, platform: Platform) -> str | None:
    """Reject implausible vectors. A raw .bin cannot identify its intended MCU."""
    flash, ram = platform.flash, platform.sram
    if not 8 <= len(image) <= min(MAX_FIRMWARE_BYTES, flash.size_bytes):
        return "Проверьте размер файла .bin и наличие таблицы векторов."
    stack, reset = unpack_from("<II", image)
    # A descending stack can start one past the last byte of SRAM.
    if not ram.start < stack <= ram.start + ram.size_bytes or stack % 4:
        return "Начальный указатель стека должен быть выровнен и указывать на ОЗУ."
    offset = (reset & ~1) - flash.start
    if reset % 2 == 0 or not 8 <= offset <= len(image) - 2:
        return "Проверьте адрес обработчика сброса в образе и признак Thumb."
    return None
