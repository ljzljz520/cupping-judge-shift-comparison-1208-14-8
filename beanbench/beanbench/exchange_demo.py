"""End-to-end narrative acceptance for the store blind-exchange workflow.

Run via ``python3 -I run.py exchange-demo`` or call :func:`run_full_demo`.
Every clause of the task spec becomes an explicit PASS/FAIL check so the same
module doubles as the executable acceptance suite.
"""
from __future__ import annotations

import copy
import time
from dataclasses import dataclass, field
from typing import Any

from . import analytics, scanserver
from .exchange import (
    DEFAULT_N_PAIRS,
    STORE_A,
    STORE_B,
    BlindExchange,
    GateClosed,
    RepublishBlocked,
)
from .exchange_report import render_round_report_text

DEMO_SEED = 20261211
CALIBRATED_UPLIFT = 0.10
NEW_RECIPE_ID = "RECIPE-FUSION-V2"
NEW_RECIPE_NAME = "门店迭代配方 V2"
NEW_BATCH_ID = "BATCH-V2-CHANGED-20261211"
OLD_RECIPE_ID = "RECIPE-HOUSE-V1"
OLD_RECIPE_NAME = "门店原配方 V1"
OLD_BATCH_ID = "BATCH-V1-ORIGINAL"


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": bool(self.ok), "detail": self.detail}


@dataclass
class DemoResult:
    board: BlindExchange
    checks: list[Check] = field(default_factory=list)
    reports: dict[str, dict[str, Any]] = field(default_factory=dict)
    texts: dict[str, str] = field(default_factory=dict)
    perf: dict[str, Any] | None = None
    elapsed_s: float = 0.0

    def all_passed(self) -> bool:
        return all(c.ok for c in self.checks)

    def passed_count(self) -> int:
        return sum(1 for c in self.checks if c.ok)

    def render_checks(self) -> str:
        width = max((len(c.name) for c in self.checks), default=20)
        lines = []
        for c in self.checks:
            lines.append(f"[{'PASS' if c.ok else 'FAIL'}] {c.name.ljust(width)}  {c.detail}")
        lines.append(f"\n{self.passed_count()}/{len(self.checks)} 项通过")
        return "\n".join(lines)


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

def _cups_view(board: BlindExchange, round_id: str) -> list[dict[str, Any]]:
    """Cup dicts for the simulators, including the paired alternative recipe."""
    rnd = board.rounds[round_id]
    cups: list[dict[str, Any]] = []
    for pair in rnd.pairs.values():
        ba = rnd.bottles[pair.bottle_a_id]
        bb = rnd.bottles[pair.bottle_b_id]
        cups.append({
            "cup_code": ba.cup_code, "bottle_id": ba.bottle_id,
            "pair_id": pair.pair_id, "role": "A",
            "recipe_id": ba.recipe_id, "batch_id": ba.batch_id,
            "alt_recipe_id": bb.recipe_id,
        })
        cups.append({
            "cup_code": bb.cup_code, "bottle_id": bb.bottle_id,
            "pair_id": pair.pair_id, "role": "B",
            "recipe_id": bb.recipe_id, "batch_id": bb.batch_id,
            "alt_recipe_id": ba.recipe_id,
        })
    return cups


def _register_panel(board: BlindExchange, side: str, panel: list[dict[str, str]],
                     skills: dict[str, float] | None = None) -> None:
    for p in panel:
        board.add_panelist(
            side, p["judge_id"], p["tier"], p.get("cohort"),
            calibrated_skill=(skills or {}).get(p["tier"]),
        )


def _submit_recognition(board: BlindExchange, round_id: str, side: str,
                        counts: dict[str, int], seed: int,
                        skills: dict[str, float] | None = None,
                        uplift: dict[str, float] | None = None,
                        cohort_size: int = 0) -> list[dict[str, Any]]:
    panel = analytics.build_panelists(
        side, counts, seed=seed, cohort_size=cohort_size,
        cohort_prefix=f"{round_id}-{side}",
    )
    _register_panel(board, side, panel, skills)
    cups = _cups_view(board, round_id)
    specs = analytics.recognition_answer_specs(
        cups, panel, seed=seed + 7,
        skill_by_tier=skills or analytics.DEFAULT_SKILL,
        uplift_by_tier=uplift,
    )
    board.submit_answers(round_id, side, specs)
    return panel


# ---------------------------------------------------------------------------
# 1) 24-pair shuffled delivery + exact bottle mapping + composition confound
# ---------------------------------------------------------------------------

def build_mapping_round(board: BlindExchange, seed: int = DEMO_SEED,
                       check_sink: list[Check] | None = None) -> dict[str, Any]:
    checks = check_sink if check_sink is not None else []
    rid = "r24"
    rnd = board.create_round(
        rid, n_pairs=DEFAULT_N_PAIRS, seed=seed,
        shuffle_delivery_seed=seed + 1,
        meta={"story": "24对样瓶交付顺序打乱后开盲"},
    )

    natural_order = [
        bid for pid in rnd.pair_delivery_order
        for bid in (rnd.pairs[pid].bottle_a_id, rnd.pairs[pid].bottle_b_id)
    ]
    shuffled = list(rnd.delivery_order)
    checks.append(Check(
        "24对样瓶建账（48个实体瓶）",
        len(rnd.pairs) == 24 and len(rnd.bottles) == 48,
        f"pairs={len(rnd.pairs)} bottles={len(rnd.bottles)}",
    ))
    checks.append(Check(
        "打乱交付顺序仍是同一批实体瓶（置换不变）",
        sorted(shuffled) == sorted(natural_order) and len(set(shuffled)) == 48,
        f"交付序列长度={len(shuffled)}",
    ))
    checks.append(Check(
        "交付顺序确实被打乱",
        shuffled != natural_order and rnd.pair_delivery_order != [f"P{i:02d}" for i in range(24)],
        f"前6个交付瓶={shuffled[:6]}",
    ))

    # Store A: senior-heavy panel; Store B: junior-heavy panel.  Both share the
    # same within-tier recognition skill (the confound is composition only).
    panel_a = _submit_recognition(
        board, rid, STORE_A,
        {analytics.TIER_JUNIOR: 4, analytics.TIER_REGULAR: 8, analytics.TIER_EXPERT: 16},
        seed=seed + 10,
    )
    panel_b = _submit_recognition(
        board, rid, STORE_B,
        {analytics.TIER_JUNIOR: 16, analytics.TIER_REGULAR: 8, analytics.TIER_EXPERT: 4},
        seed=seed + 20,
    )

    expected_map = {
        a.sheet_id: a.bottle_id for a in rnd.answers
    }
    # The board resolved every sheet from the sealed (round, code) map; verify
    # against the physical bottle attached to each code, independent of order.
    mapping_ok = True
    bad: list[str] = []
    for sheet in rnd.answers:
        physical = rnd.bottle_by_code(sheet.cup_code)
        if physical is None or physical.bottle_id != sheet.bottle_id:
            mapping_ok = False
            bad.append(sheet.sheet_id)
    checks.append(Check(
        "每份答卷精准归回对应实体瓶（打乱顺序后）",
        mapping_ok and not bad and len(rnd.answers) == len(panel_a) * 48 + len(panel_b) * 48,
        f"答卷={len(rnd.answers)} 错配={len(bad)}",
    ))

    # Gate: only Store A has handed in -> reveal must stay closed.
    board.complete_side(rid, STORE_A)
    locked = board.unblind(rid)
    gate_locked_ok = (not locked.get("ok", True)) and locked.get("status") == "locked" \
        and STORE_B in locked.get("missing_sides", [])
    scan_blocked = False
    try:
        some_code = rnd.cup_codes()[0]
        board.scan_cup(rid, some_code)
    except GateClosed as exc:
        scan_blocked = rid == exc.round_id and STORE_B in exc.missing_sides
    checks.append(Check(
        "一边未交齐时揭盲保持关闭且扫码拿不到原配方",
        gate_locked_ok and scan_blocked,
        f"missing={locked.get('missing_sides')}",
    ))

    board.complete_side(rid, STORE_B)
    report = board.unblind(rid)
    checks.append(Check("双端交齐后成功揭盲", report.get("status") == "unblinded",
                        f"status={report.get('status')}"))

    reveal_ok = True
    reveal_bad = 0
    for seal in board.registry.for_round(rid):
        payload = board.scan_cup(rid, seal.cup_code)
        if (payload["recipe_id"] != seal.recipe_id or payload["batch_id"] != seal.batch_id
                or payload["bottle_id"] != seal.bottle_id):
            reveal_ok = False
            reveal_bad += 1
    checks.append(Check("扫码返回的原配方/批次与密封台账完全一致",
                        reveal_ok and reveal_bad == 0, f"校验码数={len(rnd.cup_codes())}"))

    dec = report["decomposition"]
    raw_gap = dec["raw_gap"]
    checks.append(Check(
        "原始辨认率差体现构成混杂（甲店资历偏重，原始偏高）",
        raw_gap > 0.05 and dec["composition_effect"] > 0.05,
        f"原始差={raw_gap * 100:+.2f}pp 构成效应={dec['composition_effect'] * 100:+.2f}pp",
    ))
    std_gap = abs(report["standardized_gap_equal_composition"])
    checks.append(Check(
        "统一资历构成后两店差值 ≤ 2 个百分点（构成差异被剥离）",
        std_gap <= analytics.REPLAY_TOLERANCE and abs(dec["skill_effect"]) <= analytics.REPLAY_TOLERANCE,
        f"标准化差={report['standardized_gap_equal_composition'] * 100:+.2f}pp "
        f"技能效应={dec['skill_effect'] * 100:+.2f}pp",
    ))
    checks.append(Check(
        "揭盲页把偏高来源判定为品评员构成",
        dec["source"] == "composition",
        f"source={dec['source']}（{dec['source_cn']}）",
    ))
    return {"round_id": rid, "report": report, "context": {
        "natural_order": natural_order, "shuffled": shuffled,
        "n_panel_a": len(panel_a), "n_panel_b": len(panel_b),
    }}


# ---------------------------------------------------------------------------
# 2) Same blind cups + identical seniority composition replay, equal skill
# ---------------------------------------------------------------------------

def build_replay_study(board: BlindExchange, seed: int = DEMO_SEED,
                       check_sink: list[Check] | None = None,
                       counts: dict[str, int] | None = None) -> dict[str, Any]:
    checks = check_sink if check_sink is not None else []
    rid = "r-replay"
    counts = counts or {analytics.TIER_JUNIOR: 8, analytics.TIER_REGULAR: 8,
                         analytics.TIER_EXPERT: 8}
    src = board.rounds["r24"] if "r24" in board.rounds else None
    pair_recipes = None
    if src is not None:
        pair_recipes = []
        for pid in sorted(src.pairs):
            p = src.pairs[pid]
            ba, bb = src.bottles[p.bottle_a_id], src.bottles[p.bottle_b_id]
            pair_recipes.append((ba.recipe_id, ba.recipe_name, ba.batch_id,
                                 bb.recipe_id, bb.recipe_name, bb.batch_id))
    board.create_round(
        rid, n_pairs=DEFAULT_N_PAIRS, pair_recipes=pair_recipes, seed=seed + 100,
        shuffle_delivery_seed=seed + 101,
        reference_composition={t: 1 / 3 for t in analytics.TIERS},
        meta={"replay_of": "r24", "design": "同一套盲杯 + 相同资历构成"},
    )
    _submit_recognition(board, rid, STORE_A, counts, seed=seed + 110,
                        skills=analytics.DEFAULT_SKILL)
    _submit_recognition(board, rid, STORE_B, counts, seed=seed + 120,
                        skills=analytics.DEFAULT_SKILL)
    board.complete_side(rid, STORE_A)
    board.complete_side(rid, STORE_B)
    report = board.unblind(rid)
    gap = report["standardized_gap_equal_composition"]
    dec = report["decomposition"]
    checks.append(Check(
        "同杯同构成重放：水平相当组差值 ≤ 2 个百分点",
        abs(gap) <= analytics.REPLAY_TOLERANCE,
        f"标准化差值={gap * 100:+.3f}pp（阈值 2.00pp）",
    ))
    checks.append(Check(
        "重放分解中技能效应≈0且来源判为水平相当",
        abs(dec["skill_effect"]) <= analytics.REPLAY_TOLERANCE
        and dec["source"] == "equal",
        f"skill={dec['skill_effect'] * 100:+.3f}pp source={dec['source']}",
    ))
    return {"round_id": rid, "report": report, "gap": gap}


def replay_gap_for_seed(seed: int, counts: dict[str, int] | None = None) -> float:
    """Standalone helper used by robustness tests: fresh board, one replay."""
    board = BlindExchange()
    result = build_replay_study(board, seed=seed, check_sink=[], counts=counts)
    return result["gap"]


# ---------------------------------------------------------------------------
# 3) Calibrated skilled groups: preserve the real uplift and name its source
# ---------------------------------------------------------------------------

def build_calibrated_study(board: BlindExchange, seed: int = DEMO_SEED,
                           uplift: float = CALIBRATED_UPLIFT,
                           check_sink: list[Check] | None = None) -> dict[str, Any]:
    checks = check_sink if check_sink is not None else []
    rid = "r-calibrated"
    counts = {analytics.TIER_JUNIOR: 6, analytics.TIER_REGULAR: 10,
              analytics.TIER_EXPERT: 12}
    board.create_round(
        rid, n_pairs=DEFAULT_N_PAIRS, seed=seed + 200,
        shuffle_delivery_seed=seed + 201,
        reference_composition={t: 1 / 3 for t in analytics.TIERS},
        meta={"design": "已标定熟练组", "calibrated_uplift": uplift},
    )
    # Both sides use the calibrated skill anchors; only Store A carries the
    # genuine within-tier uplift (a real, calibrated superiority).
    _submit_recognition(board, rid, STORE_A, counts, seed=seed + 210,
                        skills=analytics.CALIBRATED_SKILL,
                        uplift={t: uplift for t in analytics.TIERS})
    _submit_recognition(board, rid, STORE_B, counts, seed=seed + 220,
                        skills=analytics.CALIBRATED_SKILL)
    board.complete_side(rid, STORE_A)
    board.complete_side(rid, STORE_B)
    report = board.unblind(rid)
    dec = report["decomposition"]
    recovered = dec["skill_effect"]
    checks.append(Check(
        f"标定熟练组：真实辨认率提升 {uplift * 100:.0f}pp 被保留（误差<2pp）",
        abs(recovered - uplift) < analytics.REPLAY_TOLERANCE,
        f"恢复技能效应={recovered * 100:+.2f}pp 预期={uplift * 100:+.2f}pp "
        f"误差={abs(recovered - uplift) * 100:.2f}pp",
    ))
    std_gap = report["standardized_gap_equal_composition"]
    checks.append(Check(
        "标准化没有把真实提升平均掉（同构成差仍≈提升）",
        abs(std_gap - uplift) < analytics.REPLAY_TOLERANCE,
        f"标准化差={std_gap * 100:+.2f}pp",
    ))
    top_tier = max(dec["per_tier"], key=lambda r: abs(r["skill_contribution"]))
    checks.append(Check(
        "提升来源被指明到具体资历层/组内技能",
        dec["source"] == "skill" and top_tier["skill_contribution"] > 0,
        f"source={dec['source']}；主要贡献层={top_tier['tier_cn']} "
        f"({top_tier['skill_contribution'] * 100:+.2f}pp)",
    ))
    return {"round_id": rid, "report": report, "recovered_uplift": recovered,
            "top_tier": top_tier["tier"]}


# ---------------------------------------------------------------------------
# 4) Code reissue + batch change + frozen old state + independent groups
#    preference + gate + independent real-bottle republish
# ---------------------------------------------------------------------------

def _reissue_panel(side: str, seed: int, cohorts_per_side: int = 3,
                   judges_per_cohort: int = 6) -> list[dict[str, str]]:
    import random as _random
    rng = _random.Random(seed)
    panel: list[dict[str, str]] = []
    seq = 0
    tier_cycle = [analytics.TIER_JUNIOR, analytics.TIER_REGULAR, analytics.TIER_EXPERT]
    for g in range(cohorts_per_side):
        cohort = f"R2-{side}-G{g + 1:02d}"
        for m in range(judges_per_cohort):
            seq += 1
            panel.append({
                "judge_id": f"{side}-r2-j{seq:03d}",
                "side": side,
                "tier": tier_cycle[(g + m) % len(tier_cycle)],
                "cohort": cohort,
                "roster_seed": rng.randrange(1 << 30),
            })
    return panel


def _submit_reissue_answers(board: BlindExchange, rid: str, side: str,
                            panel: list[dict[str, str]], seed: int) -> None:
    cups = _cups_view(board, rid)
    guess_specs = analytics.recognition_answer_specs(
        cups, panel, seed=seed + 300, skill_by_tier=analytics.CALIBRATED_SKILL,
    )
    score_specs = analytics.preference_score_specs(
        cups, panel, seed=seed + 400,
        base_new=77.0, base_old=70.0, noise_sd=4.0, group_sd=1.6,
        changed_role="A",
    )
    guess_by_key = {(s["judge_id"], s["cup_code"]): s for s in guess_specs}
    merged = []
    for sc in score_specs:
        g = guess_by_key[(sc["judge_id"], sc["cup_code"])]
        merged.append({
            "sheet_id": f"R2-{sc['judge_id']}-{sc['cup_code']}",
            "judge_id": sc["judge_id"],
            "cup_code": sc["cup_code"],
            "guess": g["guess"],
            "tier": sc["tier"],
            "cohort": sc["cohort"],
            "score": sc["score"],
            "side": side,
        })
    board.submit_answers(rid, side, merged)


def build_reissue_story(board: BlindExchange, seed: int = DEMO_SEED,
                        check_sink: list[Check] | None = None) -> dict[str, Any]:
    checks = check_sink if check_sink is not None else []

    # --- Old round (round 1): already exchanged and unblinded -------------
    old_rid = "r-old"
    board.create_round(
        old_rid, n_pairs=DEFAULT_N_PAIRS, seed=seed + 300,
        shuffle_delivery_seed=seed + 301,
        pair_recipes=[
            (OLD_RECIPE_ID, OLD_RECIPE_NAME, OLD_BATCH_ID,
             f"CTRL-OLD-{i:02d}", "对照老配方", f"CTRL-BATCH-{i:02d}")
            for i in range(DEFAULT_N_PAIRS)
        ],
        meta={"story": "第一轮交换（瓶码重发前）"},
    )
    _submit_recognition(board, old_rid, STORE_A,
                        {analytics.TIER_JUNIOR: 6, analytics.TIER_REGULAR: 6,
                         analytics.TIER_EXPERT: 6}, seed=seed + 310)
    _submit_recognition(board, old_rid, STORE_B,
                        {analytics.TIER_JUNIOR: 6, analytics.TIER_REGULAR: 6,
                         analytics.TIER_EXPERT: 6}, seed=seed + 320)
    board.complete_side(old_rid, STORE_A)
    board.complete_side(old_rid, STORE_B)
    old_report = board.unblind(old_rid)
    old_code = board.rounds[old_rid].bottles[f"BTL-{old_rid}-P00-A"].cup_code
    old_bottle_id = f"BTL-{old_rid}-P00-A"
    old_snapshot_before = copy.deepcopy(board.get_snapshot(old_rid))
    old_answer_count = len(board.rounds[old_rid].answers)

    # --- New round: same code string reissued on a changed-batch bottle ----
    new_rid = "r-new"
    new_pair_recipes = [
        (NEW_RECIPE_ID, NEW_RECIPE_NAME, NEW_BATCH_ID,
         OLD_RECIPE_ID, OLD_RECIPE_NAME, OLD_BATCH_ID)
        for _ in range(DEFAULT_N_PAIRS)
    ]
    new_round = board.start_reissue_round(
        old_rid,
        [{"parent_bottle_id": old_bottle_id,
          "new_recipe_id": NEW_RECIPE_ID, "new_recipe_name": NEW_RECIPE_NAME,
          "new_batch_id": NEW_BATCH_ID}],
        new_round_id=new_rid, n_pairs=DEFAULT_N_PAIRS, seed=seed + 400,
        pair_recipes=new_pair_recipes,
        reference_composition={t: 1 / 3 for t in analytics.TIERS},
    )
    new_bottle_id = f"BTL-{new_rid}-P00-A"
    reissue = new_round.reissues[0]
    checks.append(Check(
        "瓶码重发：同一杯码在新一轮绑定到新实体瓶且批次/配方已换",
        reissue.cup_code == old_code
        and reissue.new_bottle_id == new_bottle_id
        and new_round.bottles[new_bottle_id].bottle_id != old_bottle_id
        and reissue.recipe_changed and reissue.batch_changed,
        f"code={old_code} old={old_bottle_id}({reissue.old_batch_id}) "
        f"new={new_bottle_id}({reissue.new_batch_id})",
    ))

    panel_a = _reissue_panel(STORE_A, seed + 410)
    panel_b = _reissue_panel(STORE_B, seed + 420)
    _register_panel(board, STORE_A, panel_a, analytics.CALIBRATED_SKILL)
    _register_panel(board, STORE_B, panel_b, analytics.CALIBRATED_SKILL)
    _submit_reissue_answers(board, new_rid, STORE_A, panel_a, seed)

    # Gate on the new round: only one end has answered -> no early reveal.
    board.complete_side(new_rid, STORE_A)
    locked = board.unblind(new_rid)
    lock_ok = locked.get("status") == "locked" and STORE_B in locked.get("missing_sides", [])
    scan_new_blocked = False
    try:
        board.scan_cup(new_rid, old_code)
    except GateClosed as exc:
        scan_new_blocked = STORE_B in exc.missing_sides
    # The OLD round stays open for its old submitters and still points at the
    # old bottle/batch even though the code string recurs in the new round.
    old_payload = board.scan_cup(old_rid, old_code)
    old_state_frozen_now = (
        old_payload["bottle_id"] == old_bottle_id
        and old_payload["batch_id"] == OLD_BATCH_ID
        and old_payload["recipe_id"] == OLD_RECIPE_ID
    )
    checks.append(Check(
        "重发轮缺对比的一端未交齐：不能提前揭盲",
        lock_ok and scan_new_blocked,
        f"missing={locked.get('missing_sides')}",
    ))
    checks.append(Check(
        "旧答卷者保留当时状态：旧码仍解析到旧瓶/旧批次",
        old_state_frozen_now,
        f"old scan -> {old_payload['bottle_id']} {old_payload['batch_id']}",
    ))

    # Complete the other end and unblind the new round.
    _submit_reissue_answers(board, new_rid, STORE_B, panel_b, seed + 1)
    board.complete_side(new_rid, STORE_B)
    new_report = board.unblind(new_rid)

    new_payload = board.scan_cup(new_rid, old_code)
    checks.append(Check(
        "揭盲后复发瓶号精准指向新实体瓶与新配方批次",
        new_payload["bottle_id"] == new_bottle_id
        and new_payload["batch_id"] == NEW_BATCH_ID
        and new_payload["recipe_id"] == NEW_RECIPE_ID
        and new_payload["incarnation"] == 2,
        f"new scan -> {new_payload['bottle_id']} {new_payload['batch_id']} "
        f"incarnation={new_payload['incarnation']}",
    ))

    # Old snapshot/answers untouched by the reissue.
    old_snapshot_after = copy.deepcopy(board.get_snapshot(old_rid))
    old_unchanged = (
        old_snapshot_after["answers"] == old_snapshot_before["answers"]
        and old_snapshot_after["scan_payloads"] == old_snapshot_before["scan_payloads"]
        and len(board.rounds[old_rid].answers) == old_answer_count
    )
    checks.append(Check(
        "旧轮答卷与揭盲快照不被瓶码重发改写",
        old_unchanged,
        f"old_answers={len(board.rounds[old_rid].answers)}",
    ))

    pref = new_report.get("preference")
    groups = pref["groups"] if pref else []
    checks.append(Check(
        "新一轮按独立参与组给出偏好差与95%不确定度",
        pref is not None and pref["rate_gap"]["n_groups"] == 6
        and len(pref["rate_gap"]["ci95"]) == 2
        and pref["n_contrasts"] > 0,
        f"groups={len(groups)} rate_gap={pref['rate_gap']['preference_diff']:+.3f} "
        f"CI=[{pref['rate_gap']['ci95'][0]:+.3f},{pref['rate_gap']['ci95'][1]:+.3f}]"
        if pref else "no preference",
    ))

    # Scope isolation: the new-round conclusion uses new-round sheets only;
    # the recurring code must not pool old ballots and narrow the CI.
    new_sheets = board.rounds[new_rid].answers
    reused_new = [a for a in new_sheets if a.cup_code == old_code]
    reused_old = [a for a in board.rounds[old_rid].answers if a.cup_code == old_code]
    pooled_naive = reused_new + reused_old
    scoped_ok = (
        all(a.round_id == new_rid for a in new_sheets)
        and new_report["mapping"]["answer_count"] == len(new_sheets)
        and len(pooled_naive) > len(reused_new)
        and pref["rate_gap"]["n_groups"] == 6
    )
    checks.append(Check(
        "复发瓶号不跨轮并池（结论仅来自新一轮独立组，不缩窄）",
        scoped_ok,
        f"新轮同码答卷={len(reused_new)} 旧轮同码={len(reused_old)} "
        f"朴素并池={len(pooled_naive)}（官方未并池）",
    ))

    # Republish gate: no independent verification yet -> blocked.
    decision_before = board.republish_decision(new_rid)
    checks.append(Check(
        "独立真瓶验证前禁止重新发布",
        not decision_before["allowed"]
        and any("独立真瓶" in b for b in decision_before["blockers"]),
        "blockers=" + "; ".join(decision_before["blockers"]),
    ))

    # An independent real bottle from the changed batch (distinct physical bottle
    # from the reissued-code sample) passes the calibrated confirmation.
    verify_bottle = board.add_independent_verification_bottle(
        new_rid, batch_id=NEW_BATCH_ID, recipe_id=NEW_RECIPE_ID,
        recipe_name=NEW_RECIPE_NAME,
    )
    verification = board.run_independent_bottle_check(
        new_rid, verify_bottle.bottle_id, seed=seed + 500,
    )
    checks.append(Check(
        "用独立真瓶（非重发码样瓶）验证改配方批次",
        verification["passed"] and verify_bottle.bottle_id != new_bottle_id
        and verify_bottle.batch_id == NEW_BATCH_ID,
        f"verify={verify_bottle.bottle_id} passed={verification['passed']}",
    ))

    decision_after = board.republish_decision(new_rid)
    checks.append(Check(
        "独立真瓶验证通过后重新发布闸门开放",
        decision_after["allowed"],
        "checks=" + ",".join(f"{c['check']}:{c['passed']}" for c in decision_after["checks"]),
    ))
    published = board.republish(new_rid)
    checks.append(Check(
        "重新发布生成新发布轮次并引用已验证批次",
        published.round_id in board.rounds
        and board.rounds[new_rid].status.value == "republished"
        and published.meta.get("batch") == NEW_BATCH_ID,
        f"published_round={published.round_id}",
    ))

    return {
        "old_round_id": old_rid, "new_round_id": new_rid,
        "old_code": old_code, "new_report": new_report, "old_report": old_report,
        "decision_before": decision_before, "decision_after": decision_after,
        "published_round_id": published.round_id,
        "verify_bottle_id": verify_bottle.bottle_id,
    }


# ---------------------------------------------------------------------------
# Full run
# ---------------------------------------------------------------------------

def build_full_board(seed: int = DEMO_SEED, with_perf: bool = True,
                     perf_total: int = 800) -> DemoResult:
    started = time.perf_counter()
    board = BlindExchange()
    result = DemoResult(board=board)

    mapping = build_mapping_round(board, seed=seed, check_sink=result.checks)
    result.reports["r24"] = mapping["report"]
    result.texts["r24"] = render_round_report_text(mapping["report"])

    replay = build_replay_study(board, seed=seed, check_sink=result.checks)
    result.reports["r-replay"] = replay["report"]
    result.texts["r-replay"] = render_round_report_text(replay["report"])

    calibrated = build_calibrated_study(board, seed=seed, check_sink=result.checks)
    result.reports["r-calibrated"] = calibrated["report"]
    result.texts["r-calibrated"] = render_round_report_text(calibrated["report"])

    reissue = build_reissue_story(board, seed=seed, check_sink=result.checks)
    result.reports["r-new"] = reissue["new_report"]
    result.texts["r-new"] = render_round_report_text(reissue["new_report"])
    result.reports["r-old"] = reissue["old_report"]

    if with_perf:
        perf = scanserver.run_scan_benchmark(
            board, round_id="r24", total=perf_total, concurrency=24,
        )
        result.perf = perf
        result.checks.append(Check(
            "扫码并发 ≥ 40 请求/秒（真实HTTP，本机测量）",
            perf["rps"] >= analytics.SCAN_RPS_TARGET and perf["errors"] == 0,
            f"rps={perf['rps']:.1f} errors={perf['errors']} "
            f"concurrency={perf['concurrency']}",
        ))
        result.checks.append(Check(
            "揭盲扫码 P95 延迟 < 120 ms",
            perf["p95_ms"] < analytics.REVEAL_P95_BUDGET_MS,
            f"P50={perf['p50_ms']:.2f}ms P95={perf['p95_ms']:.2f}ms "
            f"P99={perf['p99_ms']:.2f}ms max={perf['max_ms']:.2f}ms",
        ))

    result.elapsed_s = time.perf_counter() - started
    return result


def build_ready_scan_board(seed: int = DEMO_SEED) -> BlindExchange:
    """A board with one fully unblinded 24-pair round for the scan server."""
    board = BlindExchange()
    build_mapping_round(board, seed=seed, check_sink=[])
    return board


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="beanbench exchange-demo",
                                     description="门店盲饮交换全流程验收")
    parser.add_argument("--seed", type=int, default=DEMO_SEED)
    parser.add_argument("--no-perf", action="store_true")
    parser.add_argument("--json", action="store_true",
                        help="输出 JSON 结果而非中文报告")
    args = parser.parse_args(argv)

    result = build_full_board(seed=args.seed, with_perf=not args.no_perf)
    if args.json:
        payload = {
            "all_passed": result.all_passed(),
            "passed": result.passed_count(), "total": len(result.checks),
            "elapsed_s": result.elapsed_s,
            "checks": [c.as_dict() for c in result.checks],
            "perf": result.perf,
            "reports": result.reports,
        }
        print(json_dumps(payload))
    else:
        print(result.render_checks())
        print("\n" + result.texts["r24"])
        print("\n" + result.texts["r-replay"])
        print("\n" + result.texts["r-calibrated"])
        print("\n" + result.texts["r-new"])
        if result.perf:
            p = result.perf
            print("-" * 78)
            print(f"扫码压测(HTTP {p['total']} 请求/{p['concurrency']} 并发): "
                  f"{p['rps']:.1f} req/s  P95={p['p95_ms']:.2f}ms "
                  f"P99={p['p99_ms']:.2f}ms  errors={p['errors']}")
    return 0 if result.all_passed() else 1


def json_dumps(obj: Any) -> str:
    import json
    return json.dumps(obj, ensure_ascii=False, indent=2, default=str)


if __name__ == "__main__":
    raise SystemExit(main())
