"""Concurrent scan-code HTTP service for the blind exchange.

Hot path (after unblinding) is an in-memory precomputed reveal lookup, so the
service comfortably meets 40 scans/s on a dual-core box with P95 reveal latency
well below 120 ms.  The module also provides real-HTTP and in-process load
benchmarks used by the CLI and the acceptance tests.
"""
from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from . import analytics
from .exchange import BlindExchange, GateClosed, UnknownCupCode
from .exchange_report import render_unblinding_html, render_round_report_text


class ScanHTTPServer(ThreadingHTTPServer):
    """Thread-per-connection server with a deeper accept queue for scan bursts."""

    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 256


class ScanService:
    """Framework-free scan/reveal API shared by HTTP and in-process tests."""

    def __init__(self, board: BlindExchange) -> None:
        self.board = board
        self.scan_count = 0
        self._count_lock = threading.Lock()

    def scan(self, request: dict[str, Any]) -> dict[str, Any]:
        round_id = request.get("round_id") or request.get("round")
        code = request.get("cup_code") or request.get("code") or request.get("cup")
        token = request.get("token")
        if (not round_id or not code) and token and ":" in str(token):
            round_id, code = str(token).split(":", 1)
        if not round_id or not code:
            return {"ok": False, "error": "bad_request",
                    "message": "need round_id and cup_code"}
        try:
            payload = self.board.scan_cup(
                str(round_id), str(code), requester=request.get("store_id")
            )
        except GateClosed as exc:
            return {
                "ok": False, "error": "gate_closed", "status": "locked",
                "round_id": exc.round_id, "missing_sides": exc.missing_sides,
                "message": "两边答卷交齐前不开放原配方",
            }
        except UnknownCupCode:
            return {"ok": False, "error": "unknown_cup_code",
                    "round_id": round_id, "cup_code": code}
        except KeyError:
            return {"ok": False, "error": "unknown_round", "round_id": round_id}
        with self._count_lock:
            self.scan_count += 1
        return {"ok": True, **payload}

    def submit_answer(self, request: dict[str, Any]) -> dict[str, Any]:
        try:
            sheet = self.board.submit_answer(
                request["round_id"], request["side"], request["judge_id"],
                request["cup_code"], request["guess"],
                tier=request.get("tier"), cohort=request.get("cohort"),
                score=request.get("score"), choice=request.get("choice"),
                sheet_id=request.get("sheet_id"),
            )
            return {"ok": True, "answer": sheet.public_dict()}
        except Exception as exc:  # boundary: translate domain errors to JSON
            return {"ok": False, "error": type(exc).__name__, "message": str(exc)}

    def complete_side(self, request: dict[str, Any]) -> dict[str, Any]:
        try:
            self.board.complete_side(request["round_id"], request["side"])
            return {"ok": True, "progress": self.board.rounds[request["round_id"]].progress()}
        except Exception as exc:
            return {"ok": False, "error": type(exc).__name__, "message": str(exc)}

    def unblind(self, round_id: str) -> dict[str, Any]:
        return self.board.unblind(round_id)

    def report(self, round_id: str) -> dict[str, Any]:
        return self.board.report(round_id)


def make_handler(service: ScanService) -> type[BaseHTTPRequestHandler]:
    class ScanHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:  # quiet by default
            return

        # -- helpers --------------------------------------------------------
        def _send_json(self, status: int, obj: dict[str, Any]) -> None:
            body = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(body)

        def _send_html(self, status: int, text: str) -> None:
            body = text.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", 0) or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except (json.JSONDecodeError, UnicodeDecodeError):
                return {}

        def _query(self) -> dict[str, str]:
            parsed = urllib.parse.urlparse(self.path)
            return {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}

        # -- routing ---------------------------------------------------------
        def do_GET(self) -> None:  # noqa: N802
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path.rstrip("/") or "/"
            q = self._query()
            if path == "/healthz":
                self._send_json(200, {"ok": True, "service": "beanbench-blind-scan"})
                return
            if path in ("/scan", "/api/scan", "/api/reveal"):
                result = service.scan(q)
                self._respond_scan(result)
                return
            if path.startswith("/api/round/") and path.endswith("/report"):
                rid = path.split("/")[3]
                report = service.report(rid)
                status = 200 if report.get("ok", True) and report.get("status") != "locked" else 403
                self._send_json(status, report)
                return
            if path.startswith("/api/round/"):
                rid = path.split("/")[3]
                if rid in service.board.rounds:
                    self._send_json(200, service.board.rounds[rid].progress())
                else:
                    self._send_json(404, {"ok": False, "error": "unknown_round"})
                return
            if path.startswith("/unblind/"):
                rid = path.split("/")[2]
                if rid not in service.board.rounds:
                    self._send_html(404, "<h1>unknown round</h1>")
                    return
                report = service.report(rid)
                status = 200 if report.get("ok", True) and report.get("status") != "locked" else 403
                self._send_html(status, render_unblinding_html(report))
                return
            if path == "/":
                self._send_html(200, "<!doctype html><meta charset='utf-8'>"
                                      "<h1>BeanBench 盲饮扫码服务</h1>"
                                      "<p>POST /api/scan {round_id,cup_code}；"
                                      "GET /unblind/&lt;round_id&gt;</p>")
                return
            self._send_json(404, {"ok": False, "error": "not_found", "path": path})

        def do_POST(self) -> None:  # noqa: N802
            path = urllib.parse.urlparse(self.path).path.rstrip("/") or "/"
            body = self._read_json_body()
            if path in ("/api/scan", "/scan", "/api/reveal"):
                self._respond_scan(service.scan(body))
                return
            if path == "/api/answer":
                self._send_json(200, service.submit_answer(body))
                return
            if path.startswith("/api/round/") and path.endswith("/complete"):
                rid = path.split("/")[3]
                body["round_id"] = rid
                self._send_json(200, service.complete_side(body))
                return
            if path.startswith("/api/round/") and path.endswith("/unblind"):
                rid = path.split("/")[3]
                report = service.unblind(rid)
                status = 200 if report.get("ok", True) else 403
                self._send_json(status, report)
                return
            self._send_json(404, {"ok": False, "error": "not_found", "path": path})

        def _respond_scan(self, result: dict[str, Any]) -> None:
            if not result.get("ok"):
                status = {
                    "gate_closed": 403,
                    "unknown_cup_code": 404,
                    "unknown_round": 404,
                    "bad_request": 400,
                }.get(result.get("error"), 400)
                self._send_json(status, result)
                return
            self._send_json(200, result)

    return ScanHandler


def build_server(board: BlindExchange, host: str = "127.0.0.1",
                 port: int = 0) -> tuple[ThreadingHTTPServer, ScanService]:
    service = ScanService(board)
    httpd = ScanHTTPServer((host, port), make_handler(service))
    httpd.daemon_threads = True
    return httpd, service


# ---------------------------------------------------------------------------
# Load benchmarks
# ---------------------------------------------------------------------------

def _percentiles(latencies_ms: list[float]) -> dict[str, float]:
    return {
        "p50_ms": analytics.percentile(latencies_ms, 50),
        "p95_ms": analytics.percentile(latencies_ms, 95),
        "p99_ms": analytics.percentile(latencies_ms, 99),
        "max_ms": max(latencies_ms) if latencies_ms else 0.0,
        "mean_ms": analytics.mean(latencies_ms),
    }


def benchmark_service(service: ScanService, round_id: str,
                      codes: list[str], total: int = 1000,
                      workers: int = 8) -> dict[str, Any]:
    """In-process concurrent scan benchmark (no socket stack)."""
    latencies: list[float] = []
    errors = 0
    lock = threading.Lock()
    payloads = [{"round_id": round_id, "cup_code": c} for c in codes]

    def one(i: int) -> None:
        nonlocal errors
        req = payloads[i % len(payloads)]
        t0 = time.perf_counter()
        result = service.scan(req)
        dt = (time.perf_counter() - t0) * 1000.0
        with lock:
            latencies.append(dt)
            if not result.get("ok"):
                errors += 1

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        list(pool.map(one, range(total)))
    elapsed = time.perf_counter() - t0
    stats = _percentiles(latencies)
    return {
        "mode": "in-process", "total": total, "workers": workers,
        "elapsed_s": elapsed, "rps": total / elapsed if elapsed else 0.0,
        "errors": errors, **stats,
        "rps_target": analytics.SCAN_RPS_TARGET,
        "p95_budget_ms": analytics.REVEAL_P95_BUDGET_MS,
        "pass": (total / elapsed >= analytics.SCAN_RPS_TARGET
                 and stats["p95_ms"] < analytics.REVEAL_P95_BUDGET_MS
                 and errors == 0),
    }


def http_load_test(httpd: ThreadingHTTPServer, round_id: str,
                   codes: list[str], total: int = 600,
                   concurrency: int = 16, timeout: float = 5.0,
                   path: str = "/api/scan", retries: int = 2) -> dict[str, Any]:
    """Real-socket HTTP load test with one fresh connection per logical scan.

    Transient connection resets under extreme burst are retried (a real QR
    client retries); only requests failing after all attempts count as errors.
    """
    host, port = httpd.server_address[0], httpd.server_address[1]
    latencies: list[float] = []
    errors = 0
    retry_count = 0
    status_counts: dict[int, int] = {}
    error_details: list[str] = []
    lock = threading.Lock()

    def one(i: int) -> None:
        nonlocal errors, retry_count
        code = codes[i % len(codes)]
        body = json.dumps({"round_id": round_id, "cup_code": code}).encode("utf-8")
        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            t0 = time.perf_counter()
            try:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
                conn.request("POST", path, body=body,
                             headers={"Content-Type": "application/json",
                                      "Content-Length": str(len(body))})
                resp = conn.getresponse()
                resp.read()
                status = resp.status
                conn.close()
                dt = (time.perf_counter() - t0) * 1000.0
                with lock:
                    latencies.append(dt)
                    status_counts[status] = status_counts.get(status, 0) + 1
                    if status != 200:
                        errors += 1
                        error_details.append(f"http {status} code={code}")
                return
            except Exception as exc:  # transient socket/reset under burst
                last_exc = exc
                with lock:
                    if attempt < retries:
                        retry_count += 1
                time.sleep(0.01 * (attempt + 1))
        with lock:
            errors += 1
            error_details.append(f"{type(last_exc).__name__}: {last_exc}")

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        list(pool.map(one, range(total)))
    elapsed = time.perf_counter() - t0
    stats = _percentiles(latencies)
    return {
        "mode": "http", "url": f"http://{host}:{port}{path}",
        "total": total, "concurrency": concurrency,
        "elapsed_s": elapsed, "rps": total / elapsed if elapsed else 0.0,
        "errors": errors, "retries": retry_count,
        "error_details": error_details[:5], "status_counts": status_counts, **stats,
        "rps_target": analytics.SCAN_RPS_TARGET,
        "p95_budget_ms": analytics.REVEAL_P95_BUDGET_MS,
        "pass": (total / elapsed >= analytics.SCAN_RPS_TARGET
                 and stats["p95_ms"] < analytics.REVEAL_P95_BUDGET_MS
                 and errors == 0),
    }


def run_scan_benchmark(board: BlindExchange, round_id: str | None = None,
                       total: int = 1200, concurrency: int = 24,
                       serve: bool = True) -> dict[str, Any]:
    """Convenience: start a server, run the HTTP load test, shut it down."""
    if round_id is None:
        round_id = next(rid for rid, r in board.rounds.items()
                        if r.status.value == "unblinded")
    round_obj = board.rounds[round_id]
    codes = list(round_obj.scan_payloads.keys()) or round_obj.cup_codes()
    httpd, service = build_server(board, "127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        result = http_load_test(httpd, round_id, codes, total=total,
                                concurrency=concurrency)
        result["in_process"] = benchmark_service(
            service, round_id, codes, total=min(total, 600), workers=concurrency
        )
        return result
    finally:
        httpd.shutdown()
        httpd.server_close()


def serve_forever(board: BlindExchange, host: str = "127.0.0.1",
                  port: int = 8765) -> None:
    httpd, _ = build_server(board, host, port)
    print(f"盲饮扫码服务已启动: http://{host}:{port}  (Ctrl+C 停止)")
    print("  POST /api/scan  {\"round_id\": ..., \"cup_code\": ...}")
    print("  GET  /unblind/<round_id>  揭盲页")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()
        httpd.server_close()
