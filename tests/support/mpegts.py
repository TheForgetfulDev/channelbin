"""MPEG-TS packets built by hand, for tests of what reads timestamps out of a play's bytes
(proc_utils.OutputClock): tests/test_output_clock.py and tests/test_relay_opening_hold.py."""

VIDEO_PID = 0x100


def packet(pid: int, payload: bytes, start: bool = True, stuffing: int = 0) -> bytes:
    """One 188-byte transport packet; `stuffing` bytes of adaptation field before the payload."""
    head = bytes([0x47, (0x40 if start else 0) | (pid >> 8), pid & 0xFF])
    if stuffing:
        body = bytes([0x30, stuffing]) + (b'\x00' + b'\xff' * (stuffing - 1))[:stuffing]
    else:
        body = bytes([0x10])
    out = head + body + payload
    return out + b'\xff' * (188 - len(out))


def pes(seconds: float, stuffing: int = 0, pid: int = VIDEO_PID) -> bytes:
    """A packet starting a PES packet whose PTS is `seconds` (taken modulo the 33-bit wrap)."""
    pts = int(round(seconds * 90000)) % (1 << 33)
    stamp = bytes([0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, 0x01 | ((pts >> 14) & 0xFE),
                   (pts >> 7) & 0xFF, 0x01 | ((pts << 1) & 0xFE)])
    return packet(pid, b'\x00\x00\x01\xe0\x00\x00\x80\x80\x05' + stamp, stuffing=stuffing)
