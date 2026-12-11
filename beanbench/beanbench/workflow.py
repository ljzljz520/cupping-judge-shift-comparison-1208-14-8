"""Workflow-oriented alias for the store mutual blind-exchange feature.

Prefer :mod:`beanbench.exchange` / :mod:`beanbench.analytics`; this module
collects the complete public workflow surface (board, stats, report renderers,
demo scenarios and scan server) under one import path.
"""
from .blind import *  # noqa: F401,F403
from .exchange_demo import (
    build_calibrated_study,
    build_mapping_round,
    build_reissue_story,
    build_replay_study,
    replay_gap_for_seed,
)

__all__ = [
    "build_calibrated_study",
    "build_mapping_round",
    "build_reissue_story",
    "build_replay_study",
    "replay_gap_for_seed",
]
