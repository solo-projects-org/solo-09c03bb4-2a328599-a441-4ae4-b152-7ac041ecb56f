"""Aborted /blocks request tests.

A block request that declares Content-Length N but sends fewer bytes must
leave the session exactly as it was *before* that request: the parser may
have been stopped in the middle of a number, a string, an escape or even
a whole mask that was nearly complete.  Re-sending the original block, or
sending any equivalent legal suffix, must produce the same mask_count and
pixels as if the aborted request had never happened.
"""

import json
import os
import shutil
import socket
import tempfile
import threading
import unittest

from rleservice.server import make_server


# A document whose pieces are all "interesting": numbers split at every
# digit, a JSON escape in a key (spelled \\u0073ize etc. is illegal for
# our schema, so use plain keys but exercise token boundaries heavily).
DOC = (b'[{"size":[4,3],"counts":[0,12]},'
       b'{"counts":[1,2,3,6],"size":[4,3]},'
       b'{"size":[4,3],"counts":[3,3,3,3]}]')


def raw_request(port, head, body, close_early=True):
    """Send head + body, then close the socket (simulating a short body)."""
    s = socket.create_connection(("127.0.0.1", port), timeout=5)
    try:
        if close_early:
            # Half-close the write side so the server sees EOF after body.
            s.sendall(head + body)
            s.shutdown(socket.SHUT_WR)
            chunks = []
            while True:
                data = s.recv(65536)
                if not data:
                    break
                chunks.append(data)
            return b"".join(chunks)
        s.sendall(head + body)
        return s.recv(65536)
    finally:
        s.close()


def block_head(length, sid):
    return (b"POST /sessions/%s/blocks HTTP/1.1\r\n"
            b"Host: x\r\n"
            b"Content-Type: application/octet-stream\r\n"
            b"Content-Length: %d\r\n\r\n" % (sid.encode(), length))


class AbortedBlockTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.httpd = make_server("127.0.0.1", 0, self.tmp)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       daemon=True)
        self.thread.start()
        self.sid = self._create_session(3, 4)

    def tearDown(self):
        self.httpd.shutdown()
        self.thread.join(timeout=5)
        self.httpd.service.shutdown()
        self.httpd.server_close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    # -- helpers ----------------------------------------------------------
    def _create_session(self, w, h):
        status, body = self._request("POST", "/sessions",
                                     json.dumps({"width": w,
                                                 "height": h}).encode())
        self.assertEqual(status, 201, body)
        return body["session_id"]

    def _request(self, method, path, body=b"", raw=True, headers=None):
        import urllib.error
        import urllib.request
        hdrs = headers or {}
        if not raw:
            body = json.dumps(body).encode()
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (self.port, path), data=body,
            method=method, headers=hdrs)
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"null")

    def _blocks(self, chunk):
        status, body = self._request(
            "POST", "/sessions/%s/blocks" % self.sid, chunk,
            headers={"Content-Type": "application/octet-stream"})
        return status, body

    def _finish(self):
        return self._request("POST", "/sessions/%s/finish" % self.sid, b"")

    def _trimap(self, fg=(), bg=()):
        status, body = self._request(
            "POST", "/sessions/%s/trimaps" % self.sid,
            json.dumps({"foreground": list(fg),
                        "background": list(bg)}).encode())
        return status, body

    def _full_trimap(self):
        status, body = self._trimap()
        self.assertEqual(status, 201, body)
        status, img = self._request(
            "GET", "/sessions/%s/images/%d" % (self.sid,
                                               body["image_no"]))
        self.assertEqual(status, 200, img)
        return img["trimap"]

    def _abort_after(self, start, sent_len):
        """Declare a longer body than sent, then close: start at DOC[start].

        The request would have carried DOC[start:start+sent_len] but the
        declared Content-Length promises 4 more bytes that never arrive.
        """
        body = DOC[start:start + sent_len]
        resp = raw_request(self.port,
                           block_head(len(body) + 4, self.sid), body)
        return resp

    def _status_of(self, resp):
        return int(resp.split(b" ", 2)[1])

    # -- core equivalence -------------------------------------------------
    def _read_file(self, name):
        with open(os.path.join(self.tmp, self.sid, name), "rb") as f:
            return f.read()

    def test_short_body_returns_400_and_changes_nothing(self):
        # Baseline: same prefix accepted in full.
        status, body = self._blocks(DOC[:20])
        self.assertEqual(status, 202, body)
        self.assertEqual(body["accepted_bytes"], 20)
        before_masks = body["mask_count"]
        before_masks_file = self._read_file("masks.bin")
        before_index = self._read_file("index.bin")

        # Declare 14 bytes but send only 10: the request ends early.
        status = self._status_of(self._abort_after(20, 10))
        self.assertEqual(status, 400)

        self.assertEqual(self._read_file("masks.bin"), before_masks_file)
        self.assertEqual(self._read_file("index.bin"), before_index)

        # Resend the same 10 bytes: equivalent to never aborting.
        status, body = self._blocks(DOC[20:30])
        self.assertEqual(status, 202, body)
        self.assertEqual(body["mask_count"], before_masks)

        # Finish the document and compare pixels with an uninterrupted run.
        status, body = self._blocks(DOC[30:])
        self.assertEqual(status, 202, body)
        status, body = self._finish()
        self.assertEqual(status, 200, body)
        interrupted_trimap = self._full_trimap()

        clean_sid = self.sid
        self.sid = self._create_session(3, 4)
        status, body = self._blocks(DOC)
        self.assertEqual(status, 202, body)
        status, body = self._finish()
        self.assertEqual(status, 200, body)
        clean_trimap = self._full_trimap()
        self.assertEqual(interrupted_trimap, clean_trimap)
        self.sid = clean_sid

    def test_abort_at_every_prefix_then_resend_is_equivalent(self):
        ref_sid = self._create_session(3, 4)
        self.sid = ref_sid
        self.assertEqual(self._blocks(DOC)[0], 202)
        self._finish()
        reference = self._full_trimap()

        for cut in range(0, len(DOC)):
            sid = self._create_session(3, 4)
            self.sid = sid
            # Feed the first `cut` bytes with an honest request.
            if cut:
                status, body = self._blocks(DOC[:cut])
                self.assertEqual(status, 202, body)
            # Then declare a longer block than we send, so it ends early.
            rest = len(DOC) - cut
            short_by = min(3, rest)
            if short_by:
                resp = self._abort_after(cut, rest - short_by)
                self.assertEqual(self._status_of(resp), 400,
                                 "cut=%d resp=%r" % (cut, resp))
            # Resend from `cut` under a different (random-ish) chunking.
            tail = DOC[cut:]
            step = 1 + (cut % 5)
            for i in range(0, len(tail), step):
                status, body = self._blocks(tail[i:i + step])
                self.assertEqual(status, 202, body)
            status, body = self._finish()
            self.assertEqual(status, 200, body)
            self.assertEqual(body["mask_count"], 3)
            self.assertEqual(self._full_trimap(), reference,
                             "cut=%d diverged" % cut)

    def test_abort_mid_mask_that_was_completed_in_aborted_tail(self):
        # Aborted request completes a whole mask, then dies before the
        # declared length.  The committed mask must be rolled back.
        sid = self._create_session(3, 4)
        self.sid = sid
        first = b'[{"size":[4,3],"counts":[0,12]}'
        status, body = self._blocks(first)
        self.assertEqual(status, 202, body)
        # Second mask fully present, plus a phantom trailing request byte.
        tail = b',{"size":[4,3],"counts":[12]}]'
        resp = raw_request(self.port,
                           block_head(len(tail) + 5, sid), tail)
        self.assertEqual(self._status_of(resp), 400, resp)

        # The near-complete mask is gone from the session's mask count.
        status, body = self._blocks(b" ")
        self.assertEqual(status, 202, body)
        self.assertEqual(body["mask_count"], 1)

        status, body = self._blocks(b" ")
        self.assertEqual(body["mask_count"], 1)
        # Resending the legitimate tail now commits exactly one more mask.
        status, body = self._blocks(tail)
        self.assertEqual(status, 202, body)
        self.assertEqual(body["mask_count"], 2)
        status, body = self._finish()
        self.assertEqual(status, 200, body)
        self.assertEqual(body["mask_count"], 2)

    def test_reported_incident_resend_full_block(self):
        # 1x12 session, first block stops mid-number.  Second block declares
        # 65537 bytes but only 65536 arrive (the trailing "]" is missing);
        # completed masks from the aborted request are rolled back, so the
        # complete second block can be re-sent without bracket mismatch.
        sid = self._create_session(12, 1)
        self.sid = sid
        first = b'[{"size":[1,12],"counts":[1'
        status, body = self._blocks(first)
        self.assertEqual(status, 202, body)
        self.assertEqual(body["mask_count"], 0)

        second = b"2]}" + b" " * 65533 + b"]"
        self.assertEqual(len(second), 65537)
        resp = raw_request(self.port, block_head(65537, sid), second[:-1])
        self.assertEqual(self._status_of(resp), 400, resp)

        status, body = self._blocks(second)
        self.assertEqual(status, 202, body)
        self.assertIn("mask_count", body)
        self.assertEqual(body["mask_count"], 1)
        status, body = self._finish()
        self.assertEqual(status, 200, body)
        self.assertEqual(body["mask_count"], 1)
        # First block ended at "1", second began with "2": counts == [12],
        # a single background run covering all 12 pixels.
        self.assertEqual(self._full_trimap(), [0] * 12)

    def test_different_legal_suffix_after_abort(self):
        # After rollback the parser sits exactly where it stopped.  When
        # the aborted request ended at a token boundary, a *different*
        # legal continuation (re-serialized with other whitespace) must
        # yield the same masks and pixels as a clean run.
        masks = [
            {"size": [4, 3], "counts": [0, 12]},
            {"counts": [1, 2, 3, 6], "size": [4, 3]},
            {"size": [4, 3], "counts": [3, 3, 3, 3]},
        ]
        full = ("[" + ",".join(json.dumps(m) for m in masks) + "]").encode()

        ref_sid = self._create_session(3, 4)
        self.sid = ref_sid
        self._blocks(full)
        self._finish()
        reference = self._full_trimap()

        for k in range(len(masks)):
            sid = self._create_session(3, 4)
            self.sid = sid
            prefix = ("[" + ",".join(
                json.dumps(m) for m in masks[:k])).encode()
            if k:
                prefix += b","
            status, body = self._blocks(prefix)
            self.assertEqual(status, 202, body)
            # Abort a request that would have carried the rest.
            resp = raw_request(self.port, block_head(11, sid), b"")
            self.assertEqual(self._status_of(resp), 400, resp)
            # Different but equivalent serialization of the remainder.
            tail = b"\n" + b",\n".join(
                json.dumps(m, indent=2).encode() for m in masks[k:]) + b"\n]"
            for i in range(0, len(tail), 7):
                status, body = self._blocks(tail[i:i + 7])
                self.assertEqual(status, 202, body)
            status, body = self._finish()
            self.assertEqual(status, 200, body)
            self.assertEqual(self._full_trimap(), reference,
                             "k=%d diverged" % k)

    def test_trimap_while_upload_is_paused_mid_request(self):
        # Start a block request that sends only part of its declared body
        # and then pauses (socket stays open).  Another connection must be
        # able to build a trimap from the masks already committed.
        sid = self._create_session(3, 4)
        self.sid = sid
        s = socket.create_connection(("127.0.0.1", self.port), timeout=5)
        try:
            head = block_head(1000, sid)
            first_mask = b'[{"size":[4,3],"counts":[0,12]},'
            s.sendall(head + first_mask)
            # The first mask is committed while the request is parked on
            # the (still open) socket, so it is immediately usable.
            status = 404
            import time
            for _ in range(200):
                status, body = self._trimap()
                if status == 201:
                    break
                time.sleep(0.02)
            self.assertEqual(status, 201, body)
            status, body = self._request(
                "GET", "/sessions/%s/images/%d" % (sid, body["image_no"]))
            self.assertEqual(status, 200, body)
            # counts [0, 12] -> all foreground.
            self.assertEqual(body["trimap"], [255] * 12)
        finally:
            # Closing without the remaining bytes turns it into a 400.
            s.shutdown(socket.SHUT_WR)
            try:
                s.recv(65536)
            except OSError:
                pass
            s.close()

    def test_abort_inside_integer_token(self):
        # Stop in the middle of a multi-digit number: the partial digits
        # must not leak into the re-sent token ("1" + "2" != "12").
        sid = self._create_session(3, 4)
        self.sid = sid
        head = b'[{"size":[4,3],"counts":[0,'
        status, body = self._blocks(head)
        self.assertEqual(status, 202, body)
        resp = raw_request(self.port, block_head(10, sid), b"12")
        self.assertEqual(self._status_of(resp), 400, resp)
        status, body = self._blocks(b"12]}]")
        self.assertEqual(status, 202, body)
        self.assertEqual(body["mask_count"], 1)

    def test_abort_inside_json_escape(self):
        # A key spelled with a \u escape is split across an aborted request
        # and a re-sent one.  The partial hex digits ("\u00") must not leak
        # into the re-sent escape, otherwise the key would be corrupted.
        sid = self._create_session(3, 4)
        self.sid = sid
        status, body = self._blocks(b'[{"siz')
        self.assertEqual(status, 202, body)
        rest = b'\\u0065":[4,3],"counts":[12]}]'
        # Declare the whole suffix but stop after "\u00".
        resp = raw_request(self.port, block_head(len(rest), sid), rest[:4])
        self.assertEqual(self._status_of(resp), 400, resp)
        # Resending the complete suffix yields a normal, valid mask.
        status, body = self._blocks(rest)
        self.assertEqual(status, 202, body)
        self.assertEqual(body["mask_count"], 1)
        status, body = self._finish()
        self.assertEqual(status, 200, body)

    def test_upload_paused_trimap_uses_received_masks(self):
        # While the second block is paused (no request in flight), a
        # trimap request may use every mask already committed.
        status, body = self._blocks(b'[{"size":[4,3],"counts":[0,12]},'
                                    b'{"size":[4,3],"counts":[12]}')
        self.assertEqual(status, 202, body)
        self.assertEqual(body["mask_count"], 2)
        status, body = self._trimap()
        self.assertEqual(status, 201, body)

    def test_existing_image_keeps_pixels_after_aborted_overwrite(self):
        # Image created from the first mask; a later aborted upload that
        # would append another mask (and then gets rolled back) must not
        # alter the pixels of the image already handed out.
        sid = self._create_session(3, 4)
        self.sid = sid
        status, body = self._blocks(b'[{"size":[4,3],"counts":[0,12]}')
        self.assertEqual(status, 202, body)
        status, body = self._trimap()
        self.assertEqual(status, 201, body)
        image_no = body["image_no"]
        _, before = self._request(
            "GET", "/sessions/%s/images/%d" % (sid, image_no))

        # Appends a second, different mask; declared longer than sent.
        different = b',{"size":[4,3],"counts":[6,6]}'
        resp = raw_request(self.port, block_head(len(different) + 3, sid),
                           different)
        self.assertEqual(self._status_of(resp), 400, resp)

        _, after = self._request(
            "GET", "/sessions/%s/images/%d" % (sid, image_no))
        self.assertEqual(before["trimap"], after["trimap"])

        # The rolled-back mask is really gone: only mask 1 is committed.
        status, body = self._blocks(b"]")
        self.assertEqual(status, 202, body)
        self.assertEqual(body["mask_count"], 1)
        status, body = self._finish()
        self.assertEqual(status, 200, body)

    def test_large_short_body_does_not_grow_memory(self):
        """Peak memory while receiving a huge declared body stays flat."""
        import tracemalloc

        sid = self._create_session(3, 4)
        # Declare a body far larger than anything we will send, then send
        # a modest prefix and abort.  The endpoint must not buffer it.
        head = block_head(200 * 1024 * 1024, sid)
        tracemalloc.start()
        resp = raw_request(self.port, head, b"[" + b" " * 100000,
                           close_early=True)
        _, peak = tracemalloc.get_traced_memory()
        tracemalloc.stop()
        self.assertEqual(self._status_of(resp), 400, resp)
        self.assertLess(peak, 4 * 1024 * 1024, "peak=%d" % peak)


if __name__ == "__main__":
    unittest.main()
