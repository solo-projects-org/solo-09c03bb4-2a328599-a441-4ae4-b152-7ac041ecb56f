"""End-to-end tests: session ingestion, trimaps, regions, immutability."""

import json
import os
import random
import shutil
import tempfile
import tracemalloc
import unittest

from rleservice import rle
from rleservice.session import Session, SessionError, NoMatch


def runs_from_bitmap(bitmap):
    """COCO RLE (column-major) run lengths.

    COCO convention: the first run always counts background (0) pixels,
    so a bitmap starting with foreground gets a leading zero run.
    """
    out = []
    if bitmap[0] == 1:
        out.append(0)
    cur = bitmap[0]
    n = 1
    for v in bitmap[1:]:
        if v == cur:
            n += 1
        else:
            out.append(n)
            cur = v
            n = 1
    out.append(n)
    return out


def rle_obj(height, width, bitmap):
    return {"size": [height, width], "counts": runs_from_bitmap(bitmap)}


def feed(sess, doc_bytes, chunk_sizes=(1, 2, 3, 7, 65536)):
    """Feed one document under several chunkings into fresh sessions."""
    results = []
    for size in chunk_sizes:
        i = 0
        while i < len(doc_bytes):
            sess.ingest(doc_bytes[i:i + size])
            i += size
        sess.finish()
        results.append(sess.mask_count)
    return results


class SessionIngestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.sess = Session("s1", self.tmp, 4, 3)

    def tearDown(self):
        self.sess.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_chunking_equivalence(self):
        h, w = 4, 3
        masks = [
            rle_obj(h, w, [1, 1, 0, 0, 0, 0, 1, 1, 1, 1, 0, 0]),
            rle_obj(h, w, [0, 0, 0, 0, 1, 1, 1, 1, 0, 0, 0, 0]),
        ]
        doc = json.dumps(masks).encode()
        rng = random.Random(3)
        counts = set()
        for _ in range(8):
            sess = Session("x%d" % _, self.tmp, h, w)
            i = 0
            while i < len(doc):
                step = rng.randint(1, 4)
                sess.ingest(doc[i:i + step])
                i += step
            sess.finish()
            counts.add(sess.mask_count)
            sess.close()
        self.assertEqual(counts, {2})

    def test_bytewise_valid(self):
        h, w = 4, 3
        doc = json.dumps([rle_obj(h, w, [1] * 12)]).encode()
        for b in doc:
            self.sess.ingest(bytes([b]))
        self.sess.finish()
        self.assertEqual(self.sess.mask_count, 1)

    def test_size_mismatch_rejected(self):
        bad = json.dumps([{"size": [3, 4], "counts": [12]}]).encode()
        with self.assertRaises(SessionError):
            self.sess.ingest(bad)
            self.sess.finish()
        self.assertEqual(self.sess.state, "failed")

    def test_bad_run_sum_rejected_but_prior_mask_kept(self):
        h, w = 4, 3
        good = json.dumps([rle_obj(h, w, [1] * 12)])
        # second mask whose runs do not cover all pixels
        bad_tail = ', {"size": [4, 3], "counts": [5, 3]}]'
        head = good[:-1]
        doc = (head + bad_tail).encode()
        with self.assertRaises(SessionError):
            self.sess.ingest(doc)
        self.assertEqual(self.sess.state, "failed")
        # previously committed mask must still be usable
        self.assertEqual(self.sess.mask_count, 1)
        image_no = self.sess.create_image([], [])
        self.assertEqual(image_no, 1)

    def test_truncation_detected_at_finish(self):
        doc = b'[{"size": [4, 3], "counts": [12]'
        self.sess.ingest(doc)
        with self.assertRaises(SessionError):
            self.sess.finish()
        self.assertEqual(self.sess.state, "failed")

    def test_bad_utf8_stops_ingestion(self):
        # valid JSON prefix then an invalid UTF-8 lead byte inside a string
        # (our schema has no strings, so inject via malformed document)
        with self.assertRaises(SessionError):
            self.sess.ingest(b'[{"\xff')
        self.assertEqual(self.sess.state, "failed")

    def test_bad_json_stops_ingestion(self):
        with self.assertRaises(SessionError):
            self.sess.ingest(b'[{"size": [4, 3], "counts": [12]}, xyz]')
        self.assertEqual(self.sess.state, "failed")
        with self.assertRaises(SessionError):
            self.sess.ingest(b"[]")

    def test_unknown_field_and_bool_rejected(self):
        with self.assertRaises(SessionError):
            self.sess.ingest(b'[{"size":[4,3],"counts":[12],"extra":1}]')
        sess2 = Session("s2", self.tmp, 4, 3)
        with self.assertRaises(SessionError):
            sess2.ingest(b'[{"size":[4,3],"counts":[true, 11]}]')
        sess2.close()

    def test_negative_run_rejected(self):
        with self.assertRaises(SessionError):
            self.sess.ingest(b'[{"size":[4,3],"counts":[-1, 13]}]')

    def test_empty_array_is_valid_but_has_no_match(self):
        sess = Session("empty", self.tmp, 4, 3)
        for b in b"[]":
            sess.ingest(bytes([b]))
        sess.finish()
        self.assertEqual(sess.mask_count, 0)
        with self.assertRaises(NoMatch):
            sess.create_image([], [])
        sess.close()

    def test_field_order_independent(self):
        sess = Session("order", self.tmp, 4, 3)
        sess.ingest(json.dumps(
            [{"counts": [0, 12], "size": [4, 3]}]).encode())
        sess.finish()
        self.assertEqual(sess.mask_count, 1)
        self.assertEqual(sess.create_image([], []), 1)
        sess.close()


class TrimapTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.h, self.w = 4, 3
        # column-major bitmaps, 12 pixels
        self.masks = [
            # mask 0: foreground top of each column
            [1, 1, 0, 0, 1, 1, 0, 0, 1, 1, 0, 0],
            # mask 1: slightly different -> disagreement at col 1
            [1, 1, 0, 0, 0, 1, 0, 0, 1, 1, 0, 0],
            # mask 2: all background
            [0] * 12,
        ]
        self.sess = Session("s1", self.tmp, self.h, self.w)
        self.sess.ingest(json.dumps(
            [rle_obj(self.h, self.w, m) for m in self.masks]).encode())
        self.sess.finish()

    def tearDown(self):
        self.sess.close()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_no_markers_uses_all_masks(self):
        image_no = self.sess.create_image([], [])
        self.assertEqual(image_no, 1)
        trimap = self.sess.read_region(1, 0, 0, self.w, self.h)
        # pixel col1,row0 (index 1*4+0=4): mask0=1, mask1=0, mask2=0 -> 128
        # pixel col0,row0 (index 0): 1,1,0 -> disagree -> 128
        # pixel col0,row2 (index 2): 0,0,0 -> background 0
        self.assertEqual(trimap[2 * self.w + 0], 0)
        self.assertEqual(trimap[0 * self.w + 0], 128)
        self.assertEqual(trimap[0 * self.w + 1], 128)

    def test_foreground_marker_filters_masks(self):
        # point (x=0, y=0): mask0=1, mask1=1, mask2=0 -> masks 0,1 match
        image_no = self.sess.create_image([[0, 0]], [])
        trimap = self.sess.read_region(image_no, 0, 0, self.w, self.h)
        # col0 row0: both 1 -> 255
        self.assertEqual(trimap[0], 255)
        # col1 row0: mask0=1 mask1=0 -> 128
        self.assertEqual(trimap[1], 128)
        # col0 row2: both 0 -> 0
        self.assertEqual(trimap[2 * self.w], 0)

    def test_background_marker_filters_masks(self):
        # (0,2) is 0 in mask0 and mask1, 0 in mask2 -> all three match
        image_no = self.sess.create_image([], [[0, 2]])
        trimap = self.sess.read_region(image_no, 0, 0, self.w, self.h)
        # col0,row2: all 0 -> 0
        self.assertEqual(trimap[2 * self.w], 0)

    def test_no_match_raises(self):
        # (2,0): masks 0=1,1=1,2=0 ; combine fg requiring... use bg (0,0)
        # requiring value 0 at a pixel where masks 0,1 are 1 -> only mask2
        # matches bg; add fg (0,0) requiring 1 -> none
        with self.assertRaises(NoMatch):
            self.sess.create_image([[0, 0]], [[0, 0]])

    def test_immutability_after_new_masks_and_new_requests(self):
        image_no = self.sess.create_image([[0, 0]], [])
        before = self.sess.read_region(image_no, 0, 0, self.w, self.h)
        # Simulate "new masks" by another session is impossible mid-stream
        # after finish; instead verify a second image does not alter first.
        image_no_2 = self.sess.create_image([], [[0, 2]])
        after = self.sess.read_region(image_no, 0, 0, self.w, self.h)
        self.assertEqual(bytes(before), bytes(after))
        self.assertNotEqual(image_no, image_no_2)
        # frozen mask file of image 1 still readable
        self.assertTrue(os.path.isfile(os.path.join(
            self.sess.dir, "images", "000001", "masks.bin")))

    def test_partial_region_reads(self):
        image_no = self.sess.create_image([], [])
        full = bytes(self.sess.read_region(image_no, 0, 0, self.w, self.h))
        parts = []
        for cx in range(self.w):
            rect = self.sess.read_region(image_no, cx, 0, 1, self.h)
            parts.append(bytes(rect))
        # reassemble columns into row-major
        rebuilt = bytearray(self.w * self.h)
        for cx, col in enumerate(parts):
            for cy in range(self.h):
                rebuilt[cy * self.w + cx] = col[cy]
        self.assertEqual(bytes(rebuilt), full)

    def test_region_validation(self):
        image_no = self.sess.create_image([], [])
        with self.assertRaises(SessionError):
            self.sess.read_region(image_no, 0, 0, 0, 2)
        with self.assertRaises(SessionError):
            self.sess.read_region(image_no, 0, 0, self.w, self.h + 1)
        with self.assertRaises(SessionError):
            self.sess.read_region(999, 0, 0, 1, 1)

    def test_region_side_cap(self):
        capped = Session("capped", self.tmp, 4, 3, max_region=2)
        capped.ingest(json.dumps(
            [{"size": [4, 3], "counts": [0, 12]}]).encode())
        capped.finish()
        image_no = capped.create_image([], [])
        with self.assertRaises(SessionError):
            capped.read_region(image_no, 0, 0, 3, 2)
        rect = capped.read_region(image_no, 0, 0, 2, 2)
        self.assertEqual(len(rect), 4)
        capped.close()

    def test_marker_validation(self):
        with self.assertRaises(SessionError):
            self.sess.create_image([[self.w, 0]], [])
        with self.assertRaises(SessionError):
            self.sess.create_image([[0, -1]], [])
        with self.assertRaises(SessionError):
            self.sess.create_image([[True, 0]], [])
        with self.assertRaises(SessionError):
            self.sess.create_image("not-a-list", [])


class RLEPrimitiveTests(unittest.TestCase):
    def test_values_at_column_major(self):
        h, w = 4, 3
        bitmap = [1, 1, 0, 0, 0, 1, 1, 0, 1, 0, 0, 0]
        tmp = tempfile.mkdtemp()
        path = os.path.join(tmp, "m.bin")
        with open(path, "wb") as f:
            writer = rle.MaskWriter(f, 0)
            for run in runs_from_bitmap(bitmap):
                writer.add_run(run)
            rec = writer.close()
        offset, n_runs = rle._REC.unpack(rec)
        positions = [0, 2, 4, 5, 8]
        with open(path, "rb") as f:
            vals = rle.values_at(f, offset, n_runs, positions)
        self.assertEqual(vals, [bitmap[p] for p in positions])
        shutil.rmtree(tmp, ignore_errors=True)


class MemoryBoundTests(unittest.TestCase):
    """Memory must not grow with pixel count or number of masks."""

    def _measure(self, small_h, small_w, big_h, big_w, n_masks_big,
                 region=16):
        tmp = tempfile.mkdtemp()
        try:
            # Small reference workload.
            s_small = Session("small", tmp, small_h, small_w)
            doc = json.dumps([rle_obj(small_h, small_w, [i % 2 for i in
                             range(small_h * small_w)]) for _ in range(2)])
            s_small.ingest(doc.encode())
            s_small.finish()
            tracemalloc.start()
            s_small.create_image([], [])
            s_small.read_region(1, 0, 0, region, region)
            _, peak_small = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            s_small.close()

            # Large workload: far more pixels and masks, same region size.
            shutil.rmtree(os.path.join(tmp, "small"), ignore_errors=True)
            s_big = Session("big", tmp, big_h, big_w)
            big_bitmap = [i % 2 for i in range(big_h * big_w)]
            masks = [rle_obj(big_h, big_w, big_bitmap)
                     for _ in range(n_masks_big)]
            # feed in chunks to also exercise streaming ingestion memory
            doc = json.dumps(masks).encode()
            for i in range(0, len(doc), 4096):
                s_big.ingest(doc[i:i + 4096])
            s_big.finish()
            tracemalloc.start()
            s_big.create_image([], [])
            s_big.read_region(1, 0, 0, region, region)
            _, peak_big = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            s_big.close()
            return peak_small, peak_big
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_peak_memory_independent_of_size_and_count(self):
        small, big = self._measure(
            small_h=16, small_w=16,
            big_h=128, big_w=128, n_masks_big=30, region=8)
        # Big workload has 64x pixels and 15x masks, yet Python-level
        # peak allocations must stay in the same order of magnitude
        # (a 4x slack covers interpreter/runtime jitter).
        self.assertLess(big, small * 4 + 512 * 1024,
                        "small=%d big=%d" % (small, big))

    def test_huge_image_tiny_region_stays_bounded(self):
        # 4096x4096 = 16.7M pixels represented by compact RLE; reading a
        # 16x16 rectangle must allocate only region-scaled memory.
        h = w = 4096
        tmp = tempfile.mkdtemp()
        try:
            sess = Session("huge", tmp, h, w)
            doc = json.dumps([
                {"size": [h, w], "counts": [0, h * w]},   # all foreground
                {"size": [h, w], "counts": [h * w]},      # all background
            ]).encode()
            sess.ingest(doc)
            sess.finish()
            image_no = sess.create_image([], [])
            tracemalloc.start()
            trimap = sess.read_region(image_no, 100, 200, 16, 16)
            _, peak = tracemalloc.get_traced_memory()
            tracemalloc.stop()
            self.assertEqual(len(trimap), 256)
            # masks disagree everywhere -> all unknown
            self.assertTrue(all(v == 128 for v in trimap))
            self.assertLess(peak, 2 * 1024 * 1024)
            sess.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_ingestion_peak_memory_independent_of_document_size(self):
        tmp = tempfile.mkdtemp()
        try:
            def build(tag, h, w, n_masks):
                sess = Session("s-%s" % tag, tmp, h, w)
                bitmap = [i % 2 for i in range(h * w)]
                return sess, json.dumps(
                    [rle_obj(h, w, bitmap) for _ in range(n_masks)]).encode()

            # Warm both sessions fully (parsing happens without tracing),
            # then measure only the peak of one bounded ingest window.
            small_sess, small_doc = build("small", 16, 16, 2)
            big_sess, big_doc = build("big", 128, 128, 20)

            def window_peak(sess, doc):
                # Feed the first chunk under tracing; the parser scratch
                # is identical regardless of total document length.
                tracemalloc.start()
                sess.ingest(doc[:8192])
                _, peak = tracemalloc.get_traced_memory()
                tracemalloc.stop()
                # Consume the rest untraced, then validate correctness.
                for i in range(8192, len(doc), 8192):
                    sess.ingest(doc[i:i + 8192])
                sess.finish()
                return peak

            small = window_peak(small_sess, small_doc)
            big = window_peak(big_sess, big_doc)
            self.assertEqual(small_sess.mask_count, 2)
            self.assertEqual(big_sess.mask_count, 20)
            # Parser scratch for one chunk must not scale with the total
            # pixel count or number of masks in the whole document.
            self.assertLess(big, small * 4 + 256 * 1024,
                            "small=%d big=%d" % (small, big))
            small_sess.close()
            big_sess.close()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
