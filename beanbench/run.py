#!/usr/bin/env python3
"""Project entry point so the package runs without installation."""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from beanbench.cli import main

if __name__ == "__main__":
    sys.exit(main())
