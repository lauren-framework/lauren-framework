"""The Socket.IO binary codec: placeholders out, reassembly in, and hostile input."""

from __future__ import annotations

from typing import Any

import tracemalloc
import pytest

from lauren._socketio import (
    PacketDecoder,
    SIO_ACK,
    SIO_BINARY_ACK,
    SIO_BINARY_EVENT,
    SIO_EVENT,
    SocketIOBinaryError,
    SocketIOPacket,
    SocketIOProtocolError,
    decode_socketio,
    encode_frames,
    encode_message,
)

ONE = '51-["f",{"_placeholder":true,"num":0}]'


def _decoder(max_attachments: int = 10, max_bytes: int = 100) -> PacketDecoder:
    return PacketDecoder(max_attachments=max_attachments, max_bytes=max_bytes)


# ---------------------------------------------------------------------------
# Encoding
# ---------------------------------------------------------------------------


def test_binary_event_replaces_every_buffer_with_a_placeholder() -> None:
    data = ["f", {"a": [b"one", {"b": bytearray(b"two")}]}, (memoryview(b"xthreex")[1:-1],), "text"]

    text, attachments = encode_frames(SocketIOPacket(type=SIO_EVENT, data=data))

    assert text == (
        '453-["f",{"a":[{"_placeholder":true,"num":0},{"b":{"_placeholder":true,"num":1}}]},'
        '[{"_placeholder":true,"num":2}],"text"]'
    )
    assert attachments == [b"one", b"two", b"three"]
    assert all(type(item) is bytes for item in attachments)


def test_binary_ack_carries_count_namespace_and_id_in_that_order() -> None:
    packet = SocketIOPacket(type=SIO_ACK, namespace="/admin", ack_id=12, data=[b""])

    assert encode_frames(packet) == ('461-/admin,12[{"_placeholder":true,"num":0}]', [b""])


@pytest.mark.parametrize(
    "packet",
    [
        SocketIOPacket(type=SIO_EVENT, data=["chat", {"é": [1, None, 2.5, True]}]),
        SocketIOPacket(type=SIO_ACK, ack_id=3, data=[]),
    ],
)
def test_a_payload_without_binary_is_byte_identical(packet: SocketIOPacket) -> None:
    assert encode_frames(packet) == (encode_message(packet), [])


def test_other_unserialisable_values_still_fail() -> None:
    with pytest.raises(TypeError, match="Object of type object is not JSON serializable"):
        encode_frames(SocketIOPacket(type=SIO_EVENT, data=["f", object()]))


def test_attachments_are_snapshots() -> None:
    buffer = bytearray(b"before")
    _text, attachments = encode_frames(SocketIOPacket(type=SIO_EVENT, data=["f", buffer]))
    buffer[:] = b"after!"

    assert attachments == [b"before"]


# ---------------------------------------------------------------------------
# Header grammar
# ---------------------------------------------------------------------------


def test_header_with_namespace_and_ack_id() -> None:
    packet = decode_socketio('62-/admin,17["x"]')

    assert (packet.type, packet.attachments, packet.namespace, packet.ack_id, packet.data) == (
        SIO_BINARY_ACK,
        2,
        "/admin",
        17,
        ["x"],
    )
    assert decode_socketio(ONE).type == SIO_BINARY_EVENT


@pytest.mark.parametrize(
    "payload",
    ['5["f"]', '5-["f"]', '50-["f"]', '5-1-["f"]', '5x-["f"]', '5²-["f"]', "51", "5" + "9" * 5000 + "-[]"],
)
def test_illegal_attachment_counts(payload: str) -> None:
    with pytest.raises(SocketIOProtocolError, match="attachment count"):
        decode_socketio(payload)


# ---------------------------------------------------------------------------
# Reassembly
# ---------------------------------------------------------------------------


def test_reassembles_nested_out_of_order_and_repeated_placeholders() -> None:
    decoder = _decoder()
    header = (
        '52-7["f",{"a":[{"_placeholder":true,"num":1}]},'
        '{"_placeholder":true,"num":0},{"_placeholder":true,"num":0}]'
    )

    assert decoder.add_text(header) is None
    assert decoder.add_binary(b"zero") is None
    packet = decoder.add_binary(b"one")

    assert packet == SocketIOPacket(
        type=SIO_EVENT, ack_id=7, data=["f", {"a": [b"one"]}, b"zero", b"zero"], attachments=0
    )
    # The decoder is ready for the next packet of either kind.
    assert decoder.add_text('2["g"]') == SocketIOPacket(type=SIO_EVENT, data=["g"])
    assert decoder.add_text(ONE) is None


def test_a_binary_ack_comes_out_as_an_ack() -> None:
    decoder = _decoder()
    decoder.add_text('61-3[{"_placeholder":true,"num":0}]')

    assert decoder.add_binary(b"x") == SocketIOPacket(type=SIO_ACK, ack_id=3, data=[b"x"])


def test_only_a_true_marker_is_a_placeholder() -> None:
    decoder = _decoder()
    decoder.add_text('51-["f",{"_placeholder":"true","num":0}]')

    packet = decoder.add_binary(b"x")

    assert packet is not None and packet.data == ["f", {"_placeholder": "true", "num": 0}]


@pytest.mark.parametrize("index", ["1", "-1", "true", '"0"', "null", "0.5", "1e999"])
def test_bad_placeholder_index(index: str) -> None:
    decoder = _decoder()
    decoder.add_text('51-["f",{"_placeholder":true,"num":%s}]' % index)

    with pytest.raises(SocketIOBinaryError, match="placeholder"):
        decoder.add_binary(b"x")
    assert decoder.add_text('2["g"]') is not None  # nothing is left pending


@pytest.mark.parametrize(
    "payload", ['511-["f"]', '5999999999-["f"]', '51-{"a":1}', "51-", '51-["f"', '5["f"]']
)
def test_a_bad_binary_header_is_fatal_and_leaves_nothing_pending(payload: str) -> None:
    decoder = _decoder()

    with pytest.raises(SocketIOBinaryError) as caught:
        decoder.add_text(payload)

    assert caught.value.close_code == 1003
    with pytest.raises(SocketIOBinaryError, match="without a binary packet"):
        decoder.add_binary(b"x")


def test_a_malformed_text_packet_is_not_fatal() -> None:
    with pytest.raises(SocketIOProtocolError) as caught:
        _decoder().add_text('2["f"')

    assert not isinstance(caught.value, SocketIOBinaryError)


def test_text_in_the_middle_of_reassembly() -> None:
    decoder = _decoder()
    decoder.add_text(ONE)

    with pytest.raises(SocketIOBinaryError, match="waiting for attachments"):
        decoder.add_text('2["g"]')
    with pytest.raises(SocketIOBinaryError, match="without a binary packet"):
        decoder.add_binary(b"x")


def test_total_size_is_bounded_across_attachments() -> None:
    decoder = _decoder(max_bytes=10)
    decoder.add_text('52-["f"]')
    assert decoder.add_binary(b"x" * 6) is None

    with pytest.raises(SocketIOBinaryError) as caught:
        decoder.add_binary(b"x" * 5)

    assert caught.value.close_code == 1009
    decoder.add_text('52-["f"]')  # the budget is per packet
    decoder.add_binary(b"x" * 5)
    assert decoder.add_binary(b"x" * 5) is not None


def test_nesting_is_bounded() -> None:
    def reassemble(depth: int) -> Any:
        decoder = _decoder()
        decoder.add_text("51-" + "[" * depth + '{"_placeholder":true,"num":0}' + "]" * depth)
        return decoder.add_binary(b"x")

    assert reassemble(100) is not None
    with pytest.raises(SocketIOBinaryError, match="nested"):
        reassemble(101)


def test_a_large_packet_waits_for_its_attachments_as_text() -> None:
    """Decoded, its JSON takes over 20 times the memory, for as long as the client likes."""
    parts = 200_000
    payload = '51-["x",{"_placeholder":true,"num":0},[' + ",".join(["[]"] * parts) + "]]"
    decoder = PacketDecoder(max_attachments=1, max_bytes=10)
    tracemalloc.start()
    try:
        assert decoder.add_text(payload) is None
        assert tracemalloc.get_traced_memory()[0] < len(payload)
    finally:
        tracemalloc.stop()
    packet = decoder.add_binary(b"a")
    assert packet is not None and packet.type == SIO_EVENT and packet.attachments == 0
    assert packet.data == ["x", b"a", [[]] * parts]
    with pytest.raises(SocketIOBinaryError):  # nothing is left of it
        decoder.add_binary(b"a")
