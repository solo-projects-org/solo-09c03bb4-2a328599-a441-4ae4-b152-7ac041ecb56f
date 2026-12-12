"""A tiny streaming JSON parser (SAX style, stdlib only).

The parser consumes byte chunks of any size (including one byte at a
time).  Apart from the currently in-progress string/number (both length
capped) and a depth-capped stack, it holds no buffered document state,
so memory is O(depth) rather than O(document size).  Token bodies run
through tight inner loops over local variables; the structural state
machine runs only at token boundaries.  The parser is chunk-agnostic and
never materializes the whole document.

A builder receives these callbacks (``path`` is the list of array
indices / object keys from the document root):

    begin_array(path)
    begin_object(path)
    end_array(path)
    end_object(path)
    key(path, name)
    scalar(path, value)      # int, float, str, bool or None
"""

import re

from .utf8 import IncrementalUTF8, UTF8Error

MAX_DEPTH = 16
MAX_STRING_CHARS = 1 << 20   # 1 MiB per individual string
MAX_KEY_CHARS = 256
MAX_NUMBER_DIGITS = 64

_WS = " \t\r\n"
_NUMBER_RE = re.compile(r"-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?$")
_LITERALS = {"t": ("true", True), "f": ("false", False),
             "n": ("null", None)}
_SIMPLE_ESCAPE = {'"': '"', "\\": "\\", "/": "/", "b": "\b",
                  "f": "\f", "n": "\n", "r": "\r", "t": "\t"}
_NUM_SAFE = frozenset("0123456789-+.eE")


def _valid_number(token):
    """Strict JSON number check; cheap character pre-test then regex."""
    if not token or token == "-" or any(c not in _NUM_SAFE for c in token):
        return False
    return _NUMBER_RE.fullmatch(token) is not None


class JSONError(ValueError):
    """Raised on malformed JSON or a truncated document."""


class _Frame:
    __slots__ = ("kind", "count", "expect_key")

    def __init__(self, kind):
        self.kind = kind            # '{' or '['
        self.count = 0              # completed elements / members
        self.expect_key = kind == "{"


class _Snapshot:
    """O(1 + current token) copy of parser state for request rollback."""

    __slots__ = ("utf8", "stack", "path", "finished", "state", "sub",
                 "chars", "num", "lit_first", "lit_have", "high_surrogate",
                 "escape_pending", "u_pending", "u_chars")


class SAXParser:
    def __init__(self, builder):
        self.builder = builder
        self.utf8 = IncrementalUTF8()
        self.stack = []
        self.path = []
        self.finished = False
        # Main state: expect_value | expect_key | expect_colon |
        # after_value | document_done
        self.state = "expect_value"
        # In-progress token flag; token scratch lives in fixed fields.
        self.sub = None              # None | "string" | "number" | "literal"
        self._chars = []             # current string accumulator
        self._num = bytearray()      # accumulated number token bytes
        self._lit_first = None
        self._lit_have = 0
        self._high_surrogate = 0
        self._escape_pending = False   # False | True (bare backslash) | "u"
        self._u_pending = ""
        self._u_chars = []

    # -- public API -------------------------------------------------------
    def feed(self, chunk):
        try:
            text = self.utf8.feed(chunk)
        except UTF8Error as exc:
            raise JSONError(str(exc)) from exc
        if text:
            self._consume(text, 0)

    def finish(self):
        try:
            self.utf8.finish()
        except UTF8Error as exc:
            raise JSONError(str(exc)) from exc
        if not self.finished or self.stack or self.sub is not None:
            raise JSONError("truncated JSON document")

    # -- rollback support -------------------------------------------------
    def snapshot(self):
        """Capture the parser state so an aborted request can be undone.

        Cost is proportional to the in-progress string token (which is
        capped at MAX_STRING_CHARS) and the stack (capped at MAX_DEPTH),
        never to the document as a whole.  The builder's own state must
        be snapshotted separately by the caller.
        """
        snap = _Snapshot()
        snap.utf8 = self.utf8.clone()
        snap.stack = [(f.kind, f.count, f.expect_key) for f in self.stack]
        snap.path = list(self.path)
        snap.finished = self.finished
        snap.state = self.state
        snap.sub = self.sub
        snap.chars = list(self._chars)
        snap.num = bytearray(self._num)
        snap.lit_first = self._lit_first
        snap.lit_have = self._lit_have
        snap.high_surrogate = self._high_surrogate
        snap.escape_pending = self._escape_pending
        snap.u_pending = self._u_pending
        # _u_chars is the same mutable list the parser may append to while
        # resuming a split \u escape, so the snapshot needs its own copy.
        snap.u_chars = (list(self._u_chars)
                        if self._u_chars is not None else None)
        return snap

    def restore(self, snap):
        """Roll back to a snapshot taken with :meth:`snapshot`."""
        self.utf8 = snap.utf8.clone()
        self.stack = [_Frame(kind) for kind, _count, _ek in snap.stack]
        for frame, (_kind, count, expect_key) in zip(self.stack, snap.stack):
            frame.count = count
            frame.expect_key = expect_key
        self.path = list(snap.path)
        self.finished = snap.finished
        self.state = snap.state
        self.sub = snap.sub
        self._chars = list(snap.chars)
        self._num = bytearray(snap.num)
        self._lit_first = snap.lit_first
        self._lit_have = snap.lit_have
        self._high_surrogate = snap.high_surrogate
        self._escape_pending = snap.escape_pending
        self._u_pending = snap.u_pending
        self._u_chars = snap.u_chars

    @property
    def depth(self):
        return len(self.stack)

    # -- path / container helpers ----------------------------------------
    def _child_path(self):
        # Only array elements need the running index appended; object
        # members are addressed by key through self.path.
        if self.stack and self.stack[-1].kind == "[":
            return self.path + [self.stack[-1].count]
        return list(self.path)

    def _open(self, kind):
        if self.depth >= MAX_DEPTH:
            raise JSONError("nesting too deep")
        path = self._child_path()
        if kind == "[":
            self.builder.begin_array(path)
        else:
            self.builder.begin_object(path)
        self.stack.append(_Frame(kind))
        self.path.append(0)
        self.state = "expect_key" if kind == "{" else "expect_value"

    def _close(self, kind):
        frame = self.stack[-1]
        if frame.kind != kind:
            raise JSONError("mismatched closing bracket")
        closed_path = list(self.path)
        self.stack.pop()
        self.path.pop()
        if kind == "[":
            self.builder.end_array(closed_path)
        else:
            self.builder.end_object(closed_path)
        self._value_done()

    def _value_done(self):
        if not self.stack:
            self.finished = True
            self.state = "document_done"
            return
        frame = self.stack[-1]
        frame.count += 1
        if frame.kind == "[":
            self.path[-1] = frame.count
        else:
            frame.expect_key = True
        self.state = "after_value"

    def _emit_scalar(self, value):
        self.builder.scalar(self._child_path(), value)
        self._value_done()

    # -- string scanner (state in self._chars / _high_surrogate) ---------
    def _scan_string(self, text, i):
        """Scan from the char right after the opening quote."""
        chars = self._chars
        high = self._high_surrogate
        n = len(text)
        while i < n:
            ch = text[i]
            if ch == '"':
                value = "".join(chars)
                self._chars = []
                self._high_surrogate = 0
                self.sub = None
                if len(value) > MAX_STRING_CHARS:
                    raise JSONError("string too long")
                if self.state == "expect_key":
                    if len(value) > MAX_KEY_CHARS:
                        raise JSONError("object key too long")
                    self.path[-1] = value
                    self.builder.key(list(self.path), value)
                    self.state = "expect_colon"
                else:
                    self._emit_scalar(value)
                return i + 1
            if ch == "\\":
                i += 1
                if i >= n:
                    self._save_string(chars, high, escape_pending=True)
                    return n
                e = text[i]
                if e in _SIMPLE_ESCAPE:
                    chars.append(_SIMPLE_ESCAPE[e])
                    i += 1
                elif e == "u":
                    # _scan_u_escape returns the index just past the
                    # 4th digit, or parks state and returns n on a split.
                    i, high = self._scan_u_escape(
                        text, i + 1, chars, high)
                    self._high_surrogate = high
                    if self._escape_pending == "u":
                        self._chars = chars
                        return i
                else:
                    raise JSONError("invalid escape \\%s" % e)
                continue
            if ord(ch) < 0x20:
                raise JSONError("unescaped control character in string")
            chars.append(ch)
            i += 1
        self._save_string(chars, high, escape_pending=False)
        return n

    def _save_string(self, chars, high, escape_pending):
        self.sub = "string"
        self._chars = chars
        self._high_surrogate = high
        self._escape_pending = escape_pending

    def _scan_u_escape(self, text, i, chars, high):
        """Scan 4 hex digits starting at i; may span a chunk boundary.

        Returns (next_index, high).  On a chunk boundary the partial hex
        digits are parked and next_index equals len(text); the resume
        path in _consume re-enters this method.
        """
        hexbuf = list(getattr(self, "_u_pending", ""))
        while len(hexbuf) < 4:
            if i >= len(text):
                self._u_pending = "".join(hexbuf)
                self._u_chars = chars
                self.sub = "string"
                self._escape_pending = "u"
                self._high_surrogate = high
                return i, high
            d = text[i]
            if d not in "0123456789abcdefABCDEF":
                raise JSONError("invalid unicode escape")
            hexbuf.append(d)
            i += 1
        self._u_pending = ""
        self._escape_pending = False
        code = int("".join(hexbuf), 16)
        if 0xD800 <= code <= 0xDBFF:
            if high:
                raise JSONError("unpaired high surrogate")
            high = code
        elif 0xDC00 <= code <= 0xDFFF:
            if not high:
                raise JSONError("unpaired low surrogate")
            code = (0x10000 + ((high - 0xD800) << 10) + (code - 0xDC00))
            high = 0
            chars.append(chr(code))
        else:
            if high:
                raise JSONError("unpaired high surrogate")
            chars.append(chr(code))
        return i, high            # i is already just past the 4th digit

    # -- number / literal scanners ---------------------------------------
    def _scan_number(self, text, i):
        num = self._num
        n = len(text)
        while i < n:
            ch = text[i]
            if ch.isdigit() or ch in "-+.eE":
                if len(num) >= MAX_NUMBER_DIGITS:
                    raise JSONError("number too long")
                num.append(ord(ch))
                i += 1
                continue
            break
        if i < n:
            # Terminator reached: finalize and reprocess via main loop.
            token = bytes(num).decode("ascii")
            self._num = bytearray()
            self.sub = None
            if not _valid_number(token):
                raise JSONError("invalid number: %s" % token)
            if ("." in token) or ("e" in token) or ("E" in token):
                value = float(token)
            else:
                value = int(token)
            self._emit_scalar(value)
        # If i == n the number is still open and _num holds the prefix.
        return i

    def _scan_literal(self, text, i, first):
        target, value = _LITERALS[first]
        # Number of target characters already consumed (lead counts).
        have = getattr(self, "_lit_have", 1)
        needed = target[have:]
        available = text[i:i + len(needed)]
        if len(available) < len(needed):
            # Literal split across chunks: validate the prefix and wait.
            if not needed.startswith(available):
                raise JSONError("invalid literal")
            self._lit_have = have + len(available)
            return len(text)
        if available != needed:
            raise JSONError("invalid literal")
        self.sub = None
        self._lit_have = 0
        self._emit_scalar(value)
        return i + len(needed)

    # -- main loop --------------------------------------------------------
    def _consume(self, text, i):
        n = len(text)
        # Resume a string that was split across chunks.
        if self.sub == "string":
            pending = getattr(self, "_escape_pending", False)
            if pending is True:
                # Backslash ended the previous chunk; i points at target.
                e = text[i]
                chars, high = self._chars, self._high_surrogate
                if e in _SIMPLE_ESCAPE:
                    chars.append(_SIMPLE_ESCAPE[e])
                    i += 1
                elif e == "u":
                    i, high = self._scan_u_escape(
                        text, i + 1, chars, high)
                    # If still pending ("u"), i == n and state is parked.
                    if self._escape_pending == "u":
                        return i
                else:
                    raise JSONError("invalid escape \\%s" % e)
                self._high_surrogate = high
                # Bare-backslash condition is consumed regardless of
                # whether the \u escape itself continues into next chunk.
                if self._escape_pending is True:
                    self._escape_pending = False
            elif pending == "u":
                # Partial \uXXXX: continue collecting hex digits into the
                # same character buffer the escape started with.
                chars = self._u_chars
                i, high = self._scan_u_escape(
                    text, i, chars, self._high_surrogate)
                self._high_surrogate = high
                if self._escape_pending != "u":
                    # Fully consumed; keep scanning the same string.
                    self._chars = chars
                else:
                    return i
            i = self._scan_string(text, i)
        # Resume a number split across chunks: number grammar terminators
        # are structural, so reaching a boundary just means continue.
        if self.sub == "number":
            i = self._scan_number(text, i)
        # Resume a literal split across chunks.
        if self.sub == "literal":
            i = self._scan_literal(text, i, self._lit_first)

        while i < n:
            ch = text[i]

            if self.sub == "string":
                i = self._scan_string(text, i)
                continue
            if self.sub == "number":
                i = self._scan_number(text, i)
                continue
            if self.sub == "literal":
                i = self._scan_literal(text, i, self._lit_first)
                continue

            if ch in _WS:
                i += 1
                continue
            if self.state == "document_done":
                raise JSONError("trailing data after JSON document")

            if self.state == "expect_colon":
                if ch != ":":
                    raise JSONError("expected ':'")
                self.stack[-1].expect_key = False
                self.state = "expect_value"
                i += 1
                continue

            if self.state == "after_value":
                frame = self.stack[-1]
                if ch == ",":
                    if frame.kind == "{":
                        frame.expect_key = True
                        self.state = "expect_key"
                    else:
                        self.state = "expect_value"
                    i += 1
                    continue
                if (ch == "}" and frame.kind == "{") or \
                   (ch == "]" and frame.kind == "["):
                    self._close(frame.kind)
                    i += 1
                    continue
                raise JSONError("mismatched closing bracket")

            if self.state == "expect_key":
                if ch == "}":
                    frame = self.stack[-1]
                    if frame.kind == "{" and frame.count == 0:
                        self._close("{")
                        i += 1
                        continue
                    raise JSONError("mismatched closing bracket")
                if ch != '"':
                    raise JSONError("expected object key")
                self.sub = "string"
                self._chars = []
                self._high_surrogate = 0
                i = self._scan_string(text, i + 1)
                continue

            # expect_value
            frame = self.stack[-1] if self.stack else None
            if frame is not None and frame.kind == "{" and frame.expect_key:
                if ch == "}" and frame.count == 0:
                    self._close("{")
                    i += 1
                    continue
                if ch != '"':
                    raise JSONError("expected object key")
                self.state = "expect_key"
                self.sub = "string"
                self._chars = []
                self._high_surrogate = 0
                i = self._scan_string(text, i + 1)
                continue
            if ch in "]}":
                if frame is None or frame.count != 0:
                    raise JSONError("expected a value before closing bracket")
                if (ch == "]" and frame.kind == "[") or \
                   (ch == "}" and frame.kind == "{"):
                    self._close(frame.kind)
                    i += 1
                    continue
                raise JSONError("mismatched closing bracket")
            if ch == '"':
                self.sub = "string"
                self._chars = []
                self._high_surrogate = 0
                i = self._scan_string(text, i + 1)
            elif ch in "{[":
                self._open(ch)
                i += 1
            elif ch in "tfn":
                self.sub = "literal"
                self._lit_first = ch
                self._lit_have = 1
                i = self._scan_literal(text, i + 1, ch)
            elif ch == "-" or ch.isdigit():
                self.sub = "number"
                self._num = bytearray([ord(ch)])
                i = self._scan_number(text, i + 1)
            else:
                raise JSONError("unexpected character %r" % ch)
