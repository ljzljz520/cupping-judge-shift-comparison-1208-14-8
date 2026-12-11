"""Bean bench: layered paired blind-cup comparison desk and the store
mutual blind-tasting exchange workflow (sealed codes, dual-side unblinding
gate, composition standardization, code-reissue rounds and scan service)."""

from . import analytics, data, exchange, exchange_demo, exchange_report, kernel, retest, report, scanserver
from .analytics import (
    CALIBRATED_SKILL,
    DEFAULT_SKILL,
    REPLAY_TOLERANCE,
    SCAN_RPS_TARGET,
    REVEAL_P95_BUDGET_MS,
    TIERS,
    decompose_gap,
    group_uncertainty,
    standardize,
    wilson_interval,
)
from .exchange import (
    DEFAULT_N_PAIRS,
    STORE_A,
    STORE_B,
    REVEALED_STATUSES,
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
from .exchange_report import build_round_report, render_round_report_text, render_unblinding_html
from .exchange_demo import (
    DEMO_SEED,
    DemoResult,
    build_calibrated_study,
    build_full_board,
    build_mapping_round,
    build_ready_scan_board,
    build_reissue_story,
    build_replay_study,
    replay_gap_for_seed,
)
from .scanserver import (
    ScanHTTPServer,
    ScanService,
    benchmark_service,
    build_server,
    http_load_test,
    run_scan_benchmark,
    serve_forever,
)

__all__ = [
    # submodules
    "data", "kernel", "retest", "report",
    "analytics", "exchange", "exchange_report", "exchange_demo", "scanserver",
    "blind", "server", "workflow",
    # analytics
    "CALIBRATED_SKILL", "DEFAULT_SKILL", "REPLAY_TOLERANCE", "SCAN_RPS_TARGET",
    "REVEAL_P95_BUDGET_MS", "TIERS", "decompose_gap", "group_uncertainty",
    "standardize", "wilson_interval",
    # exchange domain
    "DEFAULT_N_PAIRS", "STORE_A", "STORE_B", "REVEALED_STATUSES", "AnswerSheet",
    "BlindExchange", "Bottle", "CodeReissue", "CupSeal", "ExchangeError",
    "GateClosed", "Panelist", "Pair", "Recipe", "RepublishBlocked", "Round",
    "RoundStatus", "SealedRegistry", "Store", "UnknownCupCode",
    # reports / demo scenarios
    "build_round_report", "render_round_report_text", "render_unblinding_html",
    "DEMO_SEED", "DemoResult", "build_full_board", "build_ready_scan_board",
    "build_mapping_round", "build_replay_study", "build_calibrated_study",
    "build_reissue_story", "replay_gap_for_seed",
    # scan service
    "ScanHTTPServer", "ScanService", "build_server", "benchmark_service",
    "http_load_test", "run_scan_benchmark", "serve_forever",
]
