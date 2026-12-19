"""Fixed wire vectors, independent of the runner and server implementations."""

import pytest

from crat_contracts import codec


def test_binary_vectors() -> None:
    tx = bytes.fromhex("43524154 01 01 03000000 00ff0a")
    rx = bytes.fromhex("43524154 01 02 02000000 0100000000000000 ff 0001000000000000 0a")
    edges = bytes.fromhex("43524154 01 03 02000000 0000000000000000 01 0000000001000000 00")
    assert codec.encode_tx(b"\x00\xff\n") == tx
    assert codec.decode_tx(tx) == b"\x00\xff\n"
    assert codec.encode_rx(b"\xff\n", (1, 256)) == rx
    assert codec.decode_rx(rx) == (b"\xff\n", (1, 256))
    assert codec.encode_edges(((0, True), (2**32, False))) == edges
    assert codec.decode_edges(edges) == ((0, True), (2**32, False))
    assert codec.decode_rx(codec.encode_rx(b"", ())) == (b"", ())
    assert codec.decode_edges(codec.encode_edges(())) == ()
    tied = (2**53 - 1,) * 2
    assert codec.decode_rx(codec.encode_rx(b"ab", tied)) == (b"ab", tied)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "43524154",
        "00000000 01 02 00000000",
        "43524154 02 02 00000000",
        "43524154 01 01 00000000",
        "43524154 01 02 ffffffff",
        "43524154 01 02 00000000 00",
        "43524154 01 02 01000000 0200000000000000",
        "43524154 01 02 01000000 ffffffffffffffff 01",
        "43524154 01 02 02000000 0200000000000000 01 0100000000000000 02",
    ],
)
def test_bad_rx(bad: str) -> None:
    with pytest.raises(ValueError):
        codec.decode_rx(bytes.fromhex(bad))


def test_bad_levels_times_and_counts() -> None:
    with pytest.raises(ValueError):
        codec.decode_edges(bytes.fromhex("43524154 01 03 01000000 0000000000000000 02"))
    with pytest.raises(ValueError):
        codec.encode_edges(((2, True), (1, False)))
    with pytest.raises(ValueError):
        codec.encode_rx(b"ab", (1,))
    with pytest.raises(ValueError):
        codec.encode_rx(b"a", (2**53,))
    with pytest.raises(ValueError):
        codec.encode_tx(b"")


def test_sample_vectors() -> None:
    packed = bytes.fromhex("43524154 01 04 04000000 00 02 03 01")
    assert codec.encode_samples(bytes((0, 2, 3, 1)), 2) == packed
    assert codec.decode_samples(packed, 2) == bytes((0, 2, 3, 1))
    for channels in (1, 2, 8):
        assert codec.decode_samples(codec.encode_samples(b"", channels), channels) == b""
    assert codec.decode_samples(codec.encode_samples(b"\xff", 8), 8) == b"\xff"
    for broken in (packed[:-1], packed + b"\x00", codec.encode_tx(b"\x00")):
        with pytest.raises(ValueError):
            codec.decode_samples(broken, 2)
    with pytest.raises(ValueError):
        codec.decode_tx(packed)


@pytest.mark.parametrize("channels", [0, -1, 9, True, 1, 7])
def test_sample_invalid_channels_or_unused_bits(channels: int) -> None:
    with pytest.raises(ValueError):
        codec.encode_samples(b"\x80", channels)
    with pytest.raises(ValueError):
        codec.decode_samples(bytes.fromhex("43524154 01 04 01000000 80"), channels)
