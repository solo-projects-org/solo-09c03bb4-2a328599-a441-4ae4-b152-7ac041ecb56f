"""Tests for the incremental UTF-8 decoder."""

import random
import unittest

from rleservice.utf8 import IncrementalUTF8, UTF8Error


class UTF8Tests(unittest.TestCase):
    def test_ascii_bytewise_equals_whole(self):
        text = "hello world 123"
        dec = IncrementalUTF8()
        out = "".join(dec.feed(bytes([b])) for b in text.encode("utf-8"))
        dec.finish()
        self.assertEqual(out, text)

    def test_multibyte_split_boundaries(self):
        text = "修图师 αβγ 日本語 🎉"
        raw = text.encode("utf-8")
        for cut in range(1, len(raw)):
            dec = IncrementalUTF8()
            out = dec.feed(raw[:cut]) + dec.feed(raw[cut:])
            dec.finish()
            self.assertEqual(out, text)

    def test_bytewise_matches_reference(self):
        text = "分割模型 alpha"
        dec = IncrementalUTF8()
        out = "".join(dec.feed(bytes([b])) for b in text.encode("utf-8"))
        dec.finish()
        self.assertEqual(out, text)

    def test_truncation_at_finish(self):
        raw = "修".encode("utf-8")
        for cut in (1, 2):
            dec = IncrementalUTF8()
            dec.feed(raw[:cut])
            with self.assertRaises(UTF8Error):
                dec.finish()

    def test_invalid_sequences(self):
        bad = [
            b"\xff",            # never valid lead
            b"\xc0\x80",        # overlong NUL
            b"\xc1\xbf",        # overlong
            b"\xe2\x28\xa1",    # continuation missing
            b"\xed\xa0\x80",    # UTF-16 surrogate
            b"\xf4\x90\x80\x80",  # above U+10FFFF
            b"\x80",            # stray continuation
        ]
        for seq in bad:
            dec = IncrementalUTF8()
            with self.assertRaises(UTF8Error):
                dec.feed(seq)

    def test_random_prefix_equivalence(self):
        text = "".join(chr(c) for c in range(1, 0x800)) + "🎉"
        raw = text.encode("utf-8")
        rng = random.Random(7)
        dec = IncrementalUTF8()
        out = []
        i = 0
        while i < len(raw):
            step = rng.randint(1, 5)
            out.append(dec.feed(raw[i:i + step]))
            i += step
        dec.finish()
        self.assertEqual("".join(out), text)


if __name__ == "__main__":
    unittest.main()
