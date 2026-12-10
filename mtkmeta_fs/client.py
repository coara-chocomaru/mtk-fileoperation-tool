import random
import struct
import time

from .protocol import FRAME_TARGET_TO_PC, FrameParser, encode_request


class MetaError(Exception):
    pass


class MetaTimeout(MetaError):
    pass


class Cnf:
    __slots__ = ("token", "module_id", "raw", "peer")

    def __init__(self, token, module_id, raw, peer):
        self.token = token
        self.module_id = module_id
        self.raw = raw
        self.peer = peer

    def u8(self, offset, default=None):
        return self.raw[offset] if 0 <= offset < len(self.raw) else default

    def u32(self, offset, default=None):
        if 0 <= offset and offset + 4 <= len(self.raw):
            return struct.unpack_from("<I", self.raw, offset)[0]
        return default

    def cstr(self, offset, size):
        chunk = self.raw[offset:offset + size]
        end = chunk.find(b"\x00")
        if end >= 0:
            chunk = chunk[:end]
        return chunk.decode("utf-8", errors="replace")


class MetaClient:
    def __init__(self, transport, timeout=15.0, trace=None):
        self.transport = transport
        self.timeout = timeout
        self.trace = trace
        self.parser = FrameParser()
        self._token = random.randint(1, 0x6FFF)
        self._queue = []

    def _next_token(self):
        self._token = (self._token % 0xFFFE) + 1
        return self._token

    def _log(self, direction, data):
        if self.trace is not None:
            self.trace(direction, bytes(data))

    def reset(self):
        self.parser.reset()
        self._queue.clear()
        self.transport.purge()

    def send(self, module_id, body=b"", peer=b""):
        token = self._next_token()
        local = struct.pack("<HH", token, module_id) + bytes(body)
        wire = encode_request(local, peer)
        self._log("TX", wire)
        self.transport.write(wire)
        return token

    def recv(self, module_id, token, timeout=None):
        limit = self.timeout if timeout is None else timeout
        if limit <= 0:
            raise ValueError("response timeout must be greater than zero")
        deadline = time.monotonic() + limit
        expected_id = (module_id + 1) & 0xFFFF
        while True:
            for index, frame in enumerate(self._queue):
                local = frame.local
                if len(local) >= 4:
                    response_token, response_id = struct.unpack_from("<HH", local, 0)
                    if response_token == token and response_id == expected_id:
                        del self._queue[index]
                        return Cnf(response_token, module_id, local, frame.peer_data)
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MetaTimeout("META response timeout: ID=%d token=%d (%.1fs)" % (module_id, token, limit))
            data = self.transport.read(65536, min(remaining, 0.25))
            if not data:
                continue
            self._log("RX", data)
            for frame in self.parser.feed(data):
                if frame.frame_type == FRAME_TARGET_TO_PC:
                    self._queue.append(frame)
            if len(self._queue) > 64:
                del self._queue[:-64]

    def call(self, module_id, body=b"", peer=b"", timeout=None):
        token = self.send(module_id, body, peer)
        return self.recv(module_id, token, timeout)

    def drain(self, duration=0.5):
        deadline = time.monotonic() + max(0.0, duration)
        total = 0
        while time.monotonic() < deadline:
            data = self.transport.read(65536, min(0.05, deadline - time.monotonic()))
            if data:
                total += len(data)
                self._log("RX-DRAIN", data)
        return total
