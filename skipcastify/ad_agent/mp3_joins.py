"""Where an MP3 was stitched together, read from its frame headers.

An MP3 frame may borrow bytes that earlier frames left spare. Files joined
without re-encoding break that chain: a frame borrows more than there is, or an
encoder restarts with plenty left over.
"""

from collections.abc import Iterator
from dataclasses import dataclass

KBPS_V1 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
KBPS_V2 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)
SAMPLE_RATES = (44100, 48000, 32000)
RATE_SHIFT = {0: 2, 2: 1, 3: 0}
RESTART_SPARE = 40
MANY_RESTARTS = 60
SAME_JOIN_S = 0.15


@dataclass
class Frame:
    start_s: float
    borrowed: int       # bytes taken from earlier frames
    spare: int          # bytes this frame leaves for later ones
    stream_format: tuple
    after_junk: bool    # bytes that are not a frame came just before


def _frames(data: bytes) -> Iterator[Frame]:
    i, t, spare, junk = 0, 0.0, 0, False
    if data[:3] == b"ID3":
        i = 10 + ((data[6] & 127) << 21 | (data[7] & 127) << 14 | (data[8] & 127) << 7 | (data[9] & 127))
    while i + 48 < len(data):
        h1, h2, h3 = data[i + 1], data[i + 2], data[i + 3]
        version, layer = (h1 >> 3) & 3, (h1 >> 1) & 3
        rate_index, kbps_index = (h2 >> 2) & 3, h2 >> 4
        if data[i] != 255 or h1 & 0xE0 != 0xE0 or version == 1 or layer != 1 or rate_index == 3 or kbps_index in (0, 15):
            i, junk = i + 1, True
            continue
        v1, mono = version == 3, h3 >> 6 == 3
        rate = SAMPLE_RATES[rate_index] >> RATE_SHIFT[version]
        samples = 1152 if v1 else 576
        kbps = (KBPS_V1 if v1 else KBPS_V2)[kbps_index]
        size = (samples // 8) * kbps * 1000 // rate + ((h2 >> 1) & 1)
        channels, crc = 1 if mono else 2, 0 if h1 & 1 else 2
        side_len = (17 if mono else 32) if v1 else (9 if mono else 17)
        side = int.from_bytes(data[i + 4 + crc:i + 4 + crc + side_len], "big")

        def bits(offset: int, width: int, side=side, total=side_len * 8) -> int:
            return (side >> (total - offset - width)) & ((1 << width) - 1)

        if v1:
            borrowed, first = bits(0, 9), 9 + (5 if mono else 3) + 4 * channels
            used = sum(bits(first + 59 * k, 12) for k in range(2 * channels))
        else:
            borrowed, first = bits(0, 8), 8 + (1 if mono else 2)
            used = sum(bits(first + 63 * k, 12) for k in range(channels))
        spare = max(0, min(511 if v1 else 255, borrowed + size - 4 - crc - side_len - (used + 7) // 8))
        yield Frame(t, borrowed, spare, (version, rate, kbps, 3 if mono else "stereo", crc), junk)
        junk, t, i = False, t + samples / rate, i + size


def find_joins(data: bytes) -> list[float]:
    """Seconds into the file at which two recordings were stitched together."""
    broken, restarts, first_unborrowed = [], [], []
    prev = None
    for f in _frames(data):
        if prev is not None:
            if f.stream_format != prev.stream_format or f.after_junk or f.borrowed > prev.spare:
                broken.append(round(f.start_s, 3))
            elif f.borrowed == 0 and prev.spare >= RESTART_SPARE:
                restarts.append(round(f.start_s, 3))
            if f.borrowed == 0 and prev.borrowed > 0:
                first_unborrowed.append(f.start_s)
        prev = f
    if len(restarts) > MANY_RESTARTS:
        # This encoder often borrows nothing, so only entering such a run says anything.
        restarts = first_unborrowed if len(first_unborrowed) < MANY_RESTARTS else []
    joins: list[float] = []
    for t in sorted(broken + restarts):
        if not joins or t - joins[-1] > SAME_JOIN_S:
            joins.append(round(t, 2))
    return joins
