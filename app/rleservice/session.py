"""Session lifecycle: streaming ingestion, trimap creation, region reads.

Each session owns a directory::

    <data_root>/<session_id>/
        meta.json      # {"height": H, "width": W, ...}
        masks.bin      # concatenated uint64 LE run lengths
        index.bin      # 16-byte (offset, n_runs) records, one per mask
        images/<n>/
            markers.json   # frozen foreground/background points
            masks.bin      # private copy of the matching run payloads
            index.bin      # 16-byte (offset, n_runs) records into the copy

Committed masks and generated images are immutable: later ingestion or
new trimap requests never touch files that already exist, so old images
stay bit-identical forever.  Image directories hold their *own* copies
of the run payloads (not offsets into ``masks.bin``), so an aborted
upload that truncates ``masks.bin`` back to its pre-request size can
never change pixels of images already handed out.

Uploads are request-scoped transactions: an HTTP block request that ends
before its declared ``Content-Length`` is rolled back to the exact
parser / file state from before the request, so retrying the block (or
sending any equivalent suffix) behaves as if the failed attempt never
happened.  Masks committed by the failed request stay visible to trimap
requests issued while it is still streaming (their bytes were copied on
image creation), but are gone from the session after rollback.
"""

import json
import os
import threading

from . import rle
from .jsonstream import SAXParser, JSONError

DEFAULT_MAX_MARKERS = 10_000
DEFAULT_MAX_REGION = 4096


class SessionError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


class NoMatch(SessionError):
    def __init__(self, message):
        super().__init__(message, status=404)


class _RLEBuilder:
    """SAX builder that accepts only a top-level array of COCO RLE masks.

    Observed path shapes (parser paths):
      root array               begin/end_array  []
      mask element             begin/end_object [i, slot]
      field array              begin/end_array  [i, "size"|"counts", slot]
      field key                key              [i, "size"|"counts"]
      field scalar             scalar           [i, field, j, slot]
    """

    FIELDS = ("size", "counts")

    def __init__(self, session):
        self.s = session
        self.root_seen = False
        self.cur = None          # dict for the mask object in progress
        self._writer = None

    # -- request rollback support ----------------------------------------
    def snapshot(self):
        """Copy the builder state; O(1) unless a field array is open."""
        cur = None
        if self.cur is not None:
            cur = dict(self.cur)
            if cur.get("size") is not None:
                cur["size"] = list(cur["size"])
        writer = None
        if self._writer is not None:
            writer = (self._writer.offset, self._writer.n_runs,
                      self._writer.total)
        return (self.root_seen, cur, writer)

    def restore(self, snap):
        root_seen, cur, writer = snap
        self.root_seen = root_seen
        self.cur = None
        if cur is not None:
            self.cur = dict(cur)
            if self.cur.get("size") is not None:
                self.cur["size"] = list(self.cur["size"])
        self._writer = None
        if writer is not None:
            offset, n_runs, total = writer
            w = rle.MaskWriter(self.s.masks_file, offset)
            w.n_runs = n_runs
            w.total = total
            self._writer = w

    # -- containers -------------------------------------------------------
    def begin_array(self, path):
        if path == []:
            if self.root_seen:
                raise JSONError("duplicate root")
            self.root_seen = True
            return
        # A field array: [mask_index, field_name]
        if len(path) != 2 or not isinstance(path[0], int) \
                or path[1] not in self.FIELDS:
            raise JSONError("unexpected array at %r" % path)
        if self.cur is None:
            raise JSONError("array outside mask object")
        key = path[1]
        if key == "size":
            if self.cur.get("size_started"):
                raise JSONError("duplicate 'size'")
            self.cur["size_started"] = True
            self.cur["size"] = []
        else:
            if self.cur.get("counts_started"):
                raise JSONError("duplicate 'counts'")
            self.cur["counts_started"] = True
            offset = self.s._logical_size
            self._writer = rle.MaskWriter(self.s.masks_file, offset)

    def end_array(self, path):
        if path == [] or (len(path) == 1 and isinstance(path[0], int)):
            return  # root array close
        # field array close: [mask_index, field_name, element_count]
        if len(path) != 3 or path[1] not in self.FIELDS:
            raise JSONError("unexpected array end at %r" % path)
        key = path[1]
        if key == "size":
            size = self.cur["size"]
            if len(size) != 2:
                raise JSONError("'size' must be [height, width]")
            if size != [self.s.height, self.s.width]:
                raise JSONError(
                    "mask size %r does not match session size [%d, %d]"
                    % (size, self.s.height, self.s.width))
            self.cur["size_done"] = True
        elif key == "counts":
            self.cur["counts_done"] = True
        else:  # pragma: no cover - rejected at begin_array
            raise JSONError("unknown array field")

    def begin_object(self, path):
        # Top-level array element: [mask_index, slot]
        if len(path) != 2 or not isinstance(path[0], int):
            raise JSONError("only flat RLE objects are allowed as elements")
        if self.cur is not None:
            raise JSONError("nested objects are not allowed")
        self.cur = {"size": None, "size_done": False, "size_started": False,
                    "counts_done": False, "counts_started": False}

    def end_object(self, path):
        cur = self.cur
        if cur is None:
            raise JSONError("unexpected object end")
        if not cur["size_started"]:
            raise JSONError("mask missing 'size' field")
        if not cur["counts_started"]:
            raise JSONError("mask missing 'counts' field")
        if not cur["size_done"]:
            raise JSONError("mask missing a valid 'size' field")
        if not cur["counts_done"] or self._writer is None:
            raise JSONError("mask missing a valid 'counts' field")
        writer = self._writer
        if writer.n_runs < 1:
            raise JSONError("'counts' must contain at least one run")
        if writer.total != self.s.height * self.s.width:
            raise JSONError(
                "run lengths sum to %d but image has %d pixels"
                % (writer.total, self.s.height * self.s.width))
        record = writer.close()
        self.s._logical_size = writer.offset + writer.n_runs * rle._RUN.size
        self.s.index_file.write(record)
        self.s.index_file.flush()
        self.s.mask_count += 1
        self._writer = None
        self.cur = None

    # -- keys / scalars ---------------------------------------------------
    def key(self, path, name):
        # [mask_index, field_name]
        if self.cur is None or len(path) != 2 \
                or not isinstance(path[0], int):
            raise JSONError("unexpected key %r" % name)
        if name not in self.FIELDS:
            raise JSONError("unknown field %r; only size/counts allowed"
                            % name)

    def scalar(self, path, value):
        # [mask_index, field_name, element_index, slot]
        if self.cur is None or len(path) != 4 \
                or not isinstance(path[0], int) \
                or path[1] not in self.FIELDS \
                or not isinstance(path[2], int):
            raise JSONError("unexpected scalar at %r" % path)
        key, idx = path[1], path[2]
        # bool is a subclass of int: reject it explicitly everywhere.
        if isinstance(value, bool) or not isinstance(value, int):
            raise JSONError("%s entries must be integers" % key)
        if key == "size":
            if idx not in (0, 1):
                raise JSONError("'size' must have exactly 2 entries")
            if value < 0:
                raise JSONError("dimensions must be non-negative")
            self.cur["size"].append(value)
        elif key == "counts":
            if value < 0:
                raise JSONError("run lengths must be non-negative")
            try:
                self._writer.add_run(value)
            except Exception as exc:  # struct.error / RLEError
                raise JSONError("invalid run length: %s" % exc) from exc
        else:  # pragma: no cover - unknown keys rejected earlier
            raise JSONError("unknown field %r" % key)


class Session:
    def __init__(self, sid, root, height, width,
                 max_markers=DEFAULT_MAX_MARKERS,
                 max_region=DEFAULT_MAX_REGION):
        self.sid = sid
        self.dir = os.path.join(root, sid)
        self.height = height
        self.width = width
        self.max_markers = max_markers
        self.max_region = max_region
        os.makedirs(os.path.join(self.dir, "images"))
        self.masks_path = os.path.join(self.dir, "masks.bin")
        self.index_path = os.path.join(self.dir, "index.bin")
        # Fixed-size OS page buffering keeps write syscalls bounded while
        # preserving O(1) scratch memory; flush points define commit order.
        self.masks_file = open(self.masks_path, "w+b", buffering=4096)
        self.index_file = open(self.index_path, "w+b", buffering=0)
        with open(os.path.join(self.dir, "meta.json"), "w") as f:
            json.dump({"id": sid, "height": height, "width": width}, f)
        self.lock = threading.RLock()
        self.state = "open"          # open | closed | failed
        self.error = None
        self.mask_count = 0
        self.image_count = 0
        self._logical_size = 0       # bytes committed to masks.bin so far
        builder = _RLEBuilder(self)
        self.parser = SAXParser(builder)

    # -- ingestion --------------------------------------------------------
    def _fail(self, exc):
        self.state = "failed"
        self.error = str(exc)
        try:
            self.masks_file.flush()
            self.index_file.flush()
        except OSError:
            pass

    def ingest(self, data):
        with self.lock:
            if self.state == "failed":
                raise SessionError("session failed: " + self.error, 409)
            if self.state == "closed":
                raise SessionError("session already finalized", 409)
            try:
                self.parser.feed(data)
            except (JSONError, rle.RLEError, UnicodeError) as exc:
                self._fail(exc)
                raise SessionError(str(exc))

    # -- request-scoped transactions -------------------------------------
    def begin_request(self):
        """Mark the start of one /blocks HTTP request.

        Returns an opaque checkpoint.  Everything the request appends can
        be undone with :meth:`rollback_request`, restoring exactly the
        state before the request even if it stopped mid-number, mid
        string or mid escape sequence.
        """
        with self.lock:
            if self.state in ("failed", "closed"):
                return None
            parser_snap = self.parser.snapshot()
            builder_snap = self.parser.builder.snapshot()
            self.masks_file.flush()
            self.index_file.flush()
            return (parser_snap, builder_snap, self._logical_size,
                    self.mask_count, self.masks_file.tell(),
                    self.index_file.tell(), self.state, self.error)

    def rollback_request(self, checkpoint):
        """Undo every effect of the current (aborted) block request."""
        if checkpoint is None:
            return
        parser_snap, builder_snap, logical_size, mask_count, \
            masks_end, index_end, state, error = checkpoint
        with self.lock:
            # Completely undo the parse: parser state, partially written
            # mask payload and any mask records committed by this request.
            self.parser.restore(parser_snap)
            self.parser.builder.restore(builder_snap)
            # Discard the uncommitted tail (including whole masks this
            # request committed) and resume appending at the pre-request
            # end.  Runs of a mask that was already in progress before
            # the request live below masks_end and are preserved; the
            # restored writer continues after them.
            self.masks_file.flush()
            self.masks_file.truncate(masks_end)
            self.masks_file.seek(masks_end)
            self._logical_size = logical_size
            self.mask_count = mask_count
            self.index_file.truncate(index_end)
            self.index_file.seek(0, os.SEEK_END)
            self.state = state
            self.error = error

    def commit_request(self, checkpoint):
        """Keep a fully received request's effects; flush for the next one."""
        if checkpoint is None:
            return
        with self.lock:
            self.masks_file.flush()

    def finish(self):
        with self.lock:
            if self.state == "failed":
                raise SessionError("session failed: " + self.error, 409)
            if self.state == "closed":
                return
            try:
                self.parser.finish()
            except JSONError as exc:
                self._fail(exc)
                raise SessionError(str(exc))
            self.state = "closed"

    # -- trimap creation --------------------------------------------------
    @staticmethod
    def _check_points(points, name):
        if not isinstance(points, list):
            raise SessionError("%s must be an array of [x, y] pairs" % name)
        for p in points:
            if (not isinstance(p, list) or len(p) != 2
                    or any(isinstance(v, bool) or not isinstance(v, int)
                           for v in p)):
                raise SessionError("%s points must be integer [x, y] pairs"
                                   % name)
        return points

    def _validate_points(self, fg, bg):
        self._check_points(fg, "foreground")
        self._check_points(bg, "background")
        if len(fg) + len(bg) > self.max_markers:
            raise SessionError("too many marker points (limit %d)"
                               % self.max_markers)
        for label, pts in (("foreground", fg), ("background", bg)):
            for x, y in pts:
                if not (0 <= x < self.width and 0 <= y < self.height):
                    raise SessionError(
                        "%s point (%d, %d) outside image %dx%d"
                        % (label, x, y, self.width, self.height))

    def create_image(self, fg_points, bg_points):
        self._validate_points(fg_points, bg_points)
        positions = sorted({x * self.height + y
                            for x, y in fg_points + bg_points})
        fg_set = {x * self.height + y for x, y in fg_points}
        bg_set = {x * self.height + y for x, y in bg_points}

        with self.lock:
            # A failed ingestion stops *reception* only; every mask that
            # had been fully committed before the error remains valid and
            # usable, so trimap creation is still allowed in that state.
            self.image_count += 1
            image_no = self.image_count
            img_dir = os.path.join(self.dir, "images", "%06d" % image_no)
            os.makedirs(img_dir)

            matched = []
            with open(self.masks_path, "rb", buffering=0) as mf:
                for _seq, offset, n_runs in rle.iter_index(self.index_path):
                    # O(number of markers) per mask; markers are capped.
                    bits = dict(zip(
                        positions,
                        rle.values_at(mf, offset, n_runs, positions)))
                    if all(bits[p] == 1 for p in fg_set) and \
                       all(bits[p] == 0 for p in bg_set):
                        matched.append((offset, n_runs))

                if not matched:
                    os.rmdir(img_dir)
                    self.image_count -= 1
                    raise NoMatch("no mask matches all marker points")

                # Copy the matching run payloads into the image's own files
                # so the image never depends on masks.bin staying put:
                # later uploads (including rolled-back ones) cannot change
                # it, and reading it takes no session-wide lock, so a
                # paused upload can still be served from the masks that
                # have already been received.
                tmp_masks = os.path.join(img_dir, "masks.tmp")
                tmp_index = os.path.join(img_dir, "index.tmp")
                rle.copy_records(mf, matched, tmp_masks, tmp_index)
            # Publish the payload atomically so concurrent readers never
            # observe a half-written image directory.
            os.replace(tmp_index, os.path.join(img_dir, "index.bin"))
            os.replace(tmp_masks, os.path.join(img_dir, "masks.bin"))
            with open(os.path.join(img_dir, "markers.json"), "w") as f:
                json.dump({"foreground": fg_points,
                           "background": bg_points}, f)
            return image_no

    # -- region reads -----------------------------------------------------
    def read_region(self, image_no, x, y, rect_w, rect_h):
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise SessionError("region origin outside image")
        if rect_w <= 0 or rect_h <= 0:
            raise SessionError("region width/height must be positive")
        if rect_w > self.max_region or rect_h > self.max_region:
            raise SessionError("region side exceeds limit %d"
                               % self.max_region)
        if x + rect_w > self.width or y + rect_h > self.height:
            raise SessionError("region extends beyond image bounds")
        img_dir = os.path.join(self.dir, "images", "%06d" % image_no)
        img_masks = os.path.join(img_dir, "masks.bin")
        img_index = os.path.join(img_dir, "index.bin")
        if not (os.path.isfile(img_masks) and os.path.isfile(img_index)):
            raise SessionError("image %d not found" % image_no, 404)
        records = []
        with open(img_index, "rb") as f:
            data = f.read()
        if len(data) % rle._REC.size:
            raise SessionError("corrupt image index", 500)
        for i in range(0, len(data), rle._REC.size):
            records.append(rle._REC.unpack_from(data, i))
        # The image owns its payload copy, so no session lock is needed.
        with open(img_masks, "rb", buffering=0) as mf:
            return rle.region_trimap(mf, records, self.height, self.width,
                                     x, y, rect_w, rect_h)

    def close(self):
        with self.lock:
            for f in (self.masks_file, self.index_file):
                try:
                    f.close()
                except OSError:
                    pass
