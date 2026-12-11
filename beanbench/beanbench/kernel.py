"""Build and invoke the C estimator kernel."""
from __future__ import annotations

import json
import os
import subprocess
import tempfile

HERE = os.path.dirname(os.path.abspath(__file__))
CLIB = os.path.abspath(os.path.join(HERE, "..", "clib"))
BIN = os.path.join(tempfile.gettempdir(), "beanbench_estimator")


def build() -> str:
    src = os.path.join(CLIB, "estimator.c")
    needs = not os.path.exists(BIN) or os.path.getmtime(src) > os.path.getmtime(BIN)
    if needs:
        cmd = ["gcc", "-O3", "-march=native", "-pthread", src, "-o", BIN, "-lm"]
        subprocess.run(cmd, check=True, capture_output=True)
    return BIN


def estimate(ticket_path: str, threads: int = 2) -> dict:
    binary = build()
    out = subprocess.run(
        [binary, ticket_path, "--threads", str(threads)],
        check=True,
        capture_output=True,
        text=True,
    )
    return json.loads(out.stdout)
