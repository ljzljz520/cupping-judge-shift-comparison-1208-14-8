"""Compatibility entry point for the scan HTTP service.

The canonical implementation lives in :mod:`beanbench.scanserver`; this module
re-exports its public surface so callers can import either name.
"""
from .scanserver import (
    ScanHTTPServer,
    ScanService,
    build_server,
    benchmark_service,
    http_load_test,
    make_handler,
    run_scan_benchmark,
    serve_forever,
)

create_scan_server = build_server
create_app = make_handler

__all__ = [
    "ScanHTTPServer", "ScanService", "build_server", "create_scan_server",
    "benchmark_service", "http_load_test", "make_handler", "create_app",
    "run_scan_benchmark", "serve_forever",
]
