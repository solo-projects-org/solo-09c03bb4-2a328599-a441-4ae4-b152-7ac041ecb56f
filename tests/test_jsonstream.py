"""Tests for the streaming JSON parser: equivalence over all chunkings."""

import json
import random
import unittest

from rleservice.jsonstream import SAXParser, JSONError


class RecordingBuilder:
    def __init__(self):
        self.events = []

    def begin_array(self, path):
        self.events.append(("a[", tuple(path)))

    def end_array(self, path):
        self.events.append(("a]", tuple(path)))

    def begin_object(self, path):
        self.events.append(("o[", tuple(path)))

    def end_object(self, path):
        self.events.append(("o]", tuple(path)))

    def key(self, path, name):
        self.events.append(("k", tuple(path), name))

    def scalar(self, path, value):
        self.events.append(("v", tuple(path), value))


def parse(raw, chunk_size=None):
    builder = RecordingBuilder()
    p = SAXParser(builder)
    if chunk_size is None:
        p.feed(raw)
    else:
        for i in range(0, len(raw), chunk_size):
            p.feed(raw[i:i + chunk_size])
    p.finish()
    return builder.events


class JSONStreamTests(unittest.TestCase):
    DOCUMENTS = [
        b'[]',
        b'[1, 2, 3]',
        b'[{"size":[2,3],"counts":[1,0,2,3]},'
        b'{"counts":[0,6],"size":[2,3]}]',
        b'[{"a": "text", "b": -1.5e3, "c": true, "d": false, "e": null}]',
        b'[[{"nested": [[1, 2], 3]}], {"esc": "a\\nb\\u00e9\\ud83d\\ude00"}]',
        b'[12345678901234567890]',
        b'  [ { "x" : [ ] , "y" : { } } ]  ',
    ]

    def test_values_match_stdlib(self):
        for doc in self.DOCUMENTS:
            ref = json.loads(doc)
            events = parse(doc)
            rebuilt = rebuild(events)
            self.assertEqual(rebuilt, ref)

    def test_every_chunking_equivalent(self):
        for doc in self.DOCUMENTS:
            ref_events = parse(doc)
            for size in (1, 2, 3, 5, 7, 64):
                self.assertEqual(parse(doc, size), ref_events,
                                 "chunk size %d failed for %r" % (size, doc))

    def test_random_chunkings(self):
        doc = b'[{"size":[4,4],"counts":[3,1,2,2,1,3,4,0]}]'
        ref = parse(doc)
        rng = random.Random(11)
        for _ in range(50):
            p = SAXParser(RecordingBuilder())
            i = 0
            while i < len(doc):
                step = rng.randint(1, 4)
                p.feed(doc[i:i + step])
                i += step
            p.finish()
            self.assertEqual(p.builder.events, ref)

    def test_truncated_documents(self):
        docs = [b'[', b'[{"a":1}', b'[1, 2', b'{"a":', b'"abc',
                b'[1,', b'{"a":1', b'[tru', b'[1.2e']
        for doc in docs:
            with self.assertRaises(JSONError):
                parse(doc, chunk_size=1)

    def test_malformed_documents(self):
        bad = [b'[01]', b'[1,]', b'{"a" 1}', b'[trew]', b'{"a":1}x',
               b'[1 2]', b'[:1]', b'[1.2.3]', b'[-]', b'{"a":nul}',
               b'[1e]', b'{"a":tru}', b'[}', b'{"a":]']
        for doc in bad:
            with self.assertRaises(JSONError, msg=doc):
                parse(doc, chunk_size=1)

    def test_trailing_data(self):
        with self.assertRaises(JSONError):
            parse(b'[] {}')

    def test_scalar_root_rejected_by_finish(self):
        with self.assertRaises(JSONError):
            parse(b'123')

    def test_utf8_inside_strings(self):
        doc = json.dumps(["修图", "🎉"]).encode("utf-8")
        events = parse(doc, chunk_size=1)
        self.assertTrue(any(e[0] == "v" and e[2] == "修图" for e in events))

    def test_token_splits_at_every_byte(self):
        # Numbers, literals and unicode escapes split at every possible
        # byte boundary must reproduce the whole-document parse.
        docs = [
            b'[12345, -6789, 0, 1.25e-3, true, false, null]',
            b'["\\u00e9\\ud83d\\ude00", "plain", "a\\nb"]',
            b'[0.0, 1E10, -0.5]',
        ]
        for doc in docs:
            ref = parse(doc)
            for cut in range(1, len(doc)):
                builder = RecordingBuilder()
                p = SAXParser(builder)
                p.feed(doc[:cut])
                p.feed(doc[cut:])
                p.finish()
                self.assertEqual(builder.events, ref,
                                 "split at %d failed for %r" % (cut, doc))


def rebuild(events):
    """Reconstruct a Python value from the SAX event log."""
    stack = []
    pending_key = []

    for ev in events:
        kind = ev[0]
        if kind == "a[":
            container = []
            if stack:
                _attach(stack, pending_key, container)
            stack.append(("a", container))
        elif kind == "o[":
            container = {}
            if stack:
                _attach(stack, pending_key, container)
            stack.append(("o", container))
        elif kind in ("a]", "o]"):
            finished = stack.pop()[1]
            if not stack:
                return finished
        elif kind == "k":
            pending_key.append(ev[2])
        elif kind == "v":
            _attach(stack, pending_key, ev[2])
    return stack[0][1]


def _attach(stack, pending_key, value):
    parent_kind, parent = stack[-1]
    if parent_kind == "a":
        parent.append(value)
    else:
        parent[pending_key.pop()] = value


if __name__ == "__main__":
    unittest.main()
