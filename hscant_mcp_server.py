#!/usr/bin/env python3
"""Standalone launcher for the hscant_mcp package."""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from hscant_mcp.server import main

if __name__ == "__main__":
    raise SystemExit(main())
