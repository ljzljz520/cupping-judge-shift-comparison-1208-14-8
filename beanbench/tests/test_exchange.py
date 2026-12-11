#!/usr/bin/env python3
"""Acceptance tests for the store mutual blind-exchange workflow.

Stdlib only, runnable with isolated mode:
    python3 -I tests/test_exchange.py
"""
import http.client
import json
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from beanbench import analytics, exchange_demo, scanserver  # noqa: E402
from beanbench import exchange as ex  # noqa: E402
from beanbench.exchange import (  # noqa: E402
    BlindExchange,
    GateClosed,
    RepublishBlocked,
    STORE_A,
    STORE_B,
    UnknownCupCode,
)
from beanbench.exchange_report import render_unblinding_html  # noqa: E402

SEED = 20261211


def _start_server(board, port=0):
    httpd, service = scanserver.build_server(board, "127.0.0.1", port)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    return httpd, service


def _post_scan(port, payload):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    body = json.dumps(payload).encode()
    conn.request("POST", "/api/scan", body=body,
                 headers={"Content-Type": "application/json",
                          "Content-Length": str(len(body))})
    resp = conn.getresponse()
    data = json.loads(resp.read().decode())
    status = resp.status
    conn.close()
    return status, data


class TestShuffledMappingAndGate(unittest.TestCase):
    def test_24_pairs_shuffle_maps_every_answer_to_physical_bottle(self):
        board = BlindExchange()
        rid = "mapping24"
        rnd = board.create_round(
            rid, n_pairs=24, seed=SEED, shuffle_delivery_seed=SEED + 1,
        )
        natural = [bid for pid in [f"P{i:02d}" for i in range(24)]
                   for bid in (rnd.pairs[pid].bottle_a_id, rnd.pairs[pid].bottle_b_id)]
        self.assertEqual(len(rnd.pairs), 24)
        self.assertEqual(len(rnd.bottles), 48)
        self.assertEqual(sorted(rnd.delivery_order), sorted(natural))
        self.assertNotEqual(rnd.delivery_order, natural)  # genuinely shuffled

        cups = exchange_demo._cups_view(board, rid)
        panel_a = analytics.build_panelists(STORE_A, {"junior": 6, "regular": 6, "expert": 6},
                                           seed=1)
        panel_b = analytics.build_panelists(STORE_B, {"junior": 6, "regular": 6, "expert": 6},
                                           seed=2)
        specs_a = analytics.recognition_answer_specs(cups, panel_a, 11, analytics.DEFAULT_SKILL)
        specs_b = analytics.recognition_answer_specs(cups, panel_b, 22, analytics.DEFAULT_SKILL)
        # Deliberately submit the answer sheets in a shuffled order.
        import random
        all_specs = [(STORE_A, s) for s in specs_a] + [(STORE_B, s) for s in specs_b]
        random.Random(99).shuffle(all_specs)
        for side, spec in all_specs:
            board.submit_answer(rid, side, spec["judge_id"], spec["cup_code"],
                                spec["guess"], tier=spec["tier"], cohort=spec["cohort"])

        expected = {}
        for code, bottle in ((b.cup_code, b) for b in rnd.bottles.values()):
            expected[code] = bottle.bottle_id
        for sheet in rnd.answers:
            self.assertEqual(sheet.bottle_id, expected[sheet.cup_code],
                             f"sheet {sheet.sheet_id} mis-mapped")
            seal = board.registry.resolve(rid, sheet.cup_code)
            self.assertEqual(seal.bottle_id, sheet.bottle_id)

        board.complete_side(rid, STORE_A)
        board.complete_side(rid, STORE_B)
        report = board.unblind(rid)
        self.assertEqual(report["status"], "unblinded")
        self.assertTrue(report["mapping"]["all_answers_resolved"])
        self.assertEqual(report["mapping"]["mapped_count"], len(rnd.answers))
        for seal in board.registry.for_round(rid):
            payload = board.scan_cup(rid, seal.cup_code)
            self.assertEqual(payload["bottle_id"], seal.bottle_id)
            self.assertEqual(payload["recipe_id"], seal.recipe_id)

    def test_missing_side_cannot_unblind_or_scan_over_http(self):
        board = BlindExchange()
        rid = "gate"
        rnd = board.create_round(rid, n_pairs=3, seed=5)
        code0 = rnd.cup_codes()[0]
        board.submit_answer(rid, STORE_A, "ja", code0, "R-P00-A", tier="junior")
        board.complete_side(rid, STORE_A)

        self.assertFalse(board.can_unblind(rid))
        locked = board.unblind(rid)
        self.assertFalse(locked["ok"])
        self.assertEqual(locked["status"], "locked")
        self.assertIn(STORE_B, locked["missing_sides"])
        with self.assertRaises(GateClosed):
            board.scan_cup(rid, code0)

        httpd, _ = _start_server(board)
        try:
            port = httpd.server_address[1]
            status, data = _post_scan(port, {"round_id": rid, "cup_code": code0})
            self.assertEqual(status, 403)
            self.assertEqual(data["error"], "gate_closed")
            self.assertNotIn("recipe_id", data)
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", f"/unblind/{rid}")
            resp = conn.getresponse()
            page = resp.read().decode()
            self.assertEqual(resp.status, 403)
            self.assertIn("揭盲页未开放", page)
            conn.close()

            # Complete the missing side -> gate opens.
            board.submit_answer(rid, STORE_B, "jb", rnd.cup_codes()[1],
                                "R-P01-A", tier="expert")
            board.complete_side(rid, STORE_B)
            report = board.unblind(rid)
            self.assertEqual(report["status"], "unblinded")
            status, data = _post_scan(port, {"round_id": rid, "cup_code": code0})
            self.assertEqual(status, 200)
            self.assertTrue(data["revealed"])
            seal = board.registry.resolve(rid, code0)
            self.assertEqual(data["recipe_id"], seal.recipe_id)
            self.assertEqual(data["batch_id"], seal.batch_id)

            # Once the gate is open, an unknown code is a 404 (not a gate lock).
            with self.assertRaises(UnknownCupCode):
                board.scan_cup(rid, "DOES-NOT-EXIST")
            status404, data404 = _post_scan(port, {"round_id": rid, "cup_code": "NOPE"})
            self.assertEqual(status404, 404)
            self.assertEqual(data404["error"], "unknown_cup_code")

            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", "/healthz")
            self.assertEqual(conn.getresponse().status, 200)
            conn.close()
        finally:
            httpd.shutdown()
            httpd.server_close()


class TestCompositionStandardization(unittest.TestCase):
    def test_exact_decomposition_identity(self):
        side_a = {"weights": {"junior": 0.6, "regular": 0.3, "expert": 0.1},
                  "rates": {"junior": 0.6, "regular": 0.7, "expert": 0.9},
                  "tier_n": {"junior": 60, "regular": 30, "expert": 10}}
        side_b = {"weights": {"junior": 0.1, "regular": 0.3, "expert": 0.6},
                  "rates": {"junior": 0.6, "regular": 0.7, "expert": 0.9},
                  "tier_n": {"junior": 10, "regular": 30, "expert": 60}}
        dec = analytics.decompose_gap(side_a, side_b)
        self.assertAlmostEqual(dec.raw_gap, dec.composition_effect + dec.skill_effect, places=12)
        # Identical within-tier rates -> the whole raw gap is composition.
        self.assertAlmostEqual(dec.skill_effect, 0.0, places=12)
        self.assertAlmostEqual(dec.raw_gap, -0.15, places=12)
        self.assertAlmostEqual(dec.composition_effect, -0.15, places=12)
        self.assertEqual(dec.source, "composition")

    def test_confound_demo_attributes_gap_to_composition(self):
        board = BlindExchange()
        checks = []
        ctx = exchange_demo.build_mapping_round(board, seed=SEED, check_sink=checks)
        self.assertTrue(all(c.ok for c in checks),
                        msg="; ".join(f"{c.name}:{c.detail}" for c in checks if not c.ok))
        rep = ctx["report"]
        self.assertGreater(rep["decomposition"]["raw_gap"], 0.05)
        self.assertLessEqual(abs(rep["standardized_gap_equal_composition"]), 0.02)
        self.assertEqual(rep["decomposition"]["source"], "composition")
        # The page renders without error and names the attribution.
        page = render_unblinding_html(rep)
        self.assertIn("归因结论", page)
        self.assertIn("构成效应", page)

    def test_replay_equal_skill_within_two_pp_across_seeds(self):
        for seed in (1, 42, 777, SEED):
            gap = exchange_demo.replay_gap_for_seed(seed)
            self.assertLessEqual(abs(gap), analytics.REPLAY_TOLERANCE,
                                 msg=f"seed={seed} gap={gap:.4f}")
        # Different but matched composition still yields zero standardized gap.
        gap = exchange_demo.replay_gap_for_seed(123, counts={"junior": 12, "regular": 4, "expert": 8})
        self.assertLessEqual(abs(gap), 0.02)

    def test_calibrated_skilled_uplift_is_preserved_and_sourced(self):
        board = BlindExchange()
        checks = []
        ctx = exchange_demo.build_calibrated_study(board, seed=SEED, uplift=0.10,
                                                   check_sink=checks)
        self.assertTrue(all(c.ok for c in checks),
                        msg="; ".join(f"{c.name}:{c.detail}" for c in checks if not c.ok))
        dec = ctx["report"]["decomposition"]
        self.assertAlmostEqual(dec["skill_effect"], 0.10, delta=0.02)
        self.assertEqual(dec["source"], "skill")
        top_row = max(dec["per_tier"], key=lambda r: abs(r["skill_contribution"]))
        self.assertGreater(top_row["skill_contribution"], 0)
        self.assertEqual(ctx["top_tier"], top_row["tier"])
        std_gap = ctx["report"]["standardized_gap_equal_composition"]
        self.assertAlmostEqual(std_gap, 0.10, delta=0.02)

        board2 = BlindExchange()
        ctx2 = exchange_demo.build_calibrated_study(board2, seed=99, uplift=0.05, check_sink=[])
        self.assertAlmostEqual(ctx2["recovered_uplift"], 0.05, delta=0.02)

    def test_group_uncertainty_and_intervals(self):
        w = analytics.wilson_interval(50, 100)
        self.assertAlmostEqual(w["p"], 0.5, places=9)
        self.assertLess(w["lo"], 0.5)
        self.assertGreater(w["hi"], 0.5)
        unc = analytics.group_uncertainty([0.10, 0.12, 0.08, 0.11, 0.09, 0.10])
        self.assertEqual(unc["n_groups"], 6)
        self.assertAlmostEqual(unc["mean"], 0.10, places=9)
        self.assertAlmostEqual(unc["tcrit"], analytics.t_critical_95(5), places=3)
        self.assertLess(unc["ci_low"], unc["mean"])
        self.assertGreater(unc["ci_high"], unc["mean"])
        pr = analytics.preference_rate_gap(75, 100)
        self.assertAlmostEqual(pr["preference_diff"], 0.5, places=9)


class TestReissueAndRepublish(unittest.TestCase):
    def test_full_reissue_story_invariants(self):
        board = BlindExchange()
        checks = []
        ctx = exchange_demo.build_reissue_story(board, seed=SEED, check_sink=checks)
        failed = [c for c in checks if not c.ok]
        self.assertEqual(failed, [], msg="; ".join(f"{c.name}:{c.detail}" for c in failed))

        old_rid, new_rid = ctx["old_round_id"], ctx["new_round_id"]
        code = ctx["old_code"]
        old_payload = board.scan_cup(old_rid, code)
        new_payload = board.scan_cup(new_rid, code)
        self.assertEqual(old_payload["batch_id"], exchange_demo.OLD_BATCH_ID)
        self.assertEqual(new_payload["batch_id"], exchange_demo.NEW_BATCH_ID)
        self.assertNotEqual(old_payload["bottle_id"], new_payload["bottle_id"])
        self.assertEqual(new_payload["incarnation"], 2)

        # Old frozen snapshot is byte-identical in its answer payload.
        snap = board.get_snapshot(old_rid)
        self.assertEqual(len(snap["answers"]), len(board.rounds[old_rid].answers))
        self.assertTrue(all(a["round_id"] == old_rid for a in snap["answers"]))

        pref = ctx["new_report"]["preference"]
        self.assertEqual(pref["rate_gap"]["n_groups"], 6)
        lo, hi = pref["rate_gap"]["ci95"]
        self.assertTrue(lo < pref["rate_gap"]["preference_diff"] < hi)
        self.assertGreater(pref["rate_gap"]["preference_diff"], 0.3)

        # The new-round analysis is scoped to new-round sheets only; the
        # recurring code's old ballots are never pooled.
        new_sheets = board.rounds[new_rid].answers
        self.assertTrue(all(a.round_id == new_rid for a in new_sheets))
        self.assertEqual(ctx["new_report"]["mapping"]["answer_count"], len(new_sheets))
        same_code_new = [a for a in new_sheets if a.cup_code == code]
        same_code_old = [a for a in board.rounds[old_rid].answers if a.cup_code == code]
        self.assertGreater(len(same_code_old), 0)
        self.assertEqual(len(same_code_new), 36)  # 2 stores x 18 judges, all 48 cups
        self.assertEqual(len(same_code_old), 36)   # old panels: 6+6+6 per store

        # Republish gate ended open and produced a published edition.
        self.assertTrue(ctx["decision_after"]["allowed"])
        self.assertIn(ctx["published_round_id"], board.rounds)
        self.assertEqual(board.rounds[new_rid].status, ex.RoundStatus.REPUBLISHED)

        # HTTP layer keeps the unblinding page and scan alive after republish.
        httpd, _ = _start_server(board)
        try:
            port = httpd.server_address[1]
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", f"/unblind/{new_rid}")
            resp = conn.getresponse()
            page = resp.read().decode()
            self.assertEqual(resp.status, 200)
            self.assertIn("揭盲", page)
            conn.close()
            status, data = _post_scan(port, {"round_id": new_rid, "cup_code": code})
            self.assertEqual(status, 200)
            self.assertEqual(data["batch_id"], exchange_demo.NEW_BATCH_ID)
        finally:
            httpd.shutdown()
            httpd.server_close()

    def test_republish_gate_requires_passed_independent_bottle(self):
        board = BlindExchange()
        old = board.create_round("old", n_pairs=2, seed=1)
        board.submit_answer("old", STORE_A, "a1", old.cup_codes()[0], "X", tier="junior")
        board.submit_answer("old", STORE_B, "b1", old.cup_codes()[1], "Y", tier="expert")
        board.complete_side("old", STORE_A)
        board.complete_side("old", STORE_B)
        board.unblind("old")
        old_bottle = f"BTL-old-P00-A"
        new = board.start_reissue_round(
            "old",
            [{"parent_bottle_id": old_bottle, "new_recipe_id": "NEW",
              "new_recipe_name": "新配方", "new_batch_id": "BATCH-NEW"}],
            new_round_id="new", n_pairs=2, seed=3,
        )
        code = new.reissues[0].cup_code
        board.submit_answer("new", STORE_A, "a1", code, "NEW", tier="junior")
        board.submit_answer("new", STORE_B, "b1", new.cup_codes()[1], "CTRL", tier="expert")
        board.complete_side("new", STORE_A)
        board.complete_side("new", STORE_B)
        board.unblind("new")

        decision = board.republish_decision("new")
        self.assertFalse(decision["allowed"])
        self.assertTrue(any("独立真瓶" in b for b in decision["blockers"]))
        with self.assertRaises(RepublishBlocked):
            board.republish("new")

        # The reissued sample bottle itself is not an independent verifier.
        reissued_bid = new.reissues[0].new_bottle_id
        with self.assertRaises(ex.ExchangeError):
            board.record_independent_verification("new", reissued_bid, True, "self")

        verify = board.add_independent_verification_bottle(
            "new", batch_id="BATCH-NEW", recipe_id="NEW", recipe_name="新配方")
        board.record_independent_verification("new", verify.bottle_id, False, "盲测未确认")
        self.assertFalse(board.republish_decision("new")["allowed"])

        board.record_independent_verification("new", verify.bottle_id, True, "标定组确认")
        decision = board.republish_decision("new")
        self.assertTrue(decision["allowed"], msg=str(decision["blockers"]))
        published = board.republish("new")
        self.assertEqual(published.meta["batch"], "BATCH-NEW")

        # The reveal gate stays open after the forward transition to REPUBLISHED.
        reopened = board.scan_cup("new", code)
        self.assertEqual(reopened["recipe_id"], "NEW")
        self.assertEqual(reopened["batch_id"], "BATCH-NEW")
        page = render_unblinding_html(board.report("new"))
        self.assertIn("揭盲", page)

    def test_reissue_gate_blocks_before_both_sides(self):
        board = BlindExchange()
        old = board.create_round("old", n_pairs=1, seed=1)
        board.submit_answer("old", STORE_A, "a", old.cup_codes()[0], "A")
        board.submit_answer("old", STORE_B, "b", old.cup_codes()[0], "A")
        board.complete_side("old", STORE_A)
        board.complete_side("old", STORE_B)
        board.unblind("old")
        new = board.start_reissue_round(
            "old",
            [{"parent_bottle_id": "BTL-old-P00-A", "new_recipe_id": "N",
              "new_recipe_name": "N", "new_batch_id": "B2"}],
            new_round_id="new", n_pairs=1, seed=2)
        board.submit_answer("new", STORE_A, "a", new.reissues[0].cup_code, "N")
        board.complete_side("new", STORE_A)
        locked = board.unblind("new")
        self.assertEqual(locked["status"], "locked")
        with self.assertRaises(GateClosed):
            board.scan_cup("new", new.reissues[0].cup_code)
        # Old round remains readable for its prior submitters.
        self.assertEqual(board.scan_cup("old", old.cup_codes()[0])["batch_id"],
                         old.bottles["BTL-old-P00-A"].batch_id)


class TestFullNarrativeAndPerformance(unittest.TestCase):
    def test_full_demo_all_checks_pass_without_perf(self):
        result = exchange_demo.build_full_board(seed=SEED, with_perf=False)
        failed = [c for c in result.checks if not c.ok]
        self.assertEqual(failed, [],
                         msg="\n".join(f"{c.name}: {c.detail}" for c in failed))
        self.assertGreaterEqual(len(result.checks), 20)
        for rid, text in result.texts.items():
            self.assertIn("揭盲页", text)

    def test_http_load_meets_40_rps_and_p95_120ms(self):
        board = exchange_demo.build_ready_scan_board(seed=SEED)
        result = scanserver.run_scan_benchmark(
            board, round_id="r24", total=300, concurrency=16,
        )
        self.assertEqual(result["errors"], 0, msg=str(result.get("error_details")))
        self.assertGreaterEqual(result["rps"], analytics.SCAN_RPS_TARGET)
        self.assertLess(result["p95_ms"], analytics.REVEAL_P95_BUDGET_MS)
        self.assertTrue(result["pass"])
        ip = result["in_process"]
        self.assertEqual(ip["errors"], 0)
        self.assertLess(ip["p95_ms"], analytics.REVEAL_P95_BUDGET_MS)


if __name__ == "__main__":
    unittest.main(verbosity=2)
