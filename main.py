#!/usr/bin/env python3
"""Convenience launcher outside the package directory."""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "app"))

from rleservice.__main__ import main  # noqa: E402

if __name__ == "__main__":
    main()
