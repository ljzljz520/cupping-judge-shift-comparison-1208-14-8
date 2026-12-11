"""Synthetic paired blind-cup data with a sealed ground truth.

Two shifts run the same panel protocol but do not share a taste baseline:
the morning shift favours bolder cups, the two shifts have very different
headcounts, and every judge may carry a personal first-cup seat bias.

A ticket describes one judge's blind evaluation of a pair in which beans A
and B occupy the first and second cup. "Bean" here means which bean is in the
first cup; acceptance swaps the seating arrangement without touching flavour.
"""
from __future__ import annotations

import os
import random
import struct
from dataclasses import dataclass

# Packed layout shared with clib/estimator.c.
# GCC packs the inner doubles at 4-byte alignment, giving a 28-byte record:
# uint32 + int32 + 4 bytes + double@offset12 + double@offset20.
RECORD = struct.Struct("<IiBBbb")
DOUBLE = struct.Struct("<d")
RECORD_SIZE = 12 + 2 * DOUBLE.size  # 28 bytes, doubles at offsets 12 and 20
assert RECORD_SIZE == 28, RECORD_SIZE


def pack_record(ticket_id: int, judge_id: int, shift: int, bean_first: int,
                score_first: float, score_second: float) -> bytes:
    head = RECORD.pack(ticket_id, judge_id, shift, bean_first, 0, 0)
    return head + DOUBLE.pack(score_first) + DOUBLE.pack(score_second)


def unpack_record(buf: bytes, off: int) -> tuple:
    ticket_id, judge_id, shift, bean_first, _p1, _p2 = RECORD.unpack_from(buf, off)
    first = DOUBLE.unpack_from(buf, off + 12)[0]
    second = DOUBLE.unpack_from(buf, off + 20)[0]
    return ticket_id, judge_id, shift, bean_first, first, second

MORNING = 0
EVENING = 1

# Sealed generating parameters (the "paper ballot" truth).
MORNING_BASELINE = 74.0
EVENING_BASELINE = 69.0
BEAN_B_EFFECT = 1.2            # B is bolder: positive A-minus-B gap means A leads
MORNING_BOLD_BOOST = 0.9       # morning shift rewards the bolder bean extra
EVENING_BOLD_BOOST = -0.4      # evening shift leans the other way
JUDGE_BIAS_SD = 0.8
SEAT_BIAS_RANGE = 0.6          # uniform +/- this value in the first cup
NOISE_SD = 1.5


@dataclass(frozen=True)
class Scenario:
    name: str
    n_pairs: int
    morning_judges: int
    evening_judges: int
    swap_seats: bool
    evening_strong_bean: bool   # the evening cup truly changes to a strong bean
    dup_fraction: float
    seed: int


# The bundled dataset: 1.2M pairs, morning panel ~6x larger than evening.
DEFAULT_SCENARIO = Scenario(
    name="sealed",
    n_pairs=1_200_000,
    morning_judges=240,
    evening_judges=40,
    swap_seats=False,
    evening_strong_bean=False,
    dup_fraction=0.0,
    seed=20261211,
)

# True evening-shift uplift when the evening bean is genuinely replaced.
STRONG_BEAN_UPLIFT = 2.5


def _make_panel(rng: random.Random, n_judges: int, shift: int) -> list[dict]:
    panel = []
    for j in range(n_judges):
        panel.append(
            {
                "judge_id": shift * 1000 + j,
                "shift": shift,
                "judge_bias": rng.gauss(0.0, JUDGE_BIAS_SD),
                "seat_bias": rng.uniform(-SEAT_BIAS_RANGE, SEAT_BIAS_RANGE),
            }
        )
    return panel


def _shift_truth(shift: int, evening_strong: bool) -> dict:
    """Population-level A-minus-B gap implied by the sealed parameters."""
    if shift == MORNING:
        # B gets the boldness bonus, so A-minus-B moves the other way.
        gap = -BEAN_B_EFFECT - MORNING_BOLD_BOOST
    else:
        gap = -BEAN_B_EFFECT - EVENING_BOLD_BOOST
        if evening_strong:
            # The evening B cup is replaced by a genuinely stronger bean:
            # B rises by the uplift, so A-minus-B falls by the same amount.
            gap -= STRONG_BEAN_UPLIFT
    return {"shift": shift, "gap": gap, "affected": evening_strong and shift == EVENING}


def sealed_truth(evening_strong: bool = False) -> dict:
    shifts = [_shift_truth(s, evening_strong) for s in (MORNING, EVENING)]
    return {
        "shifts": shifts,
        # Equal shift weights mirror the stratified estimator.
        "overall_gap": sum(s["gap"] for s in shifts) / len(shifts),
        "strong_bean_uplift": STRONG_BEAN_UPLIFT if evening_strong else 0.0,
    }


def generate(scenario: Scenario) -> tuple[bytes, dict]:
    """Return (packed ticket bytes, truth dictionary)."""
    rng = random.Random(scenario.seed)
    panel = _make_panel(rng, scenario.morning_judges, MORNING)
    panel += _make_panel(rng, scenario.evening_judges, EVENING)
    weights = [1.0] * len(panel)

    baseline = {MORNING: MORNING_BASELINE, EVENING: EVENING_BASELINE}
    bold_boost = {MORNING: MORNING_BOLD_BOOST, EVENING: EVENING_BOLD_BOOST}

    buf = bytearray()
    ticket_id = 0
    # Balanced seating inside every shift: half A-first, half B-first.
    seat_counter = {MORNING: 0, EVENING: 0}
    for _ in range(scenario.n_pairs):
        judge = rng.choices(panel, weights=weights, k=1)[0]
        shift = judge["shift"]
        bean_first = seat_counter[shift] & 1
        if scenario.swap_seats:
            bean_first ^= 1
        seat_counter[shift] += 1

        a_quality = 0.0
        b_quality = BEAN_B_EFFECT + bold_boost[shift]
        if shift == EVENING and scenario.evening_strong_bean:
            b_quality += STRONG_BEAN_UPLIFT

        noise_first = rng.gauss(0.0, NOISE_SD)
        noise_second = rng.gauss(0.0, NOISE_SD)
        if bean_first == 0:  # A in first cup
            score_first = baseline[shift] + judge["judge_bias"] + judge["seat_bias"] + a_quality + noise_first
            score_second = baseline[shift] + judge["judge_bias"] - judge["seat_bias"] + b_quality + noise_second
        else:                # B in first cup
            score_first = baseline[shift] + judge["judge_bias"] + judge["seat_bias"] + b_quality + noise_first
            score_second = baseline[shift] + judge["judge_bias"] - judge["seat_bias"] + a_quality + noise_second

        score_first = round(score_first, 2)
        score_second = round(score_second, 2)
        buf += pack_record(
            ticket_id, judge["judge_id"], shift, bean_first,
            score_first, score_second,
        )
        ticket_id += 1

    # Resubmissions: exact copies of original tickets, keeping their ids.
    n_dup = int(scenario.n_pairs * scenario.dup_fraction)
    dup_src = bytes(buf)
    for _ in range(n_dup):
        pick = rng.randrange(scenario.n_pairs) * RECORD_SIZE
        buf += dup_src[pick:pick + RECORD_SIZE]

    truth = sealed_truth(scenario.evening_strong_bean)
    truth.update(
        {
            "scenario": scenario.name,
            "n_pairs": scenario.n_pairs,
            "n_duplicates": n_dup,
            "n_written": scenario.n_pairs + n_dup,
        }
    )
    return bytes(buf), truth


def write_dataset(path: str, scenario: Scenario) -> dict:
    data, truth = generate(scenario)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(data)
    sidecar = path + ".truth"
    with open(sidecar, "w", encoding="utf-8") as fh:
        fh.write(f"overall_gap={truth['overall_gap']:.6f}\n")
        fh.write(f"strong_bean_uplift={truth['strong_bean_uplift']:.6f}\n")
        for s in truth["shifts"]:
            name = "morning" if s["shift"] == MORNING else "evening"
            fh.write(f"shift_{name}_gap={s['gap']:.6f}\n")
            fh.write(f"shift_{name}_affected={int(s['affected'])}\n")
    return truth


def read_truth_sidecar(path: str) -> dict | None:
    """Parse the truth sidecar written next to a ticket file."""
    sidecar = path + ".truth"
    if not os.path.exists(sidecar):
        return None
    kv = {}
    with open(sidecar, encoding="utf-8") as fh:
        for line in fh:
            key, _, value = line.strip().partition("=")
            kv[key] = value
    shifts = []
    for shift_id, name in ((MORNING, "morning"), (EVENING, "evening")):
        if f"shift_{name}_gap" not in kv:
            return None
        shifts.append(
            {
                "shift": shift_id,
                "gap": float(kv[f"shift_{name}_gap"]),
                "affected": bool(int(kv.get(f"shift_{name}_affected", "0"))),
            }
        )
    return {
        "overall_gap": float(kv["overall_gap"]),
        "strong_bean_uplift": float(kv.get("strong_bean_uplift", "0")),
        "shifts": shifts,
    }


if __name__ == "__main__":  # quick smoke check
    small = Scenario("smoke", 2000, 12, 4, False, False, 0.1, 1)
    blob, tr = generate(small)
    print(len(blob) // RECORD_SIZE, "records,", tr)
