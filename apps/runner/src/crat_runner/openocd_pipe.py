"""Private Tcl pipe to Ubuntu OpenOCD. No sockets, inherited configuration or log output."""

import errno
import os
import select
import socket
import subprocess
import sys
from collections.abc import Callable, Generator
from contextlib import contextmanager
from tempfile import TemporaryDirectory
from time import monotonic

type Check = Callable[[], None]
_COMMAND = ("/usr/bin/openocd", "-f", "/proc/self/fd/4")
_MAX_REPLY = 32768
# Linux UAPI <linux/fcntl.h>. Some standalone Python builds omit the
# symbolic constants even when the host kernel implements file seals.
_DUPFD_CLOEXEC = 1024 + 6
_ADD_SEALS = 1024 + 9
_GET_SEALS = 1024 + 10
_SEALS = 0x01 | 0x02 | 0x04 | 0x08  # SEAL, SHRINK, GROW, WRITE
# Only descriptor numbers appear in argv. Remap after close_fds in an isolated
# interpreter, never via preexec_fn in a process that can have receiver threads.
_BOOT = """
import os, sys
for target, source in enumerate(sys.argv[1:3], 3):
    os.dup2(int(source), target)
os.execv(sys.argv[3], sys.argv[3:])
"""


def require_isolation() -> None:
    """Require denial at socket creation, including libjaylink's TCP fallback."""
    if sys.platform != "linux" or os.geteuid() == 0:
        raise PermissionError("unsupported_account")
    for domain in (socket.AF_INET, socket.AF_INET6):
        try:
            with socket.socket(domain, socket.SOCK_STREAM):
                raise PermissionError("network_available")
        except OSError as exc:
            if exc.errno not in (errno.EAFNOSUPPORT, errno.EPERM, errno.EACCES):
                raise


@contextmanager
def _sealed(content: bytes) -> Generator[int]:
    if sys.platform != "linux":
        raise OSError("linux_required")
    import fcntl

    fd = os.memfd_create("crat", os.MFD_ALLOW_SEALING | os.MFD_CLOEXEC)
    try:
        if os.write(fd, content) != len(content):
            raise OSError("short_write")
        os.lseek(fd, 0, os.SEEK_SET)
        fcntl.fcntl(fd, _ADD_SEALS, _SEALS)
        if fcntl.fcntl(fd, _GET_SEALS) != _SEALS:
            raise OSError("unsealed")
        source = fcntl.fcntl(fd, _DUPFD_CLOEXEC, 5)
        try:
            yield source
        finally:
            os.close(source)
    finally:
        os.close(fd)


class OpenOcdPipe:
    simulated = False

    def __init__(self) -> None:
        self._process: subprocess.Popen[bytes] | None = None
        self._directory: TemporaryDirectory[str] | None = None
        self._used = False

    def start(self, argv: tuple[str, ...], image: bytes, config: bytes, check: Check) -> None:
        if self._used or argv != _COMMAND or len(image) > 65536 or not 0 < len(config) <= 4096:
            raise ValueError("invalid_invocation")
        self._used = True
        check()
        require_isolation()
        self._directory = TemporaryDirectory(prefix="crat-swd-")
        home = self._directory.name
        try:
            with _sealed(image) as data, _sealed(config) as conf:
                check()
                self._process = subprocess.Popen(
                    (sys.executable, "-I", "-S", "-c", _BOOT, str(data), str(conf), *argv),
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    env={"PATH": "/usr/bin:/bin", "HOME": home, "LANG": "C"},
                    cwd=home,
                    close_fds=True,
                    pass_fds=(data, conf),
                    bufsize=0,
                )
                assert self._process.stdin and self._process.stdout
                os.set_blocking(self._process.stdin.fileno(), False)
                os.set_blocking(self._process.stdout.fileno(), False)
                check()
        except BaseException:
            self.close()
            raise

    def request(self, frame: bytes, check: Check) -> bytes:
        try:
            return self._exchange(frame, check)
        except BaseException:
            # A late response must never be accepted as the next command's reply.
            self.close()
            raise

    def _exchange(self, frame: bytes, check: Check) -> bytes:
        child = self._process
        if child is None or child.stdin is None or child.stdout is None:
            raise OSError("pipe_closed")
        if not 1 < len(frame) <= 4096 or not frame.endswith(b"\x1a") or frame.count(b"\x1a") != 1:
            raise ValueError("invalid_frame")
        reader, writer = child.stdout.fileno(), child.stdin.fileno()
        deadline = monotonic() + 10
        check()
        if child.poll() is not None or os.write(writer, frame) != len(frame):
            raise OSError("pipe_write_failed")
        reply = bytearray()
        while True:
            check()
            if monotonic() >= deadline:
                raise TimeoutError("pipe_timeout")
            if not select.select([reader], [], [], 0.05)[0]:
                continue
            part = os.read(reader, _MAX_REPLY + 1 - len(reply))
            if not part:
                raise OSError("unexpected_eof")
            reply.extend(part)
            if len(reply) > _MAX_REPLY:
                raise OSError("oversized_reply")
            if b"\x1a" in part:
                if reply.count(b"\x1a") != 1 or reply[-1] != 0x1A:
                    raise OSError("unexpected_reply")
                check()
                return bytes(reply)

    def close(self) -> None:
        child, self._process = self._process, None
        try:
            if child is not None:
                with child:
                    if child.poll() is None:
                        child.kill()
        finally:
            if self._directory:
                self._directory.cleanup()
                self._directory = None
