"""Independent pure-Python re-evaluation.

This deliberately does not call the C kernel: it re-reads the ticket file and
recomputes the same stratified paired estimator in Python, so it acts as an
independent retest of any shift-level change such as a real bean replacement.
"""
from __future__ import annotations

import math

from .data import MORNING, RECORD_SIZE, unpack_record

SHIFT_NAMES = {MORNING: "morning", 1: "evening"}


def _new_acc() -> dict:
    return {"n": 0, "sum_d": 0.0, "sum_d2": 0.0, "sum_r": 0.0}


def reevaluate(ticket_path: str) -> dict:
    seen: set[int] = set()
    shifts = {MORNING: _new_acc(), 1: _new_acc()}
    judges: dict[int, dict] = {}
    duplicates = 0

    with open(ticket_path, "rb") as fh:
        blob = fh.read()

    for off in range(0, len(blob), RECORD_SIZE):
        ticket_id, judge_id, shift, bean_first, first, second = unpack_record(
            blob, off
        )
        if ticket_id in seen:
            duplicates += 1
            continue
        seen.add(ticket_id)

        raw = first - second
        oriented = raw if bean_first == 0 else -raw
        for acc in (shifts[shift], judges.setdefault(judge_id, _new_acc())):
            acc["n"] += 1
            acc["sum_d"] += oriented
            acc["sum_d2"] += oriented * oriented
            acc["sum_r"] += raw

    def finalize(acc: dict) -> dict:
        n = acc["n"]
        gap = acc["sum_d"] / n if n else 0.0
        seat_bias = acc["sum_r"] / n if n else 0.0
        if n >= 2:
            var = (acc["sum_d2"] - n * gap * gap) / (n - 1)
            se = math.sqrt(max(var, 0.0) / n)
        else:
            se = 0.0
        return {"n": n, "gap": gap, "se": se, "seat_bias": seat_bias}

    shift_rows = []
    overall_parts = []
    for s in (MORNING, 1):
        row = finalize(shifts[s])
        row["shift"] = SHIFT_NAMES[s]
        shift_rows.append(row)
        overall_parts.append(row["gap"])

    judge_rows = [
        dict(finalize(acc), judge_id=jid)
        for jid, acc in sorted(judges.items())
    ]
    return {
        "n_pairs": len(seen),
        "n_duplicates": duplicates,
        "overall": {
            "gap": sum(overall_parts) / len(overall_parts),
            "n": len(seen),
        },
        "shifts": shift_rows,
        "judges": judge_rows,
        "engine": "python-retest",
    }


def compare(baseline: dict, changed: dict, threshold: float = 0.15) -> list[dict]:
    """Flag shifts whose independent retest moved beyond noise."""
    flags = []
    base_by = {row["shift"]: row for row in baseline["shifts"]}
    for row in changed["shifts"]:
        before = base_by[row["shift"]]
        delta = row["gap"] - before["gap"]
        noise = math.sqrt(row["se"] ** 2 + before["se"] ** 2)
        flags.append(
            {
                "shift": row["shift"],
                "gap_before": before["gap"],
                "gap_after": row["gap"],
                "delta": delta,
                "noise_se": noise,
                "affected": abs(delta) > max(threshold, 3.0 * noise),
            }
        )
    return flags
