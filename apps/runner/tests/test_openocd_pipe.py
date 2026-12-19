"""Run an isolated echo helper in place of OpenOCD. No hardware and no adapter libraries."""

import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from crat_runner import openocd_pipe as tcl

COMMAND = ("/usr/bin/openocd", "-f", "/proc/self/fd/4")


def check() -> None:
    pass


def test_fixed_executable_and_program_size() -> None:
    for argv, image in ((("/tmp/openocd",), b""), (COMMAND, bytes(65537))):
        with pytest.raises(ValueError, match="invalid_invocation"):
            tcl.OpenOcdPipe().start(argv, image, b"config", check)


@pytest.mark.skipif(sys.platform != "linux", reason="Linux memfd")
def test_writable_network_rejected() -> None:
    with patch.object(os, "geteuid", return_value=1001), patch.object(tcl.socket, "socket"):
        with pytest.raises(PermissionError, match="network_available"):
            tcl.require_isolation()


@pytest.mark.skipif(sys.platform != "linux", reason="Linux memfd")
@pytest.mark.parametrize("reply", [b"x\x1a", b"a\x1ab\x1a", b"x" * 32769, b""])
def test_private_descriptors_and_frames(tmp_path: Path, reply: bytes) -> None:
    child = tmp_path / "helper"
    child.write_text(
        f"""#!{sys.executable}
import errno, os, sys
assert os.listdir(".") == []
assert sys.argv[1:] == ["-f", "/proc/self/fd/4"]
assert "INHERITED" not in os.environ
for fd, expected in [(3,b"image"),(4,b"config")]:
    assert os.read(fd, 10) == expected
    try:
        os.pwrite(fd, b"!", 0)
    except OSError as error:
        assert error.errno == errno.EPERM
    else:
        raise AssertionError("descriptor not sealed")
assert os.read(0, 10) == b"test\\x1a"
os.write(1, {reply!r})
"""
    )
    child.chmod(0o700)
    command = (str(child), *COMMAND[1:])
    pipe = tcl.OpenOcdPipe()
    with (
        patch.object(tcl, "_COMMAND", command),
        patch.object(tcl, "require_isolation"),
        patch.dict(os.environ, {"INHERITED": "secret"}),
    ):
        pipe.start(command, b"image", b"config", check)
        try:
            if reply == b"x\x1a":
                assert pipe.request(b"test\x1a", check) == reply
            else:
                with pytest.raises(OSError):
                    pipe.request(b"test\x1a", check)
                with pytest.raises(OSError, match="pipe_closed"):
                    pipe.request(b"test\x1a", check)
        finally:
            pipe.close()
        with pytest.raises(ValueError):
            pipe.start(command, b"image", b"config", check)
