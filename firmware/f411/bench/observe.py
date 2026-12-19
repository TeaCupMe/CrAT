"""BCM27 input only. Linux GPIO character device v2 on Pi 3B / Ubuntu 24.04."""

import fcntl
import os
import struct
from pathlib import Path

import serial


def require(ok, msg):
    if not ok:
        raise RuntimeError(msg)


def open_line():
    with open("/dev/gpiochip0", "rb", buffering=0) as chip:
        info = bytearray(68)
        fcntl.ioctl(chip, 0x8044B401, info)
        label = info[32:64].split(b"\0")[0]
        require(label == b"pinctrl-bcm2835", f"unexpected GPIO controller: {label}")
        line = bytearray(256)
        struct.pack_into("I", line, 64, 27)
        fcntl.ioctl(chip, 0xC100B405, line)
        (flags,) = struct.unpack_from("Q", line, 72)
        require(not (flags & 0xB), f"BCM27 busy, active-low or output: flags {flags:x}")
        # gpio_v2_line_request contains 64 offsets, 32-byte label, config and sizes.
        req = bytearray(592)
        struct.pack_into("I", req, 0, 27)
        struct.pack_into("32sQ", req, 256, b"crat-f411", 4 | 16 | 32)
        struct.pack_into("II", req, 560, 1, 128)
        fcntl.ioctl(chip, 0xC250B407, req)
        (fd,) = struct.unpack_from("i", req, 588)
        os.set_blocking(fd, False)
        os.set_inheritable(fd, False)
        return fd


def level(fd):
    val = bytearray(struct.pack("QQ", 0, 1))
    fcntl.ioctl(fd, 0xC010B40E, val)
    return val[0] & 1


def events(fd):
    result = []
    while True:
        try:
            data = os.read(fd, 48 * 64)
        except BlockingIOError:
            return result
        require(data and len(data) % 48 == 0, "invalid GPIO event data")
        for stamp, edge, offset, seq in struct.iter_unpack("=QIII28x", data):
            require(offset == 27 and edge in (1, 2), "unexpected GPIO event")
            result.append((stamp, int(edge == 1), seq))


def uart():
    device = Path("/sys/class/tty/ttyUSB0/device").resolve(strict=True)
    require("1-1.4" in device.parts, "unexpected UART location")
    port = Path("/sys/bus/usb/devices/1-1.4")
    for field, expected in (("idVendor", "10c4"), ("idProduct", "ea60")):
        require((port / field).read_text().strip() == expected, "expected CP2102")
    return serial.Serial("/dev/ttyUSB0", 115200, timeout=0, write_timeout=0.25, exclusive=True)


if __name__ == "__main__":
    line = open_line()
    try:
        with uart() as u:
            print("Ready: CP2102", u.port, "115200 8N1, BCM27 INPUT, level", level(line))
            events(line)
    finally:
        os.close(line)
