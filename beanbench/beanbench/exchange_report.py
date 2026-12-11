"""Unblinding page: join answer sheets to sealed truth and explain the gap.

The page answers the core question: is a store's higher recognition rate real
skill, or an artifact of its panel's seniority composition?  It produces a
JSON-serializable report plus Chinese text and standalone HTML renderings.
"""
from __future__ import annotations

import html
from typing import Any

from . import analytics
from .exchange import BlindExchange, Round, RoundStatus

SOURCE_CN = {
    "composition": "构成效应（品评员资历不同凑出来的，标准化后消失）",
    "skill": "真实辨认力/配方效应（相同构成下仍保留的提升）",
    "mixed": "构成差异与真实差异并存",
    "equal": "水平相当（相同资历构成下差值 ≤ 2 个百分点）",
    "unknown": "数据不足，无法归因",
}


def _round_truth(round_obj: Round) -> dict[str, dict[str, str]]:
    return {
        bid: {"recipe_id": b.recipe_id, "recipe_name": b.recipe_name,
              "batch_id": b.batch_id, "pair_id": b.pair_id, "role": b.role,
              "cup_code": b.cup_code}
        for bid, b in round_obj.bottles.items()
    }


def build_round_report(board: BlindExchange, round_id: str) -> dict[str, Any]:
    """Build the full unblinding report for one round.

    Before unblinding this returns a locked stub containing no recipe truth.
    """
    round_obj = board.rounds[round_id]
    base: dict[str, Any] = {
        "ok": True,
        "round_id": round_id,
        "status": round_obj.status.value,
        "n_pairs": round_obj.n_pairs,
        "n_bottles": len(round_obj.bottles),
        "n_answers": len(round_obj.answers),
        "stores": {sid: board.stores[sid].name for sid in board.store_ids if sid in board.stores},
        "gate": {
            "sides": {
                s: {
                    "complete": bool(round_obj.side_complete.get(s, False)),
                    "n_answers": len(round_obj.answers_for(s)),
                }
                for s in round_obj.sides
            },
            "both_sides_complete": all(round_obj.side_complete.get(s) for s in round_obj.sides),
        },
        "parent_round_id": round_obj.parent_round_id,
        "reissues": [
            {
                "cup_code": r.cup_code,
                "parent_round_id": r.parent_round_id,
                "old_bottle_id": r.old_bottle_id,
                "old_recipe_id": r.old_recipe_id,
                "old_batch_id": r.old_batch_id,
                "new_round_id": r.new_round_id,
                "new_bottle_id": r.new_bottle_id,
                "new_recipe_id": r.new_recipe_id,
                "new_recipe_name": r.new_recipe_name,
                "new_batch_id": r.new_batch_id,
                "recipe_changed": r.recipe_changed,
                "batch_changed": r.batch_changed,
            }
            for r in round_obj.reissues
        ],
        "verification": round_obj.verification,
        "republish": round_obj.republish,
        "reference_composition": round_obj.reference_composition,
        "meta": round_obj.meta,
    }

    if round_obj.status not in (RoundStatus.UNBLINDED, RoundStatus.REPUBLISHED):
        base["ok"] = False
        base["status"] = "locked"
        base["missing_sides"] = [
            s for s in round_obj.sides if not round_obj.side_complete.get(s)
        ]
        base["message"] = "两边答卷未交齐，揭盲页不开放原配方"
        return base

    truth = _round_truth(round_obj)

    # -- recognition by side x tier ---------------------------------------
    records: list[tuple[str, str, bool]] = []
    tier_judges: dict[str, dict[str, set[str]]] = {}
    mapping_errors: list[dict[str, str]] = []
    for sheet in round_obj.answers:
        t = truth.get(sheet.bottle_id)
        if t is None:
            mapping_errors.append({"sheet_id": sheet.sheet_id, "bottle_id": sheet.bottle_id})
            continue
        tier = sheet.tier or "unspecified"
        correct = sheet.guess == t["recipe_id"]
        records.append((sheet.side, tier, correct))
        tier_judges.setdefault(sheet.side, {}).setdefault(tier, set()).add(sheet.judge_id)

    rec = analytics.tier_recognition(records)

    all_tiers: list[str] = []
    for side_tiers in rec.values():
        for t in side_tiers:
            if t not in all_tiers:
                all_tiers.append(t)
    for t in analytics.TIERS:
        if t not in all_tiers:
            all_tiers.append(t)

    side_stats: dict[str, dict[str, Any]] = {}
    side_tables: dict[str, dict[str, Any]] = {}
    for side in round_obj.sides:
        side_rec = rec.get(side, {})
        tier_n = {t: int(side_rec.get(t, {}).get("n", 0)) for t in all_tiers}
        tier_k = {t: int(side_rec.get(t, {}).get("k", 0)) for t in all_tiers}
        weights = analytics.composition_weights(tier_n, all_tiers)
        rates = {t: (tier_k[t] / tier_n[t] if tier_n[t] else 0.0) for t in all_tiers}
        judge_counts = {
            t: len(tier_judges.get(side, {}).get(t, ())) for t in all_tiers
        }
        panel_weights = analytics.composition_weights(judge_counts, all_tiers)
        raw_rate = analytics.standardize(rates, weights)
        side_stats[side] = {"weights": weights, "rates": rates, "tier_n": tier_n}
        side_tables[side] = {
            "display_name": board.stores[side].name if side in board.stores else side,
            "raw_recognition_rate": raw_rate,
            "raw_ci95": analytics.wilson_interval(
                sum(tier_k.values()), sum(tier_n.values())
            ),
            "panel_composition_by_judges": judge_counts,
            "panel_weights_by_judges": panel_weights,
            "answer_weights": weights,
            "tiers": {
                t: {
                    "tier_cn": analytics.TIER_CN.get(t, t),
                    "n": tier_n[t], "correct": tier_k[t],
                    "rate": rates[t],
                    "ci95": [side_rec[t]["lo"], side_rec[t]["hi"]] if t in side_rec else None,
                    "n_judges": judge_counts[t],
                }
                for t in all_tiers
            },
        }

    ordered_sides = [s for s in board.store_ids if s in round_obj.sides]
    if len(ordered_sides) < 2:
        ordered_sides = list(round_obj.sides)
    side_a, side_b = ordered_sides[0], ordered_sides[-1]

    decomposition = analytics.decompose_gap(
        side_stats[side_a], side_stats[side_b], tiers=all_tiers
    ).to_dict()
    decomposition["side_a"] = side_a
    decomposition["side_b"] = side_b
    decomposition["source_cn_full"] = SOURCE_CN.get(decomposition["source"], decomposition["source_cn"])

    equal_weights = analytics.common_reference_weights(side_stats, all_tiers, "equal")
    pooled_weights = analytics.common_reference_weights(side_stats, all_tiers, "pooled")
    standardized = {}
    for side in ordered_sides:
        rates = side_stats[side]["rates"]
        standardized[side] = {
            "equal_composition_rate": analytics.standardize(rates, equal_weights),
            "equal_composition_se": analytics.standardization_se(rec.get(side, {}), equal_weights),
            "pooled_composition_rate": analytics.standardize(rates, pooled_weights),
            "pooled_composition_se": analytics.standardization_se(rec.get(side, {}), pooled_weights),
        }
    std_gap_equal = (
        standardized[side_a]["equal_composition_rate"]
        - standardized[side_b]["equal_composition_rate"]
    )
    std_gap_pooled = (
        standardized[side_a]["pooled_composition_rate"]
        - standardized[side_b]["pooled_composition_rate"]
    )

    # -- preference (new/changed round) ------------------------------------
    preference: dict[str, Any] | None = None
    score_answers = [a for a in round_obj.answers if a.score is not None]
    if score_answers:
        pair_roles: dict[str, dict[str, str]] = {}
        for pid, pair in round_obj.pairs.items():
            pair_roles[pid] = {
                "A": round_obj.bottles[pair.bottle_a_id].recipe_id,
                "B": round_obj.bottles[pair.bottle_b_id].recipe_id,
            }
        changed_ids = {r.new_recipe_id for r in round_obj.reissues}
        changed_ids |= set(round_obj.meta.get("changed_recipe_ids", []))
        if not changed_ids:
            # Default convention: role A is the changed/new formulation.
            changed_ids = {roles["A"] for roles in pair_roles.values()}
        contrasts = analytics.pair_preference_contrasts(
            [a.__dict__ for a in score_answers], pair_roles, changed_ids or None
        )
        preference = analytics.preference_by_groups(contrasts)
        preference["changed_recipe_ids"] = sorted(changed_ids)

    # -- mapping integrity --------------------------------------------------
    mapped = sum(1 for a in round_obj.answers if a.bottle_id in truth)
    expected_bottles = set(round_obj.bottles)
    mapped_bottles = {a.bottle_id for a in round_obj.answers}
    mapping = {
        "answer_count": len(round_obj.answers),
        "mapped_count": mapped,
        "mapping_errors": mapping_errors,
        "bottles_with_answers": len(mapped_bottles & expected_bottles),
        "all_answers_resolved": mapped == len(round_obj.answers) and not mapping_errors,
    }

    base.update({
        "ok": True,
        "side_tables": side_tables,
        "ordered_sides": ordered_sides,
        "reference_weights_equal": equal_weights,
        "reference_weights_pooled": pooled_weights,
        "standardized": standardized,
        "standardized_gap_equal_composition": std_gap_equal,
        "standardized_gap_pooled_composition": std_gap_pooled,
        "replay_tolerance": analytics.REPLAY_TOLERANCE,
        "decomposition": decomposition,
        "preference": preference,
        "mapping": mapping,
        "scan_payload_count": len(round_obj.scan_payloads),
    })
    return base


# ---------------------------------------------------------------------------
# Text page
# ---------------------------------------------------------------------------

def _pct(x: float, digits: int = 1) -> str:
    return f"{x * 100:.{digits}f}%"


def render_round_report_text(report: dict[str, Any]) -> str:
    lines: list[str] = []
    rid = report["round_id"]
    lines.append("=" * 78)
    lines.append(f"揭盲页 · 门店盲饮交换  轮次 {rid}  状态={report['status']}")
    lines.append("=" * 78)

    gate = report.get("gate", {})
    if report.get("status") == "locked" or not report.get("ok", True):
        lines.append("【闸门关闭】两边答卷尚未全部交齐，原配方不予开放：")
        for s, info in gate.get("sides", {}).items():
            lines.append(
                f"  - {report.get('stores', {}).get(s, s)}({s}): "
                f"答卷 {info.get('n_answers', 0)} 份，交齐={info.get('complete')}"
            )
        if report.get("missing_sides"):
            lines.append(f"  缺交端：{', '.join(report['missing_sides'])}")
        lines.append("=" * 78)
        return "\n".join(lines)

    lines.append(
        f"样瓶 {report['n_pairs']} 对 / {report['n_bottles']} 个实体瓶；"
        f"答卷 {report['n_answers']} 份；映射成功 {report['mapping']['mapped_count']} 份"
    )
    lines.append("-" * 78)

    for side in report["ordered_sides"]:
        t = report["side_tables"][side]
        lines.append(
            f"【{t['display_name']}】原始辨认率 = {_pct(t['raw_recognition_rate'])} "
            f"(Wilson95 {_pct(t['raw_ci95']['lo'])}~{_pct(t['raw_ci95']['hi'])}, "
            f"n={t['raw_ci95']['n']})"
        )
        lines.append("  资历构成（评委数 / 答卷权重）与分层辨认率：")
        for tier, row in t["tiers"].items():
            ci = row.get("ci95")
            ci_txt = f"[{_pct(ci[0])}~{_pct(ci[1])}]" if ci else ""
            lines.append(
                f"    {row['tier_cn']:<6} 评委 {row['n_judges']:>3} 人 "
                f"构成 {_pct(t['panel_weights_by_judges'].get(tier, 0)):>6}  "
                f"n={row['n']:>4}  辨认率 {_pct(row['rate']):>6} {ci_txt}"
            )
        std = report["standardized"][side]
        lines.append(
            f"  统一资历构成后辨认率 = {_pct(std['equal_composition_rate'])} "
            f"(SE={std['equal_composition_se'] * 100:.2f}pp)"
        )
        lines.append("")

    dec = report["decomposition"]
    sa, sb = dec["side_a"], dec["side_b"]
    na = report["side_tables"][sa]["display_name"]
    nb = report["side_tables"][sb]["display_name"]
    lines.append("-" * 78)
    lines.append("【归因分解】"
                 f"{na} 减 {nb}")
    lines.append(f"  原始辨认率差        = {dec['raw_gap'] * 100:+.2f} pp")
    lines.append(f"  构成效应（凑出来）  = {dec['composition_effect'] * 100:+.2f} pp")
    lines.append(f"  组内技能/配方效应    = {dec['skill_effect'] * 100:+.2f} pp")
    lines.append(f"  判定来源            = {dec['source_cn_full']}")
    lines.append("  分层贡献：")
    for row in dec["per_tier"]:
        lines.append(
            f"    {row['tier_cn']:<6} 率差 {row['rate_diff'] * 100:+.2f}pp  "
            f"构成贡献 {row['composition_contribution'] * 100:+.2f}pp  "
            f"技能贡献 {row['skill_contribution'] * 100:+.2f}pp"
        )
    std_gap = report["standardized_gap_equal_composition"]
    within = abs(std_gap) <= report["replay_tolerance"]
    lines.append(
        f"  同资历构成标准化差值 = {std_gap * 100:+.2f} pp "
        f"（2pp 重放阈值：{'达标' if within else '超标'}）"
    )

    if report.get("preference"):
        pref = report["preference"]
        rg = pref["rate_gap"]
        sg = pref["score_gap"]
        lines.append("-" * 78)
        lines.append("【新一轮独立参与组偏好差】（按组为独立单位，Student-t 区间）")
        lines.append(
            f"  偏好率差(新-旧) = {rg['preference_diff']:+.3f} "
            f"95%CI [{rg['ci95'][0]:+.3f}, {rg['ci95'][1]:+.3f}] "
            f"SE={rg['se']:.3f}  独立组={rg['n_groups']}"
        )
        lines.append(
            f"  喜好分差        = {sg['preference_diff']:+.2f} 分 "
            f"95%CI [{sg['ci95'][0]:+.2f}, {sg['ci95'][1]:+.2f}] "
            f"SE={sg['se']:.2f}  对比数={pref['n_contrasts']}"
        )
        for g in pref["groups"]:
            lines.append(
                f"    {g['group']:<12} 对比 {g['n_contrasts']:>4}  "
                f"偏好差 {g['preference_diff']:+.3f}  分差 {g['preference_score_gap']:+.2f}"
            )

    if report.get("reissues"):
        lines.append("-" * 78)
        lines.append("【瓶码重发 · 批次更换】")
        for r in report["reissues"]:
            lines.append(
                f"  码 {r['cup_code']}: {r['parent_round_id']}#{r['old_bottle_id']}"
                f"({r['old_batch_id']}) -> {r['new_round_id']}#{r['new_bottle_id']}"
                f"({r['new_batch_id']})  配方更换={r['recipe_changed']} "
                f"批次更换={r['batch_changed']}"
            )
    if report.get("verification"):
        v = report["verification"]
        lines.append(
            f"【独立真瓶验证】{v['bottle_id']} 批次 {v['batch_id']} "
            f"通过={v['passed']}  {v.get('detail', '')}"
        )
    if report.get("republish"):
        lines.append(f"【重新发布】已生成发布轮次 {report['republish']['new_round_id']}")

    lines.append("=" * 78)
    return "\n".join(lines)


def render_unblinding_html(report: dict[str, Any], title: str = "门店盲饮交换 · 揭盲页") -> str:
    """Standalone Chinese HTML page for the unblinding result."""
    if report.get("status") == "locked" or not report.get("ok", True):
        body = ["<h1>揭盲页未开放</h1>",
                "<p class='locked'>两边答卷尚未全部交齐，原配方保持密封。</p>",
                "<ul>"]
        for s, info in report.get("gate", {}).get("sides", {}).items():
            body.append(
                f"<li>{html.escape(report.get('stores', {}).get(s, s))}: "
                f"{info.get('n_answers', 0)} 份答卷，交齐={info.get('complete')}</li>"
            )
        body.append("</ul>")
        return _html_shell(title, "\n".join(body), locked=True)

    dec = report["decomposition"]
    rows = []
    for side in report["ordered_sides"]:
        t = report["side_tables"][side]
        std = report["standardized"][side]
        tier_rows = "".join(
            f"<tr><td>{html.escape(r['tier_cn'])}</td><td>{r['n_judges']}</td>"
            f"<td>{_pct(t['panel_weights_by_judges'].get(tier, 0))}</td>"
            f"<td>{r['n']}</td><td>{_pct(r['rate'])}</td></tr>"
            for tier, r in t["tiers"].items()
        )
        rows.append(
            f"<section><h2>{html.escape(t['display_name'])}</h2>"
            f"<p class='big'>原始辨认率 <b>{_pct(t['raw_recognition_rate'])}</b></p>"
            f"<table><thead><tr><th>资历</th><th>评委</th><th>构成</th>"
            f"<th>答卷</th><th>辨认率</th></tr></thead><tbody>{tier_rows}</tbody></table>"
            f"<p>统一构成后 <b>{_pct(std['equal_composition_rate'])}</b>"
            f"（SE {std['equal_composition_se'] * 100:.2f}pp）</p></section>"
        )

    per_tier = "".join(
        f"<tr><td>{html.escape(r['tier_cn'])}</td><td>{r['rate_diff'] * 100:+.2f}pp</td>"
        f"<td>{r['composition_contribution'] * 100:+.2f}pp</td>"
        f"<td>{r['skill_contribution'] * 100:+.2f}pp</td></tr>"
        for r in dec["per_tier"]
    )
    std_gap = report["standardized_gap_equal_composition"]
    ok2 = abs(std_gap) <= report["replay_tolerance"]
    pref_html = ""
    if report.get("preference"):
        pref = report["preference"]
        rg = pref["rate_gap"]
        grow = "".join(
            f"<tr><td>{html.escape(g['group'])}</td><td>{g['n_contrasts']}</td>"
            f"<td>{g['preference_diff']:+.3f}</td>"
            f"<td>{g['preference_score_gap']:+.2f}</td></tr>"
            for g in pref["groups"]
        )
        pref_html = (
            "<section><h2>新一轮 · 独立参与组偏好差与不确定度</h2>"
            f"<p>偏好率差 <b>{rg['preference_diff']:+.3f}</b>，"
            f"95% CI [{rg['ci95'][0]:+.3f}, {rg['ci95'][1]:+.3f}]，"
            f"独立组 {rg['n_groups']} 个</p>"
            "<table><thead><tr><th>独立组</th><th>对比数</th>"
            "<th>偏好率差</th><th>喜好分差</th></tr></thead>"
            f"<tbody>{grow}</tbody></table></section>"
        )

    reissue_html = ""
    if report.get("reissues"):
        items = "".join(
            f"<li>码 <code>{html.escape(r['cup_code'])}</code>："
            f"{html.escape(r['old_batch_id'])} → {html.escape(r['new_batch_id'])}"
            f"（实体瓶 {html.escape(r['old_bottle_id'])} → "
            f"{html.escape(r['new_bottle_id'])}）</li>"
            for r in report["reissues"]
        )
        v = report.get("verification")
        ver = (
            f"<p>独立真瓶验证：{html.escape(v['bottle_id'])} "
            f"{'通过' if v['passed'] else '未通过'} — {html.escape(v.get('detail', ''))}</p>"
            if v else ""
        )
        rep = (
            f"<p class='ok'>已重新发布：{html.escape(report['republish']['new_round_id'])}</p>"
            if report.get("republish") else ""
        )
        reissue_html = f"<section><h2>瓶码重发与批次更换</h2><ul>{items}</ul>{ver}{rep}</section>"

    body = f"""
<h1>{html.escape(title)}</h1>
<p class="meta">轮次 <code>{html.escape(report['round_id'])}</code> ·
{report['n_pairs']} 对样瓶 · {report['n_answers']} 份答卷 ·
映射成功 {report['mapping']['mapped_count']}/{report['mapping']['answer_count']}</p>
<div class="verdict {'ok' if dec['source'] in ('skill','equal') else 'warn'}">
  归因结论：{html.escape(dec['source_cn_full'])}<br>
  原始差 {dec['raw_gap'] * 100:+.2f}pp ＝ 构成效应 {dec['composition_effect'] * 100:+.2f}pp
  ＋ 组内技能效应 {dec['skill_effect'] * 100:+.2f}pp；
  同构成标准化差 {std_gap * 100:+.2f}pp（2pp 阈值：{'达标' if ok2 else '超标'}）
</div>
<div class="two-col">{''.join(rows)}</div>
<section><h2>差距分解（精确对称分解）</h2>
<table><thead><tr><th>资历层</th><th>辨认率差</th><th>构成贡献</th><th>技能贡献</th></tr></thead>
<tbody>{per_tier}</tbody></table></section>
{pref_html}
{reissue_html}
"""
    return _html_shell(title, body, locked=False)


def _html_shell(title: str, body: str, locked: bool) -> str:
    return f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title>
<style>
body{{font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;margin:0;background:#f5f6f8;color:#1f2430}}
header{{background:#1f3a5f;color:#fff;padding:18px 28px}}
main{{max-width:980px;margin:24px auto;padding:0 16px}}
section{{background:#fff;border-radius:10px;padding:18px 22px;margin:16px 0;box-shadow:0 1px 3px rgba(0,0,0,.08)}}
h1{{margin:0;font-size:22px}} h2{{font-size:17px;margin-top:0;color:#1f3a5f}}
table{{border-collapse:collapse;width:100%;font-size:14px;margin:8px 0}}
th,td{{border:1px solid #e3e6ec;padding:6px 10px;text-align:left}}
th{{background:#eef2f8}}
.verdict{{border-radius:10px;padding:16px 20px;margin:16px 0;font-size:15px;line-height:1.7}}
.verdict.ok{{background:#e7f6ec;border:1px solid #b7e0c4}}
.verdict.warn{{background:#fdf3e3;border:1px solid #f0d3a3}}
.locked{{color:#8a4b00;font-weight:600}}
.two-col{{display:grid;grid-template-columns:1fr 1fr;gap:16px}}
.big{{font-size:16px}} .meta{{color:#5b6472;font-size:13px}}
code{{background:#eef2f8;padding:1px 6px;border-radius:4px}}
.ok{{color:#1a7f37;font-weight:600}}
@media(max-width:760px){{.two-col{{grid-template-columns:1fr}}}}
</style></head><body>
<header><h1>{html.escape(title)}</h1></header>
<main>{body}</main></body></html>
"""
