"""Exercise the Commander protocol exclusively through a fake process."""

import subprocess
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from crat_runner import jlink_capture as link
from crat_runner.instruments import DriverError


@pytest.fixture
def process(monkeypatch: pytest.MonkeyPatch) -> MagicMock:
    fake = MagicMock()
    fake.__enter__.return_value = fake
    fake.wait.return_value = 0
    fake.poll.return_value = 0
    monkeypatch.setattr(link, "sys", SimpleNamespace(platform="linux"))
    monkeypatch.setattr(link, "os", SimpleNamespace(geteuid=lambda: 1001))
    monkeypatch.setattr(
        link,
        "subprocess",
        SimpleNamespace(
            Popen=Mock(return_value=fake),
            DEVNULL=subprocess.DEVNULL,
            TimeoutExpired=subprocess.TimeoutExpired,
        ),
    )
    return fake


def test_refuses_unapproved_input(process: MagicMock) -> None:
    probe = link.Commander("123456789", 400, lambda: False)
    with pytest.raises(DriverError, match="engineering_approval_required"):
        probe.capture(32)
    assert probe.serial not in repr(probe)
    for n in (-1, 65537, True):
        with pytest.raises(ValueError):
            probe.capture(n)
    for bad in ("", "probe", " 1000", "1\n2", "-1"):
        with pytest.raises(ValueError):
            link.Commander(bad, 400, lambda: True)
    assert isinstance(link.subprocess.Popen, Mock)
    link.subprocess.Popen.assert_not_called()


def test_revocation_cancels_inflight_command(process: MagicMock) -> None:
    allowed = iter((True, True, True, False))
    process.wait.side_effect = subprocess.TimeoutExpired("fake", 0.1)
    process.poll.return_value = None
    with pytest.raises(DriverError, match="engineering_approval_required"):
        link.Commander("123456789", 200, lambda: next(allowed)).capture()
    process.kill.assert_called_once()
    process.wait.assert_called_once()


def test_bounded_capture_and_no_logging(
    process: MagicMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(link, "monotonic", Mock(side_effect=[1.0, 2.0]))
    process.poll.return_value = None
    with pytest.raises(DriverError, match="commander_timeout"):
        link.Commander("123456789", 200, lambda: True, 1).capture()
    process.kill.assert_called_once()


def test_failure_and_missing_result(process: MagicMock) -> None:
    driver = link.Commander("123456789", 100, lambda: True)
    process.wait.return_value = 2
    with pytest.raises(DriverError, match="commander_failed"):
        driver.capture()
    process.wait.return_value = 0
    with pytest.raises(DriverError, match="commander_io"):
        driver.capture()


@pytest.mark.parametrize(
    ("device", "size", "error"),
    [
        (0x10000431, 512, None),
        (0x10000431, 256, "unexpected_target"),
        (0x410, 512, "unexpected_target"),
    ],
)
@pytest.mark.parametrize("length", [0, 972])
def test_swd_script(
    process: MagicMock, device: int, size: int, error: str | None, length: int
) -> None:
    opened: list[Path] = []
    image = b"X" * length

    def respond(*, timeout: float) -> int:
        assert 0 < timeout <= 0.1
        assert isinstance(link.subprocess.Popen, Mock)
        args, options = link.subprocess.Popen.call_args
        work = options["cwd"]
        opened.append(work)
        assert options["stdin"] == options["stdout"] == options["stderr"] == subprocess.DEVNULL
        assert args[0][1:5] == ["-USB", "123456789", "-Device", "STM32F411CE"]
        assert args[0][-2:] == ["-CommandFile", "inspect.jlink"]
        lines = (work / "inspect.jlink").read_text("ascii").splitlines()
        assert lines == [
            "SaveBin idcode.bin 0xE0042000 4",
            "SaveBin flash-kib.bin 0x1FFF7A22 2",
            *(["SaveBin readback.bin 0x08000000 0x3CC"] if length else []),
            "Exit",
        ]
        (work / "idcode.bin").write_bytes(device.to_bytes(4, "little"))
        (work / "flash-kib.bin").write_bytes(size.to_bytes(2, "little"))
        if length:
            (work / "readback.bin").write_bytes(image)
        return 0

    process.wait.side_effect = respond
    driver = link.Commander("123456789", 100, lambda: True)
    if error:
        with pytest.raises(DriverError, match=error):
            driver.capture(length)
    else:
        result = driver.capture(length)
        assert result.image == image
        if length:
            result.verify(image)
            with pytest.raises(DriverError, match="readback_mismatch"):
                result.verify(b"Y" * length)
    assert len(opened) == 1 and not opened[0].exists()
