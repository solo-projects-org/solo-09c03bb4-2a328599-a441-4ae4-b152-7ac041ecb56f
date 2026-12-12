"""COCO uncompressed RLE storage and fixed-memory streaming operations.

On-disk layout per session (see session.py for the directory layout):

* ``masks.bin``  - concatenated run-length payloads, every run length
  stored as a little-endian unsigned 64-bit integer.
* ``index.bin``  - one 16-byte record per committed mask:
  ``(offset: uint64, n_runs: uint64)`` pointing into ``masks.bin``.

All operations stream the runs in bounded chunks; the full mask bitmap
is never materialized, so RAM use does not depend on the image size or
on the number of masks.

COCO RLE uses column-major (Fortran) order: the runs cover the image
column by column, each column scanned top to bottom.  For an image of
height ``H`` and width ``W`` the linear index of pixel ``(x, y)`` is
``x * H + y``.
"""

import struct

_REC = struct.Struct("<QQ")          # offset, n_runs
_RUN = struct.Struct("<Q")
_READ_CHUNK = 1 << 16                # runs per read chunk (128 KiB)


class RLEError(ValueError):
    """Raised when a run-length encoding is malformed."""


class MaskWriter:
    """Streams one mask's runs into masks.bin and yields its index record.

    ``start_offset`` is the logical byte offset where the mask begins;
    the underlying file object may buffer writes, so the caller is
    responsible for flushing before the record is committed.
    """

    def __init__(self, masks_file, start_offset):
        self._f = masks_file
        self.offset = start_offset
        self.n_runs = 0
        self.total = 0
        self._closed = False

    def add_run(self, length):
        if self._closed:
            raise RLEError("writer already closed")
        if length < 0:
            raise RLEError("negative run length")
        self._f.write(_RUN.pack(length))
        self.n_runs += 1
        self.total += length

    def close(self):
        self._closed = True
        self._f.flush()
        return _REC.pack(self.offset, self.n_runs)


def iter_index(index_path):
    """Yield (mask_seq, offset, n_runs) for every record in index.bin."""
    with open(index_path, "rb") as f:
        seq = 0
        while True:
            data = f.read(_REC.size)
            if not data:
                return
            if len(data) != _REC.size:
                raise RLEError("corrupt mask index")
            offset, n_runs = _REC.unpack(data)
            yield seq, offset, n_runs
            seq += 1


def copy_records(src_masks, records, dst_masks_path, dst_index_path):
    """Copy selected mask payloads into a self-contained frozen image.

    ``records`` is an iterable of (offset, n_runs) into *src_masks*.  The
    destination gets its own run payload file plus an index whose offsets
    point into that copy.  Streaming is done in fixed-size chunks, so
    memory stays bounded regardless of image size or mask count.
    """
    new_records = []
    with open(dst_masks_path, "wb") as out:
        written = 0
        for offset, n_runs in records:
            src_masks.seek(offset)
            remaining = n_runs * _RUN.size
            while remaining:
                chunk = src_masks.read(min(_READ_CHUNK * _RUN.size,
                                           remaining))
                if len(chunk) != min(_READ_CHUNK * _RUN.size, remaining):
                    raise RLEError("truncated mask payload")
                out.write(chunk)
                remaining -= len(chunk)
            new_records.append((written, n_runs))
            written += n_runs * _RUN.size
    with open(dst_index_path, "wb") as f:
        for offset, n_runs in new_records:
            f.write(_REC.pack(offset, n_runs))


def iter_runs(masks_file, offset, n_runs):
    """Yield run lengths for one mask, streaming from disk."""
    masks_file.seek(offset)
    remaining = n_runs
    while remaining:
        chunk = min(_READ_CHUNK, remaining)
        buf = masks_file.read(chunk * _RUN.size)
        if len(buf) != chunk * _RUN.size:
            raise RLEError("truncated mask payload")
        for i in range(chunk):
            yield _RUN.unpack_from(buf, i * _RUN.size)[0]
        remaining -= chunk


def values_at(masks_file, offset, n_runs, sorted_positions):
    """Return the mask bit at every position in *sorted_positions*.

    Positions must be ascending linear indices.  The RLE is walked once
    with O(1) scratch space; only the result list (one byte per queried
    position) is allocated.
    """
    positions = list(sorted_positions)
    out = [0] * len(positions)
    pi = 0
    npos = len(positions)
    run_start = 0
    value = 0
    for length in iter_runs(masks_file, offset, n_runs):
        run_end = run_start + length
        while pi < npos and positions[pi] < run_end:
            pos = positions[pi]
            if pos < run_start:
                raise RLEError("positions not sorted ascending")
            out[pi] = value
            pi += 1
        run_start = run_end
        value ^= 1
        if pi >= npos:
            break
    if pi < npos:
        raise RLEError("queried position outside mask extent")
    return out


def region_trimap(masks_file, mask_records, height, width,
                  x, y, rect_w, rect_h):
    """Build a trimap rectangle from a frozen iterable of mask records.

    ``mask_records`` is an iterable of (offset, n_runs).  Returns a
    row-major bytearray of size rect_w*rect_h with values 0
    (background), 128 (unknown) or 255 (foreground).

    Memory is O(rect_w * rect_h); each mask is streamed independently.
    """
    # Target pixels in column-major order so their linear indices are
    # ascending and each RLE can be consumed in a single pass.  Keep two
    # parallel arrays (linear index, row-major output index); both are
    # O(rect_w * rect_h), independent of the full image size.
    target_positions = []
    out_index = []
    for cx in range(x, x + rect_w):
        col_base = cx * height
        local_cx = cx - x
        for cy in range(y, y + rect_h):
            target_positions.append(col_base + cy)
            out_index.append((cy - y) * rect_w + local_cx)

    n_pixels = rect_w * rect_h
    any_foreground = bytearray(n_pixels)
    any_background = bytearray(n_pixels)

    for offset, n_runs in mask_records:
        vals = values_at(masks_file, offset, n_runs, target_positions)
        for i, v in enumerate(vals):
            if v:
                any_foreground[i] = 1
            else:
                any_background[i] = 1

    result = bytearray(n_pixels)
    for i in range(n_pixels):
        fg = any_foreground[i]
        bg = any_background[i]
        if fg and not bg:
            v = 255
        elif bg and not fg:
            v = 0
        else:
            v = 128  # masks disagree, or no masks (caller excludes empty)
        result[out_index[i]] = v
    return result
