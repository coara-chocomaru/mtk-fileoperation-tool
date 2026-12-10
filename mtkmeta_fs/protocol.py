import struct
from functools import reduce
from operator import xor

STX = 0x55
ESC = 0x5A
ESC_STX = 0x01
FRAME_PC_TO_TARGET = 0x66
FRAME_TARGET_TO_PC = 0x60
PEER_GAP = 8
MAX_FRAME_TOTAL = 0x10000
MAX_LEN_FIELD = MAX_FRAME_TOTAL - 5
KNOWN_TARGET_TYPES = frozenset(
    [0x60, 0x63, 0x64]
    + list(range(0xA0, 0xA8))
    + list(range(0xC0, 0xC8))
    + list(range(0xD0, 0xD8))
    + list(range(0xF0, 0xF8))
)


class ProtocolError(Exception):
    pass


def xor_checksum(data, seed=0):
    return reduce(xor, data, seed)


def escape_pc_to_target(data):
    return bytes(data).replace(b"\x5a", b"\x5a\x5a").replace(b"\x55", b"\x5a\x01")


def encode_request(local, peer=b""):
    local = bytes(local)
    peer = bytes(peer)
    peer_field = PEER_GAP + len(peer) if peer else 0
    if len(local) > 0xFFFF or peer_field > 0xFFFF:
        raise ProtocolError("local/peer length exceeds 16-bit field")
    length = len(local) + peer_field + 5
    if length > MAX_LEN_FIELD:
        raise ProtocolError("request frame exceeds the protocol limit")
    peer_blob = bytes(PEER_GAP) + peer if peer else b""
    raw = (
        bytes([STX])
        + struct.pack(">H", length)
        + bytes([FRAME_PC_TO_TARGET])
        + struct.pack("<HH", len(local), peer_field)
        + local
        + peer_blob
    )
    checksum = xor_checksum(raw)
    return bytes([STX]) + escape_pc_to_target(raw[1:] + bytes([checksum]))


def encode_target_frame(local, peer=b""):
    local = bytes(local)
    peer = bytes(peer)
    peer_field = PEER_GAP + len(peer) if peer else 0
    if len(local) > 0xFFFF or peer_field > 0xFFFF:
        raise ProtocolError("local/peer length exceeds 16-bit field")
    length = len(local) + peer_field + 5
    if length > MAX_LEN_FIELD:
        raise ProtocolError("target frame exceeds the protocol limit")
    peer_blob = bytes(PEER_GAP) + peer if peer else b""
    raw = (
        bytes([STX])
        + struct.pack(">H", length)
        + bytes([FRAME_TARGET_TO_PC])
        + struct.pack("<HH", len(local), peer_field)
        + local
        + peer_blob
    )
    checksum = xor_checksum(raw)
    out = bytearray([STX])
    for value in raw[1:] + bytes([checksum]):
        if value == 0xA5:
            out.extend((ESC, ESC_STX))
        elif value == ESC:
            out.extend((ESC, ESC))
        else:
            out.append(value)
    return bytes(out)


_MORE = object()
_BAD = object()


def _take(data, position, count, alternate):
    output = bytearray()
    size = len(data)
    while len(output) < count:
        if position >= size:
            return _MORE, position
        value = data[position]
        if value == ESC:
            if position + 1 >= size:
                return _MORE, position
            following = data[position + 1]
            if following == ESC_STX:
                output.append(STX if alternate else 0xA5)
            elif following == ESC:
                output.append(ESC)
            else:
                return _BAD, position
            position += 2
        else:
            output.append(value)
            position += 1
    return bytes(output), position


def _decode_one(data, alternate):
    head, position = _take(data, 1, 3, alternate)
    if head is _MORE or head is _BAD:
        return head, 0
    length = (head[0] << 8) | head[1]
    frame_type = head[2]
    if frame_type not in KNOWN_TARGET_TYPES or length < 1 or length > MAX_LEN_FIELD:
        return _BAD, 0
    if frame_type == FRAME_TARGET_TO_PC and length < 5:
        return _BAD, 0
    rest, position = _take(data, position, length, alternate)
    if rest is _MORE or rest is _BAD:
        return rest, 0
    body = rest[:-1]
    if xor_checksum(bytes([STX]) + head + body) != rest[-1]:
        return _BAD, 0
    if frame_type == FRAME_TARGET_TO_PC:
        if len(body) < 4:
            return _BAD, 0
        local_length, peer_length = struct.unpack("<HH", body[:4])
        payload = body[4:]
        if local_length + peer_length != len(payload):
            return _BAD, 0
        frame = Frame(frame_type, payload[:local_length], payload[local_length:], body)
    else:
        frame = Frame(frame_type, b"", b"", body)
    return frame, position


class Frame:
    __slots__ = ("frame_type", "local", "peer", "payload")

    def __init__(self, frame_type, local=b"", peer=b"", payload=b""):
        self.frame_type = frame_type
        self.local = local
        self.peer = peer
        self.payload = payload

    @property
    def peer_data(self):
        return self.peer[PEER_GAP:] if len(self.peer) >= PEER_GAP else b""


class FrameParser:
    def __init__(self):
        self._buffer = bytearray()
        self.discarded = 0

    def reset(self):
        self._buffer.clear()
        self.discarded = 0

    def pending(self):
        return len(self._buffer)

    def feed(self, data):
        self._buffer.extend(data)
        if len(self._buffer) > MAX_FRAME_TOTAL * 2:
            excess = len(self._buffer) - MAX_FRAME_TOTAL
            del self._buffer[:excess]
            self.discarded += excess
        frames = []
        while True:
            start = self._buffer.find(bytes([STX]))
            if start < 0:
                self.discarded += len(self._buffer)
                self._buffer.clear()
                break
            if start:
                self.discarded += start
                del self._buffer[:start]
            result, used = _decode_one(self._buffer, False)
            if result is _BAD:
                result, used = _decode_one(self._buffer, True)
            if result is _MORE:
                break
            if result is _BAD:
                self.discarded += 1
                del self._buffer[:1]
                continue
            frames.append(result)
            del self._buffer[:used]
        return frames
