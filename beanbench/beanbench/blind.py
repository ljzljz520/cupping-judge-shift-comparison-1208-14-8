"""Convenience facade for the store blind-exchange workflow.

The canonical implementation lives in :mod:`beanbench.exchange` and
:mod:`beanbench.analytics`; this module re-exports the public surface so
callers can use either ``beanbench.exchange`` or ``beanbench.blind``.
"""
from __future__ import annotations

from . import analytics, exchange, exchange_demo, exchange_report, scanserver
from .analytics import (
    CALIBRATED_SKILL,
    DEFAULT_SKILL,
    REPLAY_TOLERANCE,
    SCAN_RPS_TARGET,
    REVEAL_P95_BUDGET_MS,
    TIER_EXPERT,
    TIER_JUNIOR,
    TIER_REGULAR,
    TIERS,
    GapDecomposition,
    balanced_flags,
    build_panelists,
    common_reference_weights,
    decompose_gap,
    group_uncertainty,
    percentile,
    preference_by_groups,
    preference_rate_gap,
    standardize,
    t_critical_95,
    tier_recognition,
    wilson_interval,
)
from .exchange import (
    DEFAULT_N_PAIRS,
    STORE_A,
    STORE_B,
    AnswerSheet,
    BlindExchange,
    Bottle,
    CodeReissue,
    CupSeal,
    ExchangeError,
    GateClosed,
    Panelist,
    Pair,
    Recipe,
    RepublishBlocked,
    Round,
    RoundStatus,
    SealedRegistry,
    Store,
    UnknownCupCode,
)
from .exchange_demo import DEMO_SEED, DemoResult, build_full_board, build_ready_scan_board, main as demo_main
from .exchange_report import render_round_report_text, render_unblinding_html, build_round_report
from .scanserver import ScanService, build_server, http_load_test, benchmark_service, run_scan_benchmark

__all__ = [
    "analytics", "exchange", "exchange_demo", "exchange_report", "scanserver",
    "CALIBRATED_SKILL", "DEFAULT_SKILL", "REPLAY_TOLERANCE", "SCAN_RPS_TARGET",
    "REVEAL_P95_BUDGET_MS", "TIER_EXPERT", "TIER_JUNIOR", "TIER_REGULAR", "TIERS",
    "GapDecomposition", "balanced_flags", "build_panelists",
    "common_reference_weights", "decompose_gap", "group_uncertainty", "percentile",
    "preference_by_groups", "preference_rate_gap", "standardize", "t_critical_95",
    "tier_recognition", "wilson_interval",
    "DEFAULT_N_PAIRS", "STORE_A", "STORE_B", "AnswerSheet", "BlindExchange",
    "Bottle", "CodeReissue", "CupSeal", "ExchangeError", "GateClosed", "Panelist",
    "Pair", "Recipe", "RepublishBlocked", "Round", "RoundStatus", "SealedRegistry",
    "Store", "UnknownCupCode",
    "DEMO_SEED", "DemoResult", "build_full_board", "build_ready_scan_board", "demo_main",
    "render_round_report_text", "render_unblinding_html", "build_round_report",
    "ScanService", "build_server", "http_load_test", "benchmark_service",
    "run_scan_benchmark",
]
