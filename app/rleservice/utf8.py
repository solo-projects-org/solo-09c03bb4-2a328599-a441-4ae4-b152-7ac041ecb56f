"""Incremental, chunk-boundary independent UTF-8 validator/decoder.

The decoder keeps at most 3 continuation bytes between feeds, so its
memory use is O(1) regardless of how the byte stream is split.  Feeding
the same byte prefix one byte at a time or in one block yields the same
decoded characters and raises at the same byte offset.
"""


class UTF8Error(ValueError):
    """Raised on an invalid UTF-8 sequence."""


# Number of expected continuation bytes keyed by lead byte.
_LEAD = {
    0xC2: 1, 0xC3: 1, 0xC4: 1, 0xC5: 1, 0xC6: 1, 0xC7: 1,
    0xC8: 1, 0xC9: 1, 0xCA: 1, 0xCB: 1, 0xCC: 1, 0xCD: 1,
    0xCE: 1, 0xCF: 1, 0xD0: 1, 0xD1: 1, 0xD2: 1, 0xD3: 1,
    0xD4: 1, 0xD5: 1, 0xD6: 1, 0xD7: 1, 0xD8: 1, 0xD9: 1,
    0xDA: 1, 0xDB: 1, 0xDC: 1, 0xDD: 1, 0xDE: 1, 0xDF: 1,
    0xE0: 2, 0xE1: 2, 0xE2: 2, 0xE3: 2, 0xE4: 2, 0xE5: 2,
    0xE6: 2, 0xE7: 2, 0xE8: 2, 0xE9: 2, 0xEA: 2, 0xEB: 2,
    0xEC: 2, 0xED: 2, 0xEE: 2, 0xEF: 2,
    0xF0: 3, 0xF1: 3, 0xF2: 3, 0xF3: 3, 0xF4: 3,
}

# Valid continuation byte range for the byte following the lead.
_NEXT_MIN = {0xE0: 0xA0, 0xED: 0x80, 0xF0: 0x90, 0xF4: 0x80}
_NEXT_MAX = {0xE0: 0xBF, 0xED: 0x9F, 0xF0: 0xBF, 0xF4: 0x8F}


class IncrementalUTF8:
    def __init__(self):
        self._buf = bytearray()   # pending partial sequence (<= 3 bytes)
        self._need = 0            # total bytes expected for the sequence
        self._had_invalid = False

    @property
    def pending(self):
        return len(self._buf)

    def clone(self):
        """Return an independent copy of the decoder state.

        The pending buffer is at most three bytes, so a snapshot is O(1)
        and can be used to roll back an aborted request body.
        """
        other = IncrementalUTF8()
        other._buf = bytearray(self._buf)
        other._need = self._need
        other._had_invalid = self._had_invalid
        return other

    def feed(self, data):
        """Decode one chunk; return the fully decoded Python str fragment.

        A multi-byte sequence split across chunks is held until complete.
        """
        out = []
        i = 0
        n = len(data)
        while i < n:
            b = data[i]

            if not self._buf:
                if b < 0x80:
                    out.append(chr(b))
                    i += 1
                    continue
                need = _LEAD.get(b)
                if need is None:
                    # stray continuation, 0xC0/0xC1 overlong, 0xF5-0xFF
                    self._invalid()
                self._buf.append(b)
                self._need = need + 1   # total bytes incl. lead byte
                i += 1
                continue

            # Continue a multi-byte sequence.
            lead = self._buf[0]
            if not 0x80 <= b <= 0xBF:
                self._invalid()
            if len(self._buf) == 1 and lead in _NEXT_MIN:
                if not (_NEXT_MIN[lead] <= b <= _NEXT_MAX[lead]):
                    self._invalid()
            self._buf.append(b)
            i += 1
            if len(self._buf) == self._need:
                out.append(bytes(self._buf).decode("utf-8"))
                self._buf.clear()
                self._need = 0
        return "".join(out)

    def finish(self):
        """Call at end of stream; raises if a sequence is truncated."""
        if self._buf or self._need:
            self._invalid()

    def _invalid(self):
        self._had_invalid = True
        self._buf.clear()
        self._need = 0
        raise UTF8Error("invalid or truncated UTF-8 sequence")
