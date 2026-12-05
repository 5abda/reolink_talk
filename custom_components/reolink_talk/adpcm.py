"""IMA/DVI-4 ADPCM block encoder (WAV "ms-ima" block layout).

Each block is:  int16 LE predictor | uint8 step index | uint8 0 | N bytes of
4-bit codes (low nibble first). One block holds 2*N + 1 samples (the header
predictor counts as the first sample).

Reolink cameras advertise `lengthPerEncoder` in TalkAbility; the block payload
is lengthPerEncoder/2 bytes, so a block carries lengthPerEncoder+1 samples.
Pure Python on purpose: no HA / numpy imports so tools/ can reuse it.
"""

from __future__ import annotations

import struct

STEP_TABLE = (
    7, 8, 9, 10, 11, 12, 13, 14, 16, 17, 19, 21, 23, 25, 28, 31, 34, 37, 41,
    45, 50, 55, 60, 66, 73, 80, 88, 97, 107, 118, 130, 143, 157, 173, 190, 209,
    230, 253, 279, 307, 337, 371, 408, 449, 494, 544, 598, 658, 724, 796, 876,
    963, 1060, 1166, 1282, 1411, 1552, 1707, 1878, 2066, 2272, 2499, 2749,
    3024, 3327, 3660, 4026, 4428, 4871, 5358, 5894, 6484, 7132, 7845, 8630,
    9493, 10442, 11487, 12635, 13899, 15289, 16818, 18500, 20350, 22385, 24623,
    27086, 29794, 32767,
)
INDEX_TABLE = (-1, -1, -1, -1, 2, 4, 6, 8, -1, -1, -1, -1, 2, 4, 6, 8)


class ImaAdpcmEncoder:
    """Stateful encoder: step index carries over between blocks."""

    def __init__(self, block_bytes: int) -> None:
        if block_bytes <= 0:
            raise ValueError("block_bytes must be positive")
        self.block_bytes = block_bytes  # payload bytes, excluding 4-byte header
        self.samples_per_block = block_bytes * 2 + 1
        self._index = 0

    def encode_block(self, samples: list[int] | tuple[int, ...]) -> bytes:
        """Encode exactly samples_per_block int16 samples (pads with silence)."""
        n = self.samples_per_block
        if len(samples) < n:
            samples = list(samples) + [0] * (n - len(samples))
        predictor = samples[0]
        index = self._index
        out = bytearray(struct.pack("<hBB", predictor, index, 0))
        step_table = STEP_TABLE
        index_table = INDEX_TABLE
        nibble_lo = 0
        for i in range(1, n):
            sample = samples[i]
            step = step_table[index]
            diff = sample - predictor
            code = 0
            if diff < 0:
                code = 8
                diff = -diff
            delta = step >> 3
            if diff >= step:
                code |= 4
                diff -= step
                delta += step
            step >>= 1
            if diff >= step:
                code |= 2
                diff -= step
                delta += step
            step >>= 1
            if diff >= step:
                code |= 1
                delta += step
            if code & 8:
                predictor -= delta
            else:
                predictor += delta
            if predictor > 32767:
                predictor = 32767
            elif predictor < -32768:
                predictor = -32768
            index += index_table[code]
            if index < 0:
                index = 0
            elif index > 88:
                index = 88
            if i & 1:
                nibble_lo = code
            else:
                out.append(nibble_lo | (code << 4))
        self._index = index
        return bytes(out)


def decode_block(block: bytes) -> list[int]:
    """Reference decoder (used by tests)."""
    predictor, index, _ = struct.unpack_from("<hBB", block, 0)
    out = [predictor]
    for byte in block[4:]:
        for code in (byte & 0x0F, byte >> 4):
            step = STEP_TABLE[index]
            delta = step >> 3
            if code & 4:
                delta += step
            if code & 2:
                delta += step >> 1
            if code & 1:
                delta += step >> 2
            predictor = predictor - delta if code & 8 else predictor + delta
            predictor = max(-32768, min(32767, predictor))
            index = max(0, min(88, index + INDEX_TABLE[code]))
            out.append(predictor)
    return out
