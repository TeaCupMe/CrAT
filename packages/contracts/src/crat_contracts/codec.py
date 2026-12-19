"""K3 binary objects. Timestamps are original monotonic nanoseconds, never interpolated."""

from struct import Struct

from .bundle import IndexedStep, Journal, RecordRef, uart_mode
from .measurements import Event, UartStream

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


def check_empty_tx(index: Journal, step: IndexedStep, event: Event) -> None:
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


# Linux read() blocks have their own kind. Equal timestamps do not merge reads.
_RX_BLOCKS = 5
_BLOCK = Struct("<QI")
_MAX_RX = 65_536
_MAX_BLOCK = 4_096


def encode_rx_blocks(data: bytes, times: tuple[int, ...], sizes: tuple[int, ...]) -> bytes:
    """Encode ordered read fragments; every byte of a fragment shares the host timestamp."""
    if len(data) != len(times) or len(data) > _MAX_RX or len(sizes) > len(data):
        raise ValueError("Invalid UART block dimensions")
    output = bytearray(_header(_RX_BLOCKS, len(sizes)))
    previous = offset = 0
    for size in sizes:
        if type(size) is not int or not 1 <= size <= min(_MAX_BLOCK, len(data) - offset):
            raise ValueError("Invalid UART block size")
        at = times[offset]
        _check_time(previous, at)
        end = offset + size
        if any(type(value) is not int or value != at for value in times[offset:end]):
            raise ValueError("Mixed timestamps in UART block")
        output.extend(_BLOCK.pack(at, size))
        output.extend(data[offset:end])
        offset, previous = end, at
    if offset != len(data):
        raise ValueError("Unassigned UART bytes")
    return bytes(output)


def rx_block_dimensions(data: bytes) -> tuple[int, int]:
    """Validate every extent and count before allocating any expanded byte vectors."""
    if len(data) < _HEADER.size:
        raise ValueError("Truncated UART block header")
    magic, version, kind, count = _HEADER.unpack_from(data)
    total = len(data) - _HEADER.size - count * _BLOCK.size
    if (magic, version, kind) != (b"CRAT", 1, _RX_BLOCKS) or not count <= total <= _MAX_RX:
        raise ValueError("Invalid UART block header")
    previous = 0
    offset = _HEADER.size
    for _ in range(count):
        if len(data) < offset + _BLOCK.size:
            raise ValueError("Truncated UART block metadata")
        at, size = _BLOCK.unpack_from(data, offset)
        _check_time(previous, at)
        previous = at
        offset += _BLOCK.size
        if not 1 <= size <= min(_MAX_BLOCK, len(data) - offset):
            raise ValueError("Invalid UART block extent")
        offset += size
    if offset != len(data):
        raise ValueError("Trailing UART block data")
    return count, total


def decode_rx_blocks(data: bytes) -> tuple[bytes, tuple[int, ...], tuple[int, ...]]:
    count, _ = rx_block_dimensions(data)
    values = bytearray()
    times: list[int] = []
    sizes: list[int] = []
    offset = _HEADER.size
    for _ in range(count):
        at, size = _BLOCK.unpack_from(data, offset)
        offset += _BLOCK.size
        values.extend(data[offset : offset + size])
        times.extend([at] * size)
        sizes.append(size)
        offset += size
    return bytes(values), tuple(times), tuple(sizes)


def check_block_budget(blocks: int, payload: int) -> None:
    if blocks > 65_536 or payload > 1_048_576:
        raise ValueError("Physical journal exceeds UART block budget")


def check_physical_uart(
    index: Journal,
    step: IndexedStep,
    item: UartStream,
    ref: RecordRef,
    late: bool,
    times: tuple[int, ...],
) -> None:
    """Local CP2102 evidence only. No byte-level clocks, calibrated timing, or grading."""
    warnings = set(item.quality.warnings)
    if (
        index.clock_id != "linux.monotonic"
        or item.clock_id != index.clock_id
        or item.interface != "USART1"
        or item.interface != step.endpoint
        or (item.baudrate, item.data_bits, item.parity, item.stop_bits) != (115_200, 8, "none", "1")
        or not any(
            device.driver == "linux.cp210x"
            and device.instrument == item.source.instrument
            and not device.virtual
            and "uart" in device.capabilities
            for device in index.devices
        )
        or not any(
            b.capability == "uart"
            and b.endpoint == item.interface
            and b.instrument == item.source.instrument
            and b.channel == item.source.channel
            for b in index.bindings
        )
        or item.quality.timing_uncertainty_ns is not None
        or "uncalibrated_uart" not in warnings
        or item.errors
        or ref.first_loss_ns is not None
        or item.end_ns > step.end_ns
    ):
        raise ValueError("Invalid physical UART context")
    if step.operation == "uart.send":
        if (
            item.direction != "to_dut"
            or item.timestamp_granularity != "operation"
            or not step.start_ns <= item.start_ns
            or step.status != "completed"
            or not item.quality.complete
            or "host_tx_queue_empty" not in warnings
            or "host_block_timestamps" in warnings
            or ref.status is not None
            or late
        ):
            raise ValueError("Invalid physical TX")
        return
    flush = late or step.operation == "uart.flush"
    complete = item.quality.complete
    counter_error = warnings.intersection(
        {"loss_detection_unavailable", "uart_error_counters_changed"}
    )
    overflow = bool(item.quality.buffer_overflow)
    if (
        step.operation not in ("uart.flush", "uart.receive.wait")
        or item.direction != "from_dut"
        or item.timestamp_granularity != "block"
        or "host_block_timestamps" not in warnings
        or "host_tx_queue_empty" in warnings
        or (ref.status == "incomplete") == complete
        or overflow != bool(item.quality.lost_events)
        or complete == bool(counter_error or overflow)
        or (times and (times[0] < item.start_ns or times[-1] > item.end_ns))
        or flush != (ref.deadline_ns is None)
    ):
        raise ValueError("Invalid physical RX")
    if flush:
        if (
            ref.status not in ("flushed", "incomplete")
            or (not late and step.status != "completed")
            or (
                late
                and (
                    not step.reading
                    or step.reading.deadline_ns is None
                    or step.reading.deadline_ns >= item.start_ns
                )
            )
        ):
            raise ValueError("Invalid physical flush")
    elif (
        ref.deadline_ns is None
        or ref.status not in ("received", "timeout", "incomplete")
        or item.end_ns > ref.deadline_ns
        or (
            ref.status == "received"
            and (not times or times[-1] != item.end_ns or step.status != "completed")
        )
        or (
            ref.status == "timeout"
            and (
                item.end_ns != ref.deadline_ns
                or (
                    step.status != "timeout"
                    and not (step.status == "failed" and index.status == "limit_exceeded")
                )
            )
        )
        or (ref.status == "incomplete" and step.status != "failed")
    ):
        raise ValueError("Invalid physical receive window")
