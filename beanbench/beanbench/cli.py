"""Bean bench command line interface."""
from __future__ import annotations

import argparse
import json
import os
import sys
import time

from . import data, kernel, report, retest

DATA_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "data")


def _scenario(args: argparse.Namespace) -> data.Scenario:
    return data.Scenario(
        name=args.name,
        n_pairs=args.pairs,
        morning_judges=args.morning_judges,
        evening_judges=args.evening_judges,
        swap_seats=args.swap_seats,
        evening_strong_bean=args.strong_bean,
        dup_fraction=args.dupes,
        seed=args.seed,
    )


def cmd_generate(args: argparse.Namespace) -> int:
    path = os.path.join(DATA_DIR, args.name + ".bin")
    truth = data.write_dataset(path, _scenario(args))
    print(f"已写出 {truth['n_written']:,} 张票（含重复 {truth['n_duplicates']:,}）-> {path}")
    print(json.dumps(truth, ensure_ascii=False, indent=2))
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    result = kernel.estimate(args.tickets, threads=args.threads)
    truth = data.read_truth_sidecar(args.tickets)
    print(report.render_report(result, truth, judge_limit=args.judges))
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


def cmd_benchmark(args: argparse.Namespace) -> int:
    path = os.path.join(DATA_DIR, "sealed.bin")
    if not os.path.exists(path):
        data.write_dataset(path, data.DEFAULT_SCENARIO)
    kernel.build()

    t0 = time.perf_counter()
    result = kernel.estimate(path, threads=2)
    dual = time.perf_counter() - t0

    t0 = time.perf_counter()
    single = kernel.estimate(path, threads=1)
    solo = time.perf_counter() - t0

    print(f"票数: {result['n_pairs']:,} 对")
    print(f"双核耗时: {dual:.3f} s（预算 1.2 s）-> {'达标' if dual <= 1.2 else '超标'}")
    print(f"单核耗时: {solo:.3f} s，加速比: {solo / dual:.2f}x")
    print(f"内核自计时: {result['kernel_seconds']:.3f} s")
    print(f"总体 A-B 分差: {result['overall']['gap']:+.4f}")
    return 0 if dual <= 1.2 else 1


def cmd_acceptance(args: argparse.Namespace) -> int:
    """End-to-end acceptance: seat swap, real bean, duplicates, timing."""
    base = data.Scenario("accept_base", args.pairs, 240, 40,
                         False, False, 0.0, args.seed)
    swapped = data.Scenario("accept_swap", args.pairs, 240, 40,
                            True, False, 0.0, args.seed)
    strong = data.Scenario("accept_strong", args.pairs, 240, 40,
                           False, True, 0.0, args.seed)
    duped = data.Scenario("accept_dupes", args.pairs, 240, 40,
                          False, False, 0.10, args.seed)
    independent = data.Scenario("accept_retest", 400_000, 240, 40,
                                False, True, 0.0, args.seed + 777)

    paths = {}
    for sc in (base, swapped, strong, duped, independent):
        p = os.path.join(DATA_DIR, sc.name + ".bin")
        data.write_dataset(p, sc)
        paths[sc.name] = p

    r_base = kernel.estimate(paths["accept_base"], threads=2)
    r_swap = kernel.estimate(paths["accept_swap"], threads=2)
    r_strong = kernel.estimate(paths["accept_strong"], threads=2)
    r_dupes = kernel.estimate(paths["accept_dupes"], threads=2)

    truth_base = data.sealed_truth(False)
    truth_strong = data.sealed_truth(True)

    checks = []

    def check(name: str, ok: bool, detail: str) -> None:
        checks.append((name, ok, detail))

    # 1. Sealed-ticket reconstruction within 0.05.
    err = abs(r_base["overall"]["gap"] - truth_base["overall_gap"])
    check("纸票重算误差 < 0.05", err < 0.05, f"误差={err:.4f}")
    for row, t in zip(r_base["shifts"], truth_base["shifts"]):
        e = abs(row["gap"] - t["gap"])
        check(f"{row['shift']} 班次误差 < 0.05", e < 0.05, f"误差={e:.4f}")

    # 2. Seat arrangement swap: flavour unchanged => same gap within 0.05.
    seat_delta = abs(r_swap["overall"]["gap"] - r_base["overall"]["gap"])
    check("席位对调后分差不变 (<0.05)", seat_delta < 0.05,
          f"漂移={seat_delta:.4f}")
    for a, b in zip(r_base["shifts"], r_swap["shifts"]):
        d = abs(a["gap"] - b["gap"])
        check(f"{a['shift']} 席位对调漂移 < 0.05", d < 0.05, f"漂移={d:.4f}")

    # 3. Real evening bean swap: recover the independent-retest uplift and
    #    mark the affected shift.
    py_base = retest.reevaluate(paths["accept_base"])
    py_strong = retest.reevaluate(paths["accept_strong"])
    flags = retest.compare(py_base, py_strong)
    py_independent = retest.reevaluate(paths["accept_retest"])
    ind_flags = retest.compare(py_base, py_independent)
    evening_flag = next(f for f in flags if f["shift"] == "evening")
    morning_flag = next(f for f in flags if f["shift"] == "morning")
    ind_evening = next(f for f in ind_flags if f["shift"] == "evening")
    uplift_err = abs(-evening_flag["delta"] - data.STRONG_BEAN_UPLIFT)
    check("晚班找回真换豆增幅 (容差 0.15)", uplift_err < 0.15,
          f"实测增幅={-evening_flag['delta']:.4f} 预期={data.STRONG_BEAN_UPLIFT}")
    check("晚班被标记为受影响", evening_flag["affected"], str(evening_flag["affected"]))
    check("早班未受影响", not morning_flag["affected"],
          f"早班变化={morning_flag['delta']:.4f}")
    check("独立复评同向检出晚班增幅", ind_evening["affected"],
          f"独立复评增幅={-ind_evening['delta']:.4f}")
    # C kernel agrees with the Python retest on the strong-bean scenario.
    c_evening = next(s for s in r_strong["shifts"] if s["shift"] == "evening")
    py_evening = next(s for s in py_strong["shifts"] if s["shift"] == "evening")
    check("C 内核与 Python 复评一致 (<0.02)",
          abs(c_evening["gap"] - py_evening["gap"]) < 0.02,
          f"差={abs(c_evening['gap'] - py_evening['gap']):.4f}")
    check("晚班分差对齐含增幅的纸票真值 (<0.05)",
          abs(c_evening["gap"] - next(
              s for s in truth_strong["shifts"] if s["shift"] == data.EVENING)["gap"]) < 0.05,
          f"值={c_evening['gap']:.4f}")

    # 4. Duplicate resubmissions cannot manufacture improvement.
    same = (
        r_dupes["n_pairs"] == r_base["n_pairs"]
        and r_dupes["n_duplicates"] == base.n_pairs // 10
        and abs(r_dupes["overall"]["gap"] - r_base["overall"]["gap"]) < 1e-12
    )
    check("重复票剔除后结果完全不变", same,
          f"唯一票={r_dupes['n_pairs']} 重复={r_dupes['n_duplicates']} "
          f"分差漂移={abs(r_dupes['overall']['gap'] - r_base['overall']['gap']):.2e}")

    # 5. Dual-core timing over 1.2M pairs within 1.2 s.
    t0 = time.perf_counter()
    r_timed = kernel.estimate(paths["accept_base"], threads=2)
    elapsed = time.perf_counter() - t0
    check("双核 120 万对耗时 < 1.2 s", elapsed < 1.2,
          f"{elapsed:.3f} s（内核 {r_timed['kernel_seconds']:.3f} s）")

    width = max(len(c[0]) for c in checks)
    passed = 0
    for name, ok, detail in checks:
        passed += ok
        print(f"[{'PASS' if ok else 'FAIL'}] {name.ljust(width)}  {detail}")
    print(f"\n{passed}/{len(checks)} 项通过")
    print(report.render_report(r_base, truth_base, judge_limit=4))
    print(report.render_change_flags(flags, data.STRONG_BEAN_UPLIFT))
    return 0 if passed == len(checks) else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="beanbench", description="豆样比较台")
    sub = parser.add_subparsers(dest="cmd", required=True)

    g = sub.add_parser("generate", help="生成盲杯数据")
    g.add_argument("--name", default="sealed")
    g.add_argument("--pairs", type=int, default=1_200_000)
    g.add_argument("--morning-judges", type=int, default=240)
    g.add_argument("--evening-judges", type=int, default=40)
    g.add_argument("--swap-seats", action="store_true")
    g.add_argument("--strong-bean", action="store_true")
    g.add_argument("--dupes", type=float, default=0.0)
    g.add_argument("--seed", type=int, default=20261211)
    g.set_defaults(func=cmd_generate)

    r = sub.add_parser("report", help="分层报告")
    r.add_argument("tickets")
    r.add_argument("--threads", type=int, default=2)
    r.add_argument("--judges", type=int, default=10)
    r.add_argument("--json", action="store_true")
    r.set_defaults(func=cmd_report)

    b = sub.add_parser("benchmark", help="双核性能基准")
    b.set_defaults(func=cmd_benchmark)

    a = sub.add_parser("acceptance", help="全套验收")
    a.add_argument("--pairs", type=int, default=1_200_000)
    a.add_argument("--seed", type=int, default=20261211)
    a.set_defaults(func=cmd_acceptance)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
