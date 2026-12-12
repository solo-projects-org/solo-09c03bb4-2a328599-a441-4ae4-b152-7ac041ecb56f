#!/usr/bin/env python3
"""Entry point: python -m rleservice or python main.py."""

import os
import sys

from .server import make_server


def main():
    host = os.environ.get("RLE_HOST", "0.0.0.0")
    port = int(os.environ.get("RLE_PORT", "8080"))
    data_root = os.environ.get("RLE_DATA_DIR", "/data")
    max_markers = int(os.environ.get("RLE_MAX_MARKERS", "10000"))
    max_region = int(os.environ.get("RLE_MAX_REGION", "4096"))
    httpd = make_server(host, port, data_root,
                        max_markers=max_markers, max_region=max_region)
    print("rleservice listening on %s:%d (data=%s)" % (host, port, data_root),
          flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.service.shutdown()
        httpd.server_close()


if __name__ == "__main__":
    sys.exit(main())
