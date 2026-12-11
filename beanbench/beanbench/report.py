"""Layered comparison report: overall -> shift -> single judge."""
from __future__ import annotations

from .data import EVENING, MORNING

SHIFT_CN = {MORNING: "早班", EVENING: "晚班"}
SHIFT_ORDER = {"morning": 0, "evening": 1}


def _line(label: str, row: dict) -> str:
    return (
        f"{label:<10} n={row['n']:>8,}  A-B 分差={row['gap']:+.4f}"
        f"  (SE={row['se']:.4f})  首杯席位偏倚={row.get('seat_bias', 0.0):+.4f}"
    )


def render_report(result: dict, truth: dict | None = None,
                  judge_limit: int | None = None) -> str:
    lines = []
    o = result["overall"]
    lines.append("=" * 78)
    lines.append("豆样比较台 · 分层盲杯报告")
    lines.append(
        f"有效票={result['n_pairs']:,}  重复票已剔除={result['n_duplicates']:,}"
        f"  引擎线程={result.get('threads', '-')}"
    )
    lines.append("-" * 78)
    lines.append(
        f"{'总体(班次等权)':<10} n={o['n']:>8,}  A-B 分差={o['gap']:+.4f}"
        f"  (SE={o.get('se', 0.0):.4f})"
    )
    if truth:
        lines.append(
            f"{'封存纸票真值':<10} {'':>8}  A-B 分差={truth['overall_gap']:+.4f}"
            f"  偏差={abs(o['gap'] - truth['overall_gap']):.4f}"
        )

    lines.append("")
    lines.append("第一层 · 按早晚班展开")
    truth_by_shift = {}
    if truth:
        for s in truth["shifts"]:
            key = "morning" if s["shift"] == MORNING else "evening"
            truth_by_shift[key] = s
    for row in sorted(result["shifts"], key=lambda r: SHIFT_ORDER[r["shift"]]):
        cn = "早班" if row["shift"] == "morning" else "晚班"
        lines.append(_line(cn, row))
        if row["shift"] in truth_by_shift:
            t = truth_by_shift[row["shift"]]
            lines.append(
                f"{'  纸票真值':<10} {'':>8}  A-B 分差={t['gap']:+.4f}"
                f"  偏差={abs(row['gap'] - t['gap']):.4f}"
                + ("  ★真换豆受影响班次" if t["affected"] else "")
            )

    lines.append("")
    lines.append("第二层 · 单个评委展开")
    judges = result["judges"]
    if judge_limit:
        head = judges[: max(judge_limit // 2, 1)]
        tail = judges[-max(judge_limit // 2, 1):]
        shown = head + [None] + tail
    else:
        shown = judges
    for row in shown:
        if row is None:
            lines.append(f"  ... ({len(judges) - len(shown) + 1} 名评委省略) ...")
            continue
        shift_cn = "早" if row["judge_id"] < 1000 else "晚"
        lines.append(
            f"  [{shift_cn}] 评委#{row['judge_id']:<5} n={row['n']:>5,}  "
            f"A-B={row['gap']:+.4f} (SE={row['se']:.4f}) "
            f"席位偏倚={row.get('seat_bias', 0.0):+.4f}"
        )
    lines.append("=" * 78)
    return "\n".join(lines)


def render_change_flags(flags: list[dict], expected_uplift: float) -> str:
    lines = ["", "真换豆核验 · 独立复评逐班对比"]
    for f in flags:
        cn = "早班" if f["shift"] == "morning" else "晚班"
        tag = "受影响" if f["affected"] else "未受影响"
        lines.append(
            f"  {cn}: {f['gap_before']:+.4f} -> {f['gap_after']:+.4f}"
            f"  变化={f['delta']:+.4f} (噪声 SE={f['noise_se']:.4f}) [{tag}]"
        )
    evening = next(f for f in flags if f["shift"] == "evening")
    lines.append(
        f"  晚班独立复评增幅={-evening['delta']:+.4f}，"
        f"复评实验预期增幅={expected_uplift:+.4f}，"
        f"差={abs(-evening['delta'] - expected_uplift):.4f}"
    )
    return "\n".join(lines)
