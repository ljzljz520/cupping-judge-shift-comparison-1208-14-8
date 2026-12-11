"""Blind-exchange analytics: recognition rates, composition standardization,
gap decomposition and independent-group preference uncertainty.

All math is stdlib only. Rates are fractions in [0, 1]; the 2 percentage-point
replay tolerance is ``REPLAY_TOLERANCE = 0.02``.
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

TIER_JUNIOR = "junior"
TIER_REGULAR = "regular"
TIER_EXPERT = "expert"
TIERS: tuple[str, ...] = (TIER_JUNIOR, TIER_REGULAR, TIER_EXPERT)

TIER_CN: dict[str, str] = {
    TIER_JUNIOR: "初级",
    TIER_REGULAR: "熟手",
    TIER_EXPERT: "资深",
    "calibrated": "标定熟练",
}

# Default population recognition probabilities for a two-recipe identification
# task (chance level is 0.5).  Used by the deterministic study builders.
DEFAULT_SKILL: dict[str, float] = {
    TIER_JUNIOR: 0.60,
    TIER_REGULAR: 0.72,
    TIER_EXPERT: 0.85,
}
CALIBRATED_SKILL: dict[str, float] = {
    TIER_JUNIOR: 0.60,
    TIER_REGULAR: 0.74,
    TIER_EXPERT: 0.86,
    "calibrated": 0.86,
}

#: 水平相当的组在相同资历构成下重放，差值上限（2 个百分点）。
REPLAY_TOLERANCE = 0.02
#: 扫码揭盲性能预算。
SCAN_RPS_TARGET = 40.0
REVEAL_P95_BUDGET_MS = 120.0

_Z = 1.959963984540054

_Z_BY_CONF: dict[float, float] = {
    0.90: 1.6448536269514722,
    0.95: _Z,
    0.98: 2.3263478740408408,
    0.99: 2.5758293035489004,
}

_T_CRITICAL_95: dict[int, float] = {
    1: 12.7062, 2: 4.3027, 3: 3.1824, 4: 2.7764, 5: 2.5706,
    6: 2.4469, 7: 2.3646, 8: 2.3060, 9: 2.2622, 10: 2.2281,
    11: 2.2010, 12: 2.1788, 13: 2.1604, 14: 2.1448, 15: 2.1314,
    16: 2.1199, 17: 2.1098, 18: 2.1009, 19: 2.0930, 20: 2.0860,
    21: 2.0796, 22: 2.0739, 23: 2.0687, 24: 2.0639, 25: 2.0595,
    26: 2.0555, 27: 2.0518, 28: 2.0484, 29: 2.0452, 30: 2.0423,
    40: 2.0211, 60: 2.0003, 120: 1.9799,
}


# ---------------------------------------------------------------------------
# Basic intervals and summaries
# ---------------------------------------------------------------------------

def wilson_interval(k: int, n: int, confidence: float = 0.95) -> dict[str, float]:
    """Wilson score interval for a binomial proportion."""
    if n <= 0:
        return {"p": 0.0, "se": 0.0, "lo": 0.0, "hi": 0.0, "n": 0, "k": 0}
    z = _Z_BY_CONF.get(confidence, _Z)
    p = k / n
    denom = 1.0 + z * z / n
    center = (p + z * z / (2.0 * n)) / denom
    half = z * math.sqrt(p * (1.0 - p) / n + z * z / (4.0 * n * n)) / denom
    return {
        "p": p, "se": math.sqrt(max(p * (1.0 - p), 0.0) / n),
        "lo": max(0.0, center - half), "hi": min(1.0, center + half),
        "n": n, "k": k,
    }


def t_critical_95(df: int) -> float:
    """Two-sided 95% Student-t critical value; normal for large df."""
    if df in _T_CRITICAL_95:
        return _T_CRITICAL_95[df]
    if df >= 120:
        return _T_CRITICAL_95[120]
    # Interpolate the table for unlisted small df.
    keys = sorted(_T_CRITICAL_95)
    lo = max(k for k in keys if k <= df)
    hi = min(k for k in keys if k >= df)
    if lo == hi:
        return _T_CRITICAL_95[lo]
    frac = (df - lo) / (hi - lo)
    return _T_CRITICAL_95[lo] + frac * (_T_CRITICAL_95[hi] - _T_CRITICAL_95[lo])


def percentile(values: Sequence[float], p: float) -> float:
    """Linear-interpolated percentile (p in 0..100)."""
    if not values:
        return 0.0
    xs = sorted(values)
    if len(xs) == 1:
        return xs[0]
    pos = (p / 100.0) * (len(xs) - 1)
    lo = int(math.floor(pos))
    hi = int(math.ceil(pos))
    if lo == hi:
        return xs[lo]
    frac = pos - lo
    return xs[lo] * (1 - frac) + xs[hi] * frac


def mean(values: Sequence[float]) -> float:
    return sum(values) / len(values) if values else 0.0


def sample_sd(values: Sequence[float]) -> float:
    if len(values) < 2:
        return 0.0
    m = mean(values)
    return math.sqrt(sum((v - m) ** 2 for v in values) / (len(values) - 1))


def group_uncertainty(group_values: Sequence[float], confidence: float = 0.95) -> dict[str, Any]:
    """Estimate a mean from INDEPENDENT GROUPS with a Student-t interval.

    Groups are the independent participating units; pooling every ballot as if
    independent would understate uncertainty when ballots share a group.
    """
    gs = list(group_values)
    k = len(gs)
    m = mean(gs)
    sd = sample_sd(gs)
    se = sd / math.sqrt(k) if k else 0.0
    if confidence == 0.95:
        tcrit = t_critical_95(max(k - 1, 1)) if k >= 2 else _Z
    else:
        tcrit = _Z
    half = tcrit * se
    return {
        "n_groups": k,
        "mean": m,
        "sd": sd,
        "se": se,
        "ci_low": m - half,
        "ci_high": m + half,
        "ci95": [m - half, m + half],
        "tcrit": tcrit,
        "groups": gs,
    }


def preference_rate_gap(k_prefer: int, n: int) -> dict[str, float]:
    """Preference difference on the [-1, 1] scale: P(prefer A) - P(prefer B)."""
    ci = wilson_interval(k_prefer, n)
    p = ci["p"]
    gap = 2.0 * p - 1.0
    se = 2.0 * ci["se"]
    z = _Z
    return {
        "prefer_rate": p,
        "preference_diff": gap,
        "se": se,
        "ci_low": max(-1.0, gap - z * se),
        "ci_high": min(1.0, gap + z * se),
        "n": n,
        "k_prefer": k_prefer,
    }


# ---------------------------------------------------------------------------
# Recognition stratification and composition standardization
# ---------------------------------------------------------------------------

def tier_recognition(records: Iterable[tuple[str, str, bool]]) -> dict[str, dict[str, dict]]:
    """Aggregate correct/incorrect judgments by (store side, seniority tier).

    ``records`` yields ``(side, tier, correct)``.
    """
    out: dict[str, dict[str, list[int]]] = {}
    for side, tier, correct in records:
        cell = out.setdefault(side, {}).setdefault(tier, [0, 0])
        cell[0] += 1
        if correct:
            cell[1] += 1
    result: dict[str, dict[str, dict]] = {}
    for side, tiers in out.items():
        result[side] = {}
        for tier, (n, k) in tiers.items():
            row = wilson_interval(k, n)
            row["tier"] = tier
            result[side][tier] = row
    return result


def composition_weights(tier_n: dict[str, int], tiers: Sequence[str] | None = None) -> dict[str, float]:
    """Normalized composition weights over the requested tier order."""
    use = list(tiers) if tiers else list(tier_n)
    total = sum(max(tier_n.get(t, 0), 0) for t in use)
    if total <= 0:
        return {t: 1.0 / len(use) for t in use} if use else {}
    return {t: tier_n.get(t, 0) / total for t in use}


def standardize(rates: dict[str, float], weights: dict[str, float]) -> float:
    """Direct standardization: sum_t w_t * r_t."""
    return sum(weights.get(t, 0.0) * rates.get(t, 0.0) for t in weights)


def standardization_se(rows: dict[str, dict], weights: dict[str, float]) -> float:
    """Delta-method SE of a standardized rate from per-tier binomial SEs."""
    var = 0.0
    for t, w in weights.items():
        row = rows.get(t)
        if row:
            var += (w * row["se"]) ** 2
    return math.sqrt(var)


@dataclass
class GapDecomposition:
    raw_gap: float
    composition_effect: float
    skill_effect: float
    per_tier: list[dict[str, Any]] = field(default_factory=list)
    source: str = "unknown"
    source_cn: str = ""
    standard_weights: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "raw_gap": self.raw_gap,
            "composition_effect": self.composition_effect,
            "skill_effect": self.skill_effect,
            "per_tier": self.per_tier,
            "source": self.source,
            "source_cn": self.source_cn,
            "standard_weights": self.standard_weights,
            "replay_tolerance": REPLAY_TOLERANCE,
        }


def decompose_gap(
    side_a: dict[str, Any],
    side_b: dict[str, Any],
    tiers: Sequence[str] = TIERS,
    skill_threshold: float = REPLAY_TOLERANCE,
) -> GapDecomposition:
    """Exact symmetric Kitagawa/Oaxaca decomposition of a raw rate gap.

    ``side_a``/``side_b`` are ``{"weights": {t: w}, "rates": {t: r},
    "tier_n": {t: n}}``.  Identity (exact in floating point):

        R_A - R_B = sum_t (wA_t - wB_t) * (rA_t + rB_t)/2   # composition
                  + sum_t (wA_t + wB_t)/2 * (rA_t - rB_t)   # within-tier skill

    The second term is the composition-standardized skill gap.
    """
    wa, ra = side_a["weights"], side_a["rates"]
    wb, rb = side_b["weights"], side_b["rates"]
    raw = standardize(ra, wa) - standardize(rb, wb)

    comp = 0.0
    skill = 0.0
    per_tier: list[dict[str, Any]] = []
    for t in tiers:
        wA, wB = wa.get(t, 0.0), wb.get(t, 0.0)
        rA, rB = ra.get(t, 0.0), rb.get(t, 0.0)
        c = (wA - wB) * (rA + rB) / 2.0
        s = (wA + wB) / 2.0 * (rA - rB)
        comp += c
        skill += s
        per_tier.append({
            "tier": t,
            "tier_cn": TIER_CN.get(t, t),
            "weight_a": wA, "weight_b": wB,
            "rate_a": rA, "rate_b": rB,
            "rate_diff": rA - rB,
            "composition_contribution": c,
            "skill_contribution": s,
        })

    if abs(skill) <= skill_threshold and abs(comp) > skill_threshold:
        source, source_cn = "composition", "品评员资历构成差异（非真实辨认力）"
    elif abs(skill) > skill_threshold and abs(comp) <= skill_threshold:
        source, source_cn = "skill", "组内真实辨认力/配方差异（标准后保留）"
    elif abs(skill) > skill_threshold and abs(comp) > skill_threshold:
        source, source_cn = "mixed", "构成差异与真实差异并存"
    else:
        source, source_cn = "equal", "两组水平相当（差异在 2 个百分点内）"

    return GapDecomposition(
        raw_gap=raw, composition_effect=comp, skill_effect=skill,
        per_tier=per_tier, source=source, source_cn=source_cn,
        standard_weights={t: (wa.get(t, 0) + wb.get(t, 0)) / 2 for t in tiers},
    )


def common_reference_weights(side_stats: dict[str, dict[str, Any]],
                              tiers: Sequence[str] = TIERS,
                              mode: str = "equal") -> dict[str, float]:
    """Reference composition used for direct standardization.

    ``mode="equal"`` gives every seniority tier one vote (the controlled
    replay composition); ``mode="pooled"`` uses pooled answer counts.
    """
    if mode == "equal":
        return {t: 1.0 / len(tiers) for t in tiers}
    totals = {t: 0 for t in tiers}
    for st in side_stats.values():
        tn = st.get("tier_n", {})
        for t in tiers:
            totals[t] += tn.get(t, 0)
    return composition_weights(totals, tiers)


# ---------------------------------------------------------------------------
# Deterministic study simulation helpers
# ---------------------------------------------------------------------------

def balanced_flags(n: int, p: float, rng: random.Random) -> list[bool]:
    """Exactly ``round(n*p)`` True flags, shuffled.

    The controlled studies use quota-balanced outcomes so that a fixed seeded
    replay realizes its sealed tier rates to rounding error instead of relying
    on a lucky (or unlucky) binomial draw.
    """
    n = max(int(n), 0)
    k = int(round(max(0.0, min(1.0, p)) * n))
    flags = [True] * k + [False] * (n - k)
    rng.shuffle(flags)
    return flags


def clip01(x: float) -> float:
    return max(0.05, min(0.98, x))


def build_panelists(side: str, judges_per_tier: dict[str, int],
                    seed: int, cohort_size: int = 0,
                    cohort_prefix: str | None = None) -> list[dict[str, str]]:
    """Create deterministic panelist roster with tier and optional cohorts.

    When ``cohort_size > 0`` judges are grouped into independent participating
    groups (cohorts); otherwise each judge is its own cohort.
    """
    rng = random.Random(seed)
    prefix = cohort_prefix or f"{side}-g"
    panel: list[dict[str, str]] = []
    seq = 0
    cohort_index = 0
    members_in_cohort = 0
    for tier in TIERS:
        count = int(judges_per_tier.get(tier, 0))
        for _ in range(count):
            seq += 1
            if cohort_size and cohort_size > 0:
                if members_in_cohort >= cohort_size:
                    cohort_index += 1
                    members_in_cohort = 0
                cohort = f"{prefix}-C{cohort_index + 1:02d}"
                members_in_cohort += 1
            else:
                cohort = f"{prefix}-J{seq:03d}"
            panel.append({
                "judge_id": f"{side}-j{seq:04d}",
                "side": side,
                "tier": tier,
                "cohort": cohort,
                "roster_seed": rng.randrange(1 << 30),
            })
    return panel


def recognition_answer_specs(cups: Sequence[dict[str, Any]],
                             panel: Sequence[dict[str, str]],
                             seed: int,
                             skill_by_tier: dict[str, float],
                             uplift_by_tier: dict[str, float] | None = None
                             ) -> list[dict[str, Any]]:
    """Generate blind recipe-guess answer specs for a recognition study.

    Each trial is one panelist judging one cup.  Correct guesses name the
    sealed recipe; wrong guesses name the paired alternative recipe, so the
    task is always a two-recipe identification.  Per-tier correct counts are
    quota-balanced to the configured calibrated skill.
    """
    rng = random.Random(seed)
    uplift_by_tier = uplift_by_tier or {}
    trials: list[dict[str, Any]] = []
    by_tier: dict[str, list[int]] = {}
    for p_idx, judge in enumerate(panel):
        tier = judge["tier"]
        for cup in cups:
            idx = len(trials)
            trials.append({"judge": judge, "cup": cup})
            by_tier.setdefault(tier, []).append(idx)

    specs: list[dict[str, Any]] = [None] * len(trials)  # type: ignore[list-item]
    for tier, idxs in by_tier.items():
        p = clip01(skill_by_tier.get(tier, DEFAULT_SKILL.get(tier, 0.6))
                   + uplift_by_tier.get(tier, 0.0))
        flags = balanced_flags(len(idxs), p, rng)
        for idx, correct in zip(idxs, flags):
            trial = trials[idx]
            cup = trial["cup"]
            judge = trial["judge"]
            if correct:
                guess = cup["recipe_id"]
            else:
                guess = cup.get("alt_recipe_id") or cup["recipe_id"]
            specs[idx] = {
                "sheet_id": f"ans-{judge['judge_id']}-{cup['cup_code']}",
                "side": judge["side"],
                "judge_id": judge["judge_id"],
                "cohort": judge.get("cohort"),
                "tier": tier,
                "cup_code": cup["cup_code"],
                "guess": guess,
                "correct_sim": bool(correct),
            }
    return [s for s in specs if s is not None]


def preference_score_specs(cups: Sequence[dict[str, Any]],
                          panel: Sequence[dict[str, str]],
                          seed: int,
                          base_new: float = 76.0,
                          base_old: float = 70.0,
                          noise_sd: float = 4.0,
                          group_sd: float = 1.5,
                          changed_role: str = "A") -> list[dict[str, Any]]:
    """Generate liking-score answer specs for a new-vs-old preference round.

    Role ``changed_role`` cups carry the reformulated/new batch; cohort-level
    random effects make independent groups genuinely independent units.
    """
    rng = random.Random(seed)
    group_effect: dict[str, float] = {}
    for judge in panel:
        g = judge.get("cohort", judge["judge_id"])
        if g not in group_effect:
            group_effect[g] = rng.gauss(0.0, group_sd)

    specs: list[dict[str, Any]] = []
    for judge in panel:
        effect = group_effect.get(judge.get("cohort", judge["judge_id"]), 0.0)
        for cup in cups:
            base = base_new if cup.get("role") == changed_role else base_old
            score = round(base + effect + rng.gauss(0.0, noise_sd), 2)
            specs.append({
                "sheet_id": f"pref-{judge['judge_id']}-{cup['cup_code']}",
                "side": judge["side"],
                "judge_id": judge["judge_id"],
                "cohort": judge.get("cohort"),
                "tier": judge.get("tier"),
                "cup_code": cup["cup_code"],
                "guess": cup["recipe_id"],
                "score": score,
            })
    return specs


def pair_preference_contrasts(answers: Sequence[Any],
                              pair_recipe_roles: dict[str, dict[str, str]],
                              changed_recipe_ids: set[str] | None = None
                              ) -> list[dict[str, Any]]:
    """Build oriented per-judge pair contrasts from cup liking scores.

    ``answers`` are ``AnswerSheet``-like objects/dicts with ``side``,
    ``judge_id``, ``cohort``, ``pair_id``, ``role``, ``recipe_id``,
    ``score``.  Orientation is positive when the changed/new recipe is liked
    more.
    """
    by_key: dict[tuple, dict[str, float]] = {}
    meta: dict[tuple, dict[str, Any]] = {}
    for a in answers:
        get = a.get if isinstance(a, dict) else lambda k, d=None: getattr(a, k, d)
        score = get("score")
        if score is None:
            continue
        key = (get("side"), get("judge_id"), get("pair_id"))
        role = get("role")
        slot = by_key.setdefault(key, {})
        slot[role] = float(score)
        meta[key] = {"cohort": get("cohort"), "pair_id": get("pair_id"),
                     "side": get("side")}
    contrasts: list[dict[str, Any]] = []
    for key, scores in by_key.items():
        if "A" not in scores or "B" not in scores:
            continue
        pair_id = key[2]
        roles = pair_recipe_roles.get(pair_id, {})
        a_recipe = roles.get("A")
        b_recipe = roles.get("B")
        a_new = changed_recipe_ids is None or a_recipe in changed_recipe_ids
        if a_new:
            diff = scores["A"] - scores["B"]      # positive = prefer role A/new
            preferred = "A" if diff > 0 else ("B" if diff < 0 else "tie")
        else:
            diff = scores["B"] - scores["A"]
            preferred = "B" if diff > 0 else ("A" if diff < 0 else "tie")
        contrasts.append({**meta[key], "contrast": diff, "preferred": preferred})
    return contrasts


def preference_by_groups(contrasts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Aggregate oriented preference contrasts per independent cohort."""
    groups: dict[str, list[float]] = {}
    wins: dict[str, int] = {}
    totals: dict[str, int] = {}
    for c in contrasts:
        g = c.get("cohort") or c.get("judge_id") or "unknown"
        groups.setdefault(g, []).append(c["contrast"])
        totals[g] = totals.get(g, 0) + 1
        if c["contrast"] > 0:
            wins[g] = wins.get(g, 0) + 1
    group_means: list[float] = []
    group_win_gaps: list[float] = []
    rows = []
    for g in sorted(groups):
        vals = groups[g]
        gm = mean(vals)
        win_rate = wins.get(g, 0) / len(vals)
        win_gap = 2 * win_rate - 1
        group_means.append(gm)
        group_win_gaps.append(win_gap)
        rows.append({
            "group": g,
            "n_contrasts": len(vals),
            "preference_score_gap": gm,
            "prefer_changed_rate": win_rate,
            "preference_diff": win_gap,
        })
    score_unc = group_uncertainty(group_means)
    win_unc = group_uncertainty(group_win_gaps)
    return {
        "groups": rows,
        "score_gap": {
            "preference_diff": score_unc["mean"],
            "se": score_unc["se"],
            "ci95": score_unc["ci95"],
            "n_groups": score_unc["n_groups"],
            "unit": "score_points",
        },
        "rate_gap": {
            "preference_diff": win_unc["mean"],
            "se": win_unc["se"],
            "ci95": win_unc["ci95"],
            "n_groups": win_unc["n_groups"],
            "unit": "fraction",
        },
        "n_contrasts": sum(len(v) for v in groups.values()),
    }
