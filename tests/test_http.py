"""End-to-end HTTP tests against a real in-process server."""

import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request

from rleservice.server import make_server


def runs_from_bitmap(bitmap):
    out = []
    if bitmap[0] == 1:
        out.append(0)
    cur, n = bitmap[0], 1
    for v in bitmap[1:]:
        if v == cur:
            n += 1
        else:
            out.append(n)
            cur, n = v, 1
    out.append(n)
    return out


def rle_obj(h, w, bitmap):
    return {"size": [h, w], "counts": runs_from_bitmap(bitmap)}


class Client:
    def __init__(self, base):
        self.base = base

    def request(self, method, path, body=None, raw=False, headers=None):
        url = self.base + path
        data = None
        hdrs = headers or {}
        if body is not None:
            data = body if raw else json.dumps(body).encode()
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, method=method,
                                     headers=hdrs)
        try:
            with urllib.request.urlopen(req) as resp:
                payload = resp.read()
                return resp.status, (json.loads(payload)
                                     if payload else None)
        except urllib.error.HTTPError as exc:
            payload = exc.read()
            return exc.code, (json.loads(payload) if payload else None)


class HTTPApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        cls.httpd = make_server("127.0.0.1", 0, cls.tmp)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever,
                                      daemon=True)
        cls.thread.start()
        cls.client = Client("http://127.0.0.1:%d" % cls.port)

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.thread.join(timeout=5)
        cls.httpd.service.shutdown()
        cls.httpd.server_close()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def _create_session(self, w=3, h=4):
        status, body = self.client.request(
            "POST", "/sessions", {"width": w, "height": h})
        self.assertEqual(status, 201, body)
        return body["session_id"]

    def _feed_bytewise(self, sid, doc):
        # One HTTP request per byte: the ultimate chunking stress test.
        for b in doc:
            status, body = self.client.request(
                "POST", "/sessions/%s/blocks" % sid,
                bytes([b]), raw=True,
                headers={"Content-Type": "application/octet-stream"})
            self.assertEqual(status, 202, body)

    def test_health(self):
        status, body = self.client.request("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")

    def test_full_lifecycle_bytewise_and_bulk_equivalent(self):
        h, w = 4, 3
        masks = [
            rle_obj(h, w, [1, 1, 0, 0, 1, 1, 0, 0, 1, 1, 0, 0]),
            rle_obj(h, w, [1, 1, 0, 0, 0, 1, 0, 0, 1, 1, 0, 0]),
        ]
        doc = json.dumps(masks).encode()

        results = []
        for bytewise in (False, True):
            sid = self._create_session(w, h)
            if bytewise:
                self._feed_bytewise(sid, doc)
            else:
                status, body = self.client.request(
                    "POST", "/sessions/%s/blocks" % sid, doc, raw=True)
                self.assertEqual(status, 202, body)
            status, body = self.client.request(
                "POST", "/sessions/%s/finish" % sid, b"", raw=True)
            self.assertEqual(status, 200, body)
            self.assertEqual(body["mask_count"], 2)

            status, body = self.client.request(
                "POST", "/sessions/%s/trimaps" % sid,
                {"foreground": [[0, 0]], "background": []})
            self.assertEqual(status, 201, body)
            image_no = body["image_no"]

            status, body = self.client.request(
                "GET", "/sessions/%s/images/%d" % (sid, image_no))
            self.assertEqual(status, 200, body)
            results.append(body["trimap"])
        self.assertEqual(results[0], results[1])

    def test_arbitrary_region_rectangles(self):
        h, w = 6, 5
        bitmap = [1] * (h * w)
        sid = self._create_session(w, h)
        self.client.request("POST", "/sessions/%s/blocks" % sid,
                            json.dumps([rle_obj(h, w, bitmap)]).encode(),
                            raw=True)
        self.client.request("POST", "/sessions/%s/finish" % sid, b"",
                            raw=True)
        status, body = self.client.request(
            "POST", "/sessions/%s/trimaps" % sid,
            {"foreground": [], "background": []})
        image_no = body["image_no"]
        status, body = self.client.request(
            "GET", "/sessions/%s/images/%d?x=1&y=2&width=3&height=2"
            % (sid, image_no))
        self.assertEqual(status, 200)
        self.assertEqual(body["width"], 3)
        self.assertEqual(body["height"], 2)
        self.assertEqual(len(body["trimap"]), 6)
        self.assertTrue(all(v == 255 for v in body["trimap"]))

    def test_no_match_returns_404(self):
        h, w = 4, 3
        sid = self._create_session(w, h)
        self.client.request("POST", "/sessions/%s/blocks" % sid,
                            json.dumps([rle_obj(h, w, [0] * 12)]).encode(),
                            raw=True)
        self.client.request("POST", "/sessions/%s/finish" % sid, b"",
                            raw=True)
        status, body = self.client.request(
            "POST", "/sessions/%s/trimaps" % sid,
            {"foreground": [[0, 0]], "background": []})
        self.assertEqual(status, 404)
        self.assertIn("error", body)

    def test_bad_rle_fails_session_but_committed_mask_survives(self):
        h, w = 4, 3
        sid = self._create_session(w, h)
        good = json.dumps([rle_obj(h, w, [1] * 12)])
        self.client.request("POST", "/sessions/%s/blocks" % sid,
                            (good[:-1] + ', {"size":[4,3],"counts":[5,3]}]'
                             ).encode(), raw=True)
        # session must be failed now
        status, body = self.client.request(
            "POST", "/sessions/%s/blocks" % sid, b"[]", raw=True)
        self.assertEqual(status, 409)
        # committed mask still produces a trimap
        status, body = self.client.request(
            "POST", "/sessions/%s/trimaps" % sid,
            {"foreground": [], "background": []})
        self.assertEqual(status, 201, body)

    def test_truncation_caught_at_finish(self):
        sid = self._create_session()
        self.client.request("POST", "/sessions/%s/blocks" % sid,
                            b'[{"size":[4,3],"counts":[12]', raw=True)
        status, body = self.client.request(
            "POST", "/sessions/%s/finish" % sid, b"", raw=True)
        self.assertEqual(status, 400)
        self.assertIn("truncated", body["error"])

    def test_bad_utf8_rejected(self):
        sid = self._create_session()
        status, body = self.client.request(
            "POST", "/sessions/%s/blocks" % sid, b'[{"\xff', raw=True)
        self.assertEqual(status, 400)

    def test_dimension_validation(self):
        status, body = self.client.request(
            "POST", "/sessions", {"width": -1, "height": 4})
        self.assertEqual(status, 400)
        status, body = self.client.request(
            "POST", "/sessions", {"width": "3", "height": 4})
        self.assertEqual(status, 400)

    def test_unknown_session_404(self):
        status, _ = self.client.request(
            "GET", "/sessions/does-not-exist/images/1")
        self.assertEqual(status, 404)

    def test_immutable_old_image_after_new_trimap(self):
        h, w = 4, 3
        masks = [
            rle_obj(h, w, [1, 1, 0, 0, 1, 1, 0, 0, 1, 1, 0, 0]),
            rle_obj(h, w, [0] * 12),
        ]
        sid = self._create_session(w, h)
        self.client.request("POST", "/sessions/%s/blocks" % sid,
                            json.dumps(masks).encode(), raw=True)
        self.client.request("POST", "/sessions/%s/finish" % sid, b"",
                            raw=True)
        _, first = self.client.request(
            "POST", "/sessions/%s/trimaps" % sid,
            {"foreground": [[0, 0]], "background": []})
        _, second = self.client.request(
            "POST", "/sessions/%s/trimaps" % sid,
            {"foreground": [], "background": [[0, 2]]})
        self.assertNotEqual(first["image_no"], second["image_no"])
        _, r1 = self.client.request(
            "GET", "/sessions/%s/images/%d" % (sid, first["image_no"]))
        _, r1_again = self.client.request(
            "GET", "/sessions/%s/images/%d" % (sid, first["image_no"]))
        self.assertEqual(r1["trimap"], r1_again["trimap"])

    def test_random_split_equivalence_with_on_disk_bytes(self):
        """The stored mask payload must be identical for any chunking."""
        import random
        h, w = 8, 6
        rng = random.Random(13)
        bitmap = [rng.randint(0, 1) for _ in range(h * w)]
        doc = json.dumps([rle_obj(h, w, bitmap),
                          rle_obj(h, w, bitmap[::-1])]).encode()
        stored_masks, stored_indexes = [], []
        for _ in range(4):
            sid = self._create_session(w, h)
            i = 0
            while i < len(doc):
                step = rng.randint(1, 7)
                self.client.request(
                    "POST", "/sessions/%s/blocks" % sid,
                    doc[i:i + step], raw=True)
                i += step
            self.client.request("POST", "/sessions/%s/finish" % sid,
                                b"", raw=True)
            sess_dir = os.path.join(self.tmp, sid)
            with open(os.path.join(sess_dir, "masks.bin"), "rb") as f:
                stored_masks.append(f.read())
            with open(os.path.join(sess_dir, "index.bin"), "rb") as f:
                stored_indexes.append(f.read())
        self.assertEqual(len(set(stored_masks)), 1)
        self.assertEqual(len(set(stored_indexes)), 1)

    def test_concurrent_region_reads_are_safe(self):
        import concurrent.futures
        h, w = 4, 3
        sid = self._create_session(w, h)
        self.client.request("POST", "/sessions/%s/blocks" % sid,
                            json.dumps([rle_obj(
                                h, w, [1, 1, 0, 0] * 3)]).encode(), raw=True)
        self.client.request("POST", "/sessions/%s/finish" % sid,
                            b"", raw=True)
        _, body = self.client.request(
            "POST", "/sessions/%s/trimaps" % sid,
            {"foreground": [], "background": []})
        image_no = body["image_no"]

        def read_one(i):
            x = i % w
            status, body = self.client.request(
                "GET", "/sessions/%s/images/%d?x=%d&y=0&width=1&height=%d"
                % (sid, image_no, x, h))
            return x, status, tuple(body["trimap"])

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(read_one, range(40)))
        self.assertTrue(all(status == 200 for _, status, _ in results))
        # Same column requested repeatedly must always return the same data.
        per_column = {}
        for x, _, data in results:
            per_column.setdefault(x, set()).add(data)
        self.assertTrue(all(len(v) == 1 for v in per_column.values()))
        self.assertEqual(len(per_column), w)


if __name__ == "__main__":
    unittest.main()
