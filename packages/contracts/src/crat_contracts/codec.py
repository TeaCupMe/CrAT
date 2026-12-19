"""K3 binary objects. Timestamps are original monotonic nanoseconds, never interpolated."""

from struct import Struct

from .bundle import JournalIndex, JournalStep, uart_mode
from .measurements import Event

EMPTY_TX = "uart.send.timeout.empty"

_HEADER = Struct("<4sBBI")
_PAIR = Struct("<QB")
_TX, _RX, _GPIO, _SAMPLES = 1, 2, 3, 4
_MAX_NS = 2**53 - 1


def _header(kind: int, count: int) -> bytes:
    if count > 0xFFFFFFFF:
        raise ValueError("Too many records")
    return _HEADER.pack(b"CRAT", 1, kind, count)


def _body(data: bytes, expected: int) -> memoryview:
    if len(data) < _HEADER.size:
        raise ValueError("Truncated object header")
    magic, version, kind, count = _HEADER.unpack_from(data)
    if (magic, version, kind) != (b"CRAT", 1, expected):
        raise ValueError("Wrong object format, version or kind")
    width = 1 if expected in (_TX, _SAMPLES) else _PAIR.size
    if len(data) != _HEADER.size + count * width:
        raise ValueError("Wrong object length")
    return memoryview(data)[_HEADER.size :]


def encode_tx(data: bytes) -> bytes:
    if not data:
        raise ValueError("Empty transmission")
    return _header(_TX, len(data)) + data


def decode_tx(data: bytes) -> bytes:
    raw = _body(data, _TX)
    if not raw:
        raise ValueError("Empty transmission")
    return bytes(raw)


def _check_time(previous: int, at: int) -> None:
    if type(at) is not int or not previous <= at <= _MAX_NS:
        raise ValueError("Invalid or unordered timestamp")


def encode_rx(data: bytes, times: tuple[int, ...]) -> bytes:
    if len(data) != len(times):
        raise ValueError("One timestamp required per byte")
    result = bytearray(_header(_RX, len(data)))
    previous = 0
    for at, value in zip(times, data, strict=True):
        _check_time(previous, at)
        result.extend(_PAIR.pack(at, value))
        previous = at
    return bytes(result)


def decode_rx(data: bytes) -> tuple[bytes, tuple[int, ...]]:
    values = bytearray()
    times: list[int] = []
    for at, value in _PAIR.iter_unpack(_body(data, _RX)):
        _check_time(times[-1] if times else 0, at)
        times.append(at)
        values.append(value)
    return bytes(values), tuple(times)


def encode_edges(edges: tuple[tuple[int, bool], ...]) -> bytes:
    result = bytearray(_header(_GPIO, len(edges)))
    previous = 0
    for at, level in edges:
        _check_time(previous, at)
        if type(level) is not bool:
            raise ValueError("Invalid GPIO level")
        result.extend(_PAIR.pack(at, level))
        previous = at
    return bytes(result)


def decode_edges(data: bytes) -> tuple[tuple[int, bool], ...]:
    edges: list[tuple[int, bool]] = []
    for at, level in _PAIR.iter_unpack(_body(data, _GPIO)):
        _check_time(edges[-1][0] if edges else 0, at)
        if level not in (0, 1):
            raise ValueError("Invalid GPIO level")
        edges.append((at, bool(level)))
    return tuple(edges)


def _check_samples(data: bytes, channels: int) -> None:
    if type(channels) is not int or not 1 <= channels <= 8:
        raise ValueError("Expected one to eight sample channels")
    if channels < 8 and max(data, default=0) >= 1 << channels:
        raise ValueError("Nonzero unused sample bits")


def encode_samples(data: bytes, channels: int) -> bytes:
    """Pack one byte per tick, first channel in the least significant bit."""
    _check_samples(data, channels)
    return _header(_SAMPLES, len(data)) + data


def decode_samples(data: bytes, channels: int) -> bytes:
    raw = bytes(_body(data, _SAMPLES))
    _check_samples(raw, channels)
    return raw


def check_empty_tx(index: JournalIndex, step: JournalStep, event: Event) -> None:
    """A deadline before the first full frame is an event, never a zero-byte TX object."""
    if (
        event.name != EMPTY_TX
        or step.operation != "uart.send"
        or step.status != "timeout"
        or step.measurement != step.path
        or step.detail not in ("continue", "skip_iteration", "skip_test", "abort_scenario")
        or not step.endpoint
        or step.reading is None
        or step.reading.status is not None
        or step.reading.first_loss_ns is not None
        or event.start_ns != event.end_ns
        or event.start_ns != step.start_ns
        or event.clock_id != index.clock_id
        or not event.quality.complete
        or event.quality.timing_uncertainty_ns != 0
        or not any(
            route.capability == "uart"
            and route.endpoint == step.endpoint
            and route.instrument == event.source.instrument
            and route.channel == event.source.channel
            for route in index.bindings
        )
    ):
        raise ValueError("Invalid empty UART transmission event")
    mode = uart_mode(index.requirements, step.endpoint)
    halves = (
        2 * (1 + mode.data_bits + int(mode.parity != "none"))
        + {"1": 2, "1.5": 3, "2": 4}[mode.stop_bits]
    )
    if not 0 < (step.end_ns - step.start_ns) * mode.baudrate < halves * 500_000_000:
        raise ValueError("Impossible empty UART prefix")
