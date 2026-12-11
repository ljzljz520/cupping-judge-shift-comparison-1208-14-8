"""Acceptance-style unit tests (stdlib only, runnable with -I).

Run from the beanbench/ directory:
    python3 -I tests/test_beanbench.py
"""
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from beanbench import data, kernel, retest  # noqa: E402

N = 150_000
SEED = 424242
TMP = os.path.join(os.path.dirname(os.path.abspath(__file__)), "tmp")


def write(name, **kw):
    sc = data.Scenario(name, N, 60, 12, kw.get("swap", False),
                       kw.get("strong", False), kw.get("dupes", 0.0),
                       kw.get("seed", SEED))
    path = os.path.join(TMP, name + ".bin")
    data.write_dataset(path, sc)
    return path


class BeanBenchTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.makedirs(TMP, exist_ok=True)
        kernel.build()
        cls.base = write("base")
        cls.swap = write("swap", swap=True)
        cls.strong = write("strong", strong=True)
        cls.dupes = write("dupes", dupes=0.15)

    def test_reconstructs_sealed_truth(self):
        r = kernel.estimate(self.base, threads=2)
        truth = data.sealed_truth(False)
        self.assertLess(abs(r["overall"]["gap"] - truth["overall_gap"]), 0.05)
        for row, t in zip(r["shifts"], truth["shifts"]):
            self.assertLess(abs(row["gap"] - t["gap"]), 0.05)

    def test_seat_swap_invariant(self):
        a = kernel.estimate(self.base, threads=2)
        b = kernel.estimate(self.swap, threads=2)
        self.assertLess(abs(a["overall"]["gap"] - b["overall"]["gap"]), 0.05)
        for ra, rb in zip(a["shifts"], b["shifts"]):
            self.assertLess(abs(ra["gap"] - rb["gap"]), 0.05)

    def test_real_bean_change_flags_evening(self):
        base = retest.reevaluate(self.base)
        strong = retest.reevaluate(self.strong)
        flags = {f["shift"]: f for f in retest.compare(base, strong)}
        self.assertTrue(flags["evening"]["affected"])
        self.assertFalse(flags["morning"]["affected"])
        recovered = -flags["evening"]["delta"]
        self.assertLess(abs(recovered - data.STRONG_BEAN_UPLIFT), 0.2)

    def test_python_and_c_engines_agree(self):
        c = kernel.estimate(self.strong, threads=2)
        py = retest.reevaluate(self.strong)
        c_ev = next(s for s in c["shifts"] if s["shift"] == "evening")
        py_ev = next(s for s in py["shifts"] if s["shift"] == "evening")
        self.assertLess(abs(c_ev["gap"] - py_ev["gap"]), 0.02)

    def test_duplicates_change_nothing(self):
        clean = kernel.estimate(self.base, threads=2)
        duped = kernel.estimate(self.dupes, threads=2)
        self.assertEqual(duped["n_pairs"], clean["n_pairs"])
        self.assertEqual(duped["n_duplicates"], int(N * 0.15))
        self.assertEqual(duped["overall"]["gap"], clean["overall"]["gap"])

    def test_thread_count_invariant(self):
        r1 = kernel.estimate(self.dupes, threads=1)
        r2 = kernel.estimate(self.dupes, threads=2)
        self.assertEqual(r1["n_pairs"], r2["n_pairs"])
        self.assertEqual(r1["n_duplicates"], r2["n_duplicates"])
        self.assertEqual(r1["overall"]["gap"], r2["overall"]["gap"])

    def test_record_layout(self):
        self.assertEqual(data.RECORD_SIZE, 28)
        blob, _ = data.generate(
            data.Scenario("layout", 10, 4, 2, False, False, 0.0, 1)
        )
        self.assertEqual(len(blob), 10 * 28)


if __name__ == "__main__":
    unittest.main(verbosity=2)
