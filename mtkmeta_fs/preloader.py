import time

from .transport import TransportError


READY = b"READY"
META_REQUEST = b"METAMETA"
META_ACK_1 = b"ATEM0001"
META_ACK_2 = b"ATEM0002"
META_READY = b"ATEMATEX"
META_FORBIDDEN = b"METAFORB"
META_SLA = b"METASLA"
AT_UNKNOWN = b"AT+UNKONWN"
META_PARAMETER_V1 = bytes.fromhex("040000000100000003000000")
META_PARAMETER_V2 = bytes.fromhex("06000000010000000300000001000000")
DISCONNECT = b"DISCONNECT"


class PreloaderError(Exception):
    pass


class PreloaderRejected(PreloaderError):
    pass


class AuthenticationRequired(PreloaderError):
    pass


class TokenChannel:
    def __init__(self, transport):
        self.transport = transport
        self.pending = bytearray()

    def send(self, data, label):
        self.transport.write(data)
        print("[PRELOADER TX] %s (%d bytes)" % (label, len(data)))

    def wait_any(self, tokens, timeout, label):
        tokens = tuple(tokens)
        deadline = time.monotonic() + timeout
        while True:
            matches = []
            for token in tokens:
                position = self.pending.find(token)
                if position >= 0:
                    matches.append((position, -len(token), token))
            if matches:
                position, _, token = min(matches)
                if position:
                    ignored = bytes(self.pending[:position])
                    print("[PRELOADER RX] ignored: %s" % ignored.hex(" "))
                del self.pending[:position + len(token)]
                print("[PRELOADER RX] %s: %r" % (label, token))
                if token == META_FORBIDDEN:
                    raise PreloaderRejected("Preloader returned METAFORB")
                if token == META_SLA:
                    raise AuthenticationRequired("Preloader requires META/SLA authentication")
                if token == AT_UNKNOWN:
                    raise PreloaderRejected("Preloader returned AT+UNKONWN")
                return token
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("Preloader response timeout: %s" % ", ".join(repr(x) for x in tokens))
            chunk = self.transport.read(256, min(remaining, 0.2))
            if chunk:
                self.pending.extend(chunk)
                if len(self.pending) > 16384:
                    raise PreloaderError("Preloader receive buffer exceeded its safety limit")


def request_meta(transport, ready_timeout=30.0, response_timeout=10.0):
    channel = TokenChannel(transport)
    channel.wait_any((READY,), ready_timeout, "READY")
    channel.send(META_REQUEST, "METAMETA")
    response = channel.wait_any(
        (META_ACK_1, META_SLA, META_FORBIDDEN, AT_UNKNOWN),
        response_timeout,
        "META parameter request",
    )
    if response != META_ACK_1:
        raise PreloaderError("unexpected META parameter response: %r" % response)
    channel.send(META_PARAMETER_V1, "META parameter block V1")
    response = channel.wait_any(
        (META_ACK_2, META_READY, META_SLA, META_FORBIDDEN, AT_UNKNOWN),
        response_timeout,
        "META transition response",
    )
    used_v2 = response == META_ACK_2
    if used_v2:
        channel.send(META_PARAMETER_V2, "META parameter block V2")
        response = channel.wait_any(
            (META_READY, META_SLA, META_FORBIDDEN, AT_UNKNOWN),
            response_timeout,
            "META ready response",
        )
    if response != META_READY:
        raise PreloaderError("unexpected META ready response: %r" % response)
    print("[PRELOADER] ATEMATEX confirmed")
    disconnect_error = None
    try:
        channel.send(DISCONNECT, "DISCONNECT")
    except (TransportError, OSError) as exc:
        disconnect_error = exc
        print("[WARN] USB handoff interrupted the DISCONNECT write: %s" % exc)
    print("[PRELOADER] closing the old 0E8D:2000 connection; no OK\\n wait")
    return {"v2": used_v2, "disconnect_error": disconnect_error}
