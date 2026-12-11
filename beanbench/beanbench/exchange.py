"""Store-to-store blind tasting exchange workflow.

Two stores bottle samples and mail them to each other.  Tasters only ever see
an anonymous cup code and write a recipe judgment (an answer sheet).  The
original recipe / batch binding stays sealed in the :class:`SealedRegistry`
until **both** participating sides have submitted complete answer sets; a side
that has not finished can never open the reveal.

The module also implements the bottle-code reissue flow: a reused cup code in
a new round is a new incarnation bound to a new physical bottle and a changed
recipe batch.  Old rounds and their answer sheets stay frozen; the new round is
scoped independently (so a recurring code cannot pool records and shrink the
uncertainty), and republishing the changed recipe requires a passed check on an
independent real bottle from the new batch.
"""
from __future__ import annotations

import hashlib
import threading
import time
import uuid
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Any, Iterable, Sequence

from . import analytics

STORE_A = "store_a"
STORE_B = "store_b"
STORE_DISPLAY: dict[str, str] = {STORE_A: "甲店", STORE_B: "乙店"}

DEFAULT_N_PAIRS = 24
REPLAY_TOLERANCE = analytics.REPLAY_TOLERANCE


class ExchangeError(Exception):
    """Base class for exchange workflow errors."""


class UnknownCupCode(ExchangeError):
    """A cup code is not bound to any sealed bottle in the addressed round."""


class GateClosed(ExchangeError):
    """Reveal was requested before both sides submitted complete answer sets."""

    def __init__(self, round_id: str, missing_sides: list[str],
                 reason: str = "both_sides_must_submit"):
        self.round_id = round_id
        self.missing_sides = list(missing_sides)
        self.reason = reason
        super().__init__(
            f"round {round_id} is not unblinded yet; missing sides: "
            f"{', '.join(self.missing_sides) or '?'}"
        )


class RepublishBlocked(ExchangeError):
    def __init__(self, decision: dict[str, Any]):
        self.decision = decision
        super().__init__("republish blocked: " + "; ".join(decision.get("blockers", [])))


class RoundStatus(str, Enum):
    OPEN = "open"                # bottling / delivery / collecting answers
    READY = "ready"              # both sides closed, gate can open
    UNBLINDED = "unblinded"      # sealed recipes opened
    REPUBLISHED = "republished"  # changed batch re-published after verification


# The dual-side gate, once opened by a complete submission set, stays open for
# the life of the round: REPUBLISHED is a forward transition of the same
# revealed round and must never re-close the scan/reveal access.
REVEALED_STATUSES = frozenset({RoundStatus.UNBLINDED, RoundStatus.REPUBLISHED})


# ---------------------------------------------------------------------------
# Domain records
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Recipe:
    recipe_id: str
    name: str
    batch_id: str
    version: int = 1


@dataclass(frozen=True)
class Bottle:
    """A physical sample bottle (the entity an answer sheet must map back to)."""
    bottle_id: str
    round_id: str
    pair_id: str
    role: str                     # "A" or "B" slot inside the pair
    recipe_id: str
    recipe_name: str
    batch_id: str
    cup_code: str                  # the only label visible to tasters
    incarnation: int = 1           # >1 when a code is reissued onto this bottle
    independent_verification: bool = False


@dataclass(frozen=True)
class Pair:
    pair_id: str
    bottle_a_id: str
    bottle_b_id: str

    def bottle_ids(self) -> tuple[str, str]:
        return self.bottle_a_id, self.bottle_b_id


@dataclass
class CupSeal:
    """Sealed anonymous-code -> physical-bottle -> recipe/batch binding."""
    round_id: str
    cup_code: str
    bottle_id: str
    pair_id: str
    role: str
    recipe_id: str
    recipe_name: str
    batch_id: str
    incarnation: int = 1

    def reveal_payload(self) -> dict[str, Any]:
        return {
            "round_id": self.round_id,
            "cup_code": self.cup_code,
            "revealed": True,
            "bottle_id": self.bottle_id,
            "pair_id": self.pair_id,
            "role": self.role,
            "recipe_id": self.recipe_id,
            "recipe_name": self.recipe_name,
            "batch_id": self.batch_id,
            "incarnation": self.incarnation,
        }


@dataclass
class AnswerSheet:
    """One taster's blind judgment for one anonymous cup code."""
    sheet_id: str
    round_id: str
    side: str                      # store whose panel submitted
    judge_id: str
    cup_code: str
    guess: str                      # written recipe judgment
    bottle_id: str                 # resolved physical bottle (server-side mapping)
    pair_id: str
    role: str = ""
    tier: str | None = None
    cohort: str | None = None
    score: float | None = None     # optional liking score for preference work
    choice: str | None = None      # optional explicit preference choice
    submitted_at: float = field(default_factory=time.time)
    seq: int = 0

    def public_dict(self) -> dict[str, Any]:
        """View safe before unblinding: never contains the true recipe."""
        return {
            "sheet_id": self.sheet_id,
            "round_id": self.round_id,
            "side": self.side,
            "judge_id": self.judge_id,
            "cup_code": self.cup_code,
            "guess": self.guess,
            "bottle_id": self.bottle_id,
            "pair_id": self.pair_id,
            "tier": self.tier,
            "cohort": self.cohort,
            "score": self.score,
            "choice": self.choice,
            "submitted_at": self.submitted_at,
        }


@dataclass(frozen=True)
class CodeReissue:
    cup_code: str
    parent_round_id: str
    old_bottle_id: str
    old_recipe_id: str
    old_batch_id: str
    new_round_id: str
    new_bottle_id: str
    new_recipe_id: str
    new_recipe_name: str
    new_batch_id: str
    recipe_changed: bool
    batch_changed: bool


@dataclass
class Panelist:
    judge_id: str
    store_id: str
    tier: str
    cohort: str | None = None
    calibrated_skill: float | None = None


@dataclass
class Store:
    store_id: str
    name: str
    panelists: dict[str, Panelist] = field(default_factory=dict)

    def add_panelist(self, judge_id: str, tier: str,
                     cohort: str | None = None,
                     calibrated_skill: float | None = None) -> Panelist:
        p = Panelist(judge_id, self.store_id, tier, cohort, calibrated_skill)
        self.panelists[judge_id] = p
        return p


class SealedRegistry:
    """Epoch-scoped sealed code map.

    The lookup key is ``(round_id, cup_code)``: a reused printed code in a new
    round is a different seal and never overwrites the old round's binding.
    """

    def __init__(self) -> None:
        self._seals: dict[tuple[str, str], CupSeal] = {}

    def bind(self, seal: CupSeal) -> None:
        self._seals[(seal.round_id, seal.cup_code)] = seal

    def resolve(self, round_id: str, cup_code: str) -> CupSeal:
        seal = self._seals.get((round_id, cup_code))
        if seal is None:
            raise UnknownCupCode(f"cup code {cup_code!r} not sealed in round {round_id!r}")
        return seal

    def get(self, round_id: str, cup_code: str) -> CupSeal | None:
        return self._seals.get((round_id, cup_code))

    def for_round(self, round_id: str) -> list[CupSeal]:
        return [s for (rid, _), s in self._seals.items() if rid == round_id]

    def all_keys(self) -> list[tuple[str, str]]:
        return list(self._seals)


@dataclass
class Round:
    round_id: str
    n_pairs: int
    sides: tuple[str, ...]
    created_at: float = field(default_factory=time.time)
    pairs: dict[str, Pair] = field(default_factory=dict)
    bottles: dict[str, Bottle] = field(default_factory=dict)
    answers: list[AnswerSheet] = field(default_factory=list)
    side_complete: dict[str, bool] = field(default_factory=dict)
    side_closed_at: dict[str, float] = field(default_factory=dict)
    delivery_order: list[str] = field(default_factory=list)   # bottle ids, delivery sequence
    pair_delivery_order: list[str] = field(default_factory=list)
    status: RoundStatus = RoundStatus.OPEN
    unblinded_at: float | None = None
    scan_payloads: dict[str, dict[str, Any]] = field(default_factory=dict)
    snapshot: dict[str, Any] | None = None
    parent_round_id: str | None = None
    reissues: list[CodeReissue] = field(default_factory=list)
    verification: dict[str, Any] | None = None
    republish: dict[str, Any] | None = None
    reference_composition: dict[str, float] | None = None
    meta: dict[str, Any] = field(default_factory=dict)
    _seq: int = 0

    def answers_for(self, side: str | None = None) -> list[AnswerSheet]:
        if side is None:
            return list(self.answers)
        return [a for a in self.answers if a.side == side]

    def cup_codes(self) -> list[str]:
        return [b.cup_code for b in self.bottles.values()]

    def bottle_by_code(self, cup_code: str) -> Bottle | None:
        for b in self.bottles.values():
            if b.cup_code == cup_code:
                return b
        return None

    def progress(self) -> dict[str, Any]:
        per_side: dict[str, dict[str, Any]] = {}
        for side in self.sides:
            sheets = self.answers_for(side)
            judges = {a.judge_id for a in sheets}
            per_side[side] = {
                "n_answers": len(sheets),
                "n_judges": len(judges),
                "complete": bool(self.side_complete.get(side, False)),
            }
        return {"round_id": self.round_id, "status": self.status.value,
                "n_pairs": self.n_pairs, "n_bottles": len(self.bottles),
                "n_answers": len(self.answers), "sides": per_side}


# ---------------------------------------------------------------------------
# The board
# ---------------------------------------------------------------------------

class BlindExchange:
    """Thread-safe orchestration board for one store-pair exchange program."""

    def __init__(self, store_a: str = STORE_A, store_b: str = STORE_B,
                 store_names: dict[str, str] | None = None) -> None:
        self.store_ids = (store_a, store_b)
        names = dict(STORE_DISPLAY)
        if store_names:
            names.update(store_names)
        self.stores: dict[str, Store] = {
            store_a: Store(store_a, names.get(store_a, store_a)),
            store_b: Store(store_b, names.get(store_b, store_b)),
        }
        self.registry = SealedRegistry()
        self.rounds: dict[str, Round] = {}
        self.snapshots: dict[str, dict[str, Any]] = {}
        self._lock = threading.RLock()
        self._sheet_seq = 0

    # -- stores / panels ----------------------------------------------------

    def add_panelist(self, store_id: str, judge_id: str, tier: str,
                     cohort: str | None = None,
                     calibrated_skill: float | None = None) -> Panelist:
        with self._lock:
            if store_id not in self.stores:
                self.stores[store_id] = Store(store_id, store_id)
            return self.stores[store_id].add_panelist(
                judge_id, tier, cohort, calibrated_skill
            )

    def add_panel(self, store_id: str, panel: Iterable[dict[str, str]]) -> None:
        for p in panel:
            self.add_panelist(
                store_id, p["judge_id"], p.get("tier", analytics.TIER_REGULAR),
                p.get("cohort"),
                float(p["calibrated_skill"]) if p.get("calibrated_skill") else None,
            )

    # -- round / bottle construction ---------------------------------------

    @staticmethod
    def _code_for(round_id: str, bottle_id: str, salt: str) -> str:
        digest = hashlib.sha256(f"{salt}|{round_id}|{bottle_id}".encode("utf-8")).hexdigest()
        return f"CUP-{digest[:8].upper()}"

    def create_round(
        self,
        round_id: str,
        n_pairs: int = DEFAULT_N_PAIRS,
        pair_recipes: Sequence[tuple[str, str, str, str, str, str]] | None = None,
        sides: tuple[str, ...] | None = None,
        seed: int | None = None,
        code_overrides: dict[tuple[str, str], str] | None = None,
        recipe_overrides: dict[tuple[str, str], tuple[str, str, str]] | None = None,
        shuffle_delivery_seed: int | None = None,
        reference_composition: dict[str, float] | None = None,
        meta: dict[str, Any] | None = None,
    ) -> Round:
        """Create a sealed round with ``n_pairs`` pairs (2 bottles each).

        ``pair_recipes`` optionally gives
        ``(recipe_id_a, name_a, batch_a, recipe_id_b, name_b, batch_b)`` per
        pair; defaults to deterministic house recipes.  ``code_overrides`` /
        ``recipe_overrides`` keyed by ``(pair_id, role)`` are used by the
        bottle-code reissue flow.
        """
        import random as _random

        with self._lock:
            if round_id in self.rounds:
                raise ExchangeError(f"round {round_id!r} already exists")
            sides = tuple(sides or self.store_ids)
            rng = _random.Random(seed if seed is not None else hash(round_id) & 0xFFFFFFFF)
            salt = f"beanbench-blind-{rng.randrange(1 << 30):08x}"
            round_obj = Round(
                round_id=round_id, n_pairs=n_pairs, sides=sides,
                reference_composition=reference_composition,
                meta=dict(meta or {}),
                side_complete={s: False for s in sides},
            )

            for i in range(n_pairs):
                pair_id = f"P{i:02d}"
                if pair_recipes and i < len(pair_recipes):
                    ra, na, ba, rb, nb, bb = pair_recipes[i]
                else:
                    ra, na, ba = f"R-{pair_id}-A", f"配方{pardef(i)}A", f"BATCH-{seed or 20261211}-A"
                    rb, nb, bb = f"R-{pair_id}-B", f"配方{pardef(i)}B", f"BATCH-{seed or 20261211}-B"

                ids: dict[str, str] = {}
                for role, (rid, rname, batch) in (("A", (ra, na, ba)), ("B", (rb, nb, bb))):
                    b_id = f"BTL-{round_id}-{pair_id}-{role}"
                    key = (pair_id, role)
                    if recipe_overrides and key in recipe_overrides:
                        rid, rname, batch = recipe_overrides[key]
                    code = (code_overrides or {}).get(key) or self._code_for(round_id, b_id, salt)
                    bottle = Bottle(
                        bottle_id=b_id, round_id=round_id, pair_id=pair_id, role=role,
                        recipe_id=rid, recipe_name=rname, batch_id=batch, cup_code=code,
                    )
                    round_obj.bottles[b_id] = bottle
                    ids[role] = b_id
                    self.registry.bind(CupSeal(
                        round_id=round_id, cup_code=code, bottle_id=b_id,
                        pair_id=pair_id, role=role, recipe_id=rid,
                        recipe_name=rname, batch_id=batch,
                    ))
                round_obj.pairs[pair_id] = Pair(pair_id, ids["A"], ids["B"])

            round_obj.pair_delivery_order = [f"P{i:02d}" for i in range(n_pairs)]
            round_obj.delivery_order = [
                bid
                for pid in round_obj.pair_delivery_order
                for bid in (round_obj.pairs[pid].bottle_a_id,
                            round_obj.pairs[pid].bottle_b_id)
            ]
            if shuffle_delivery_seed is not None:
                self._shuffle_delivery_locked(round_obj, shuffle_delivery_seed)

            self.rounds[round_id] = round_obj
            return round_obj

    @staticmethod
    def _shuffle_delivery_locked(round_obj: Round, seed: int) -> list[str]:
        import random as _random
        rng = _random.Random(seed)
        rng.shuffle(round_obj.delivery_order)
        rng.shuffle(round_obj.pair_delivery_order)
        return list(round_obj.delivery_order)

    def shuffle_delivery(self, round_id: str, seed: int) -> list[str]:
        """Shuffle the physical delivery order; cup-code bindings stay fixed."""
        with self._lock:
            round_obj = self._get_round(round_id)
            return self._shuffle_delivery_locked(round_obj, seed)

    def delivery_manifest(self, round_id: str) -> list[dict[str, str]]:
        """Ordered delivery manifest with the anonymous code on each bottle."""
        with self._lock:
            round_obj = self._get_round(round_id)
            return [
                {"order": str(i + 1), "bottle_id": bid,
                 "pair_id": round_obj.bottles[bid].pair_id,
                 "cup_code": round_obj.bottles[bid].cup_code}
                for i, bid in enumerate(round_obj.delivery_order)
            ]

    # -- answer sheets ------------------------------------------------------

    def submit_answer(
        self,
        round_id: str,
        side: str,
        judge_id: str,
        cup_code: str,
        guess: str,
        *,
        tier: str | None = None,
        cohort: str | None = None,
        score: float | None = None,
        choice: str | None = None,
        sheet_id: str | None = None,
        submitted_at: float | None = None,
    ) -> AnswerSheet:
        """Record one blind judgment and resolve it to its physical bottle."""
        with self._lock:
            round_obj = self._get_round(round_id)
            if side not in round_obj.sides:
                raise ExchangeError(
                    f"side {side!r} is not a participant of round {round_id!r} "
                    f"(sides={round_obj.sides})"
                )
            seal = self.registry.resolve(round_id, cup_code)
            self._sheet_seq += 1
            sheet = AnswerSheet(
                sheet_id=sheet_id or f"ANS-{round_id}-{self._sheet_seq:06d}-{uuid.uuid4().hex[:6]}",
                round_id=round_id, side=side, judge_id=judge_id, cup_code=cup_code,
                guess=str(guess), bottle_id=seal.bottle_id, pair_id=seal.pair_id,
                role=seal.role, tier=tier, cohort=cohort, score=score, choice=choice,
                submitted_at=submitted_at or time.time(), seq=self._sheet_seq,
            )
            round_obj.answers.append(sheet)
            return sheet

    def submit_answers(self, round_id: str, side: str,
                        specs: Iterable[dict[str, Any]]) -> list[AnswerSheet]:
        out: list[AnswerSheet] = []
        for spec in specs:
            out.append(self.submit_answer(
                round_id, side, spec["judge_id"], spec["cup_code"], spec["guess"],
                tier=spec.get("tier"), cohort=spec.get("cohort"),
                score=spec.get("score"), choice=spec.get("choice"),
                sheet_id=spec.get("sheet_id"),
            ))
        return out

    def complete_side(self, round_id: str, side: str, complete: bool = True) -> Round:
        """Mark one store's answer set as handed in (交齐答卷)."""
        with self._lock:
            round_obj = self._get_round(round_id)
            if side not in round_obj.sides:
                raise ExchangeError(f"unknown side {side!r} for round {round_id!r}")
            if complete and not round_obj.answers_for(side):
                raise ExchangeError(
                    f"cannot mark side {side} complete: no answer sheets submitted"
                )
            round_obj.side_complete[side] = complete
            if complete:
                round_obj.side_closed_at[side] = time.time()
            if round_obj.status == RoundStatus.OPEN and all(
                round_obj.side_complete.get(s) for s in round_obj.sides
            ):
                round_obj.status = RoundStatus.READY
            elif not complete and round_obj.status == RoundStatus.READY:
                round_obj.status = RoundStatus.OPEN
            return round_obj

    def missing_sides(self, round_id: str) -> list[str]:
        with self._lock:
            round_obj = self._get_round(round_id)
            return [s for s in round_obj.sides if not round_obj.side_complete.get(s)]

    def can_unblind(self, round_id: str) -> bool:
        with self._lock:
            round_obj = self._get_round(round_id)
            return all(round_obj.side_complete.get(s) for s in round_obj.sides) and all(
                round_obj.answers_for(s) for s in round_obj.sides
            )

    # -- unblinding gate and scan ------------------------------------------

    def unblind(self, round_id: str) -> dict[str, Any]:
        """Open the sealed recipes iff every side submitted.

        Returns ``{"ok": False, ...}`` while the gate is closed instead of
        raising, so callers (and HTTP handlers) can render the locked state.
        """
        from .exchange_report import build_round_report

        with self._lock:
            round_obj = self._get_round(round_id)
            if round_obj.status in REVEALED_STATUSES:
                return round_obj.snapshot["report"] if round_obj.snapshot else \
                    build_round_report(self, round_id)
            missing = self.missing_sides(round_id)
            if missing or not self.can_unblind(round_id):
                return {
                    "ok": False,
                    "status": "locked",
                    "round_id": round_id,
                    "missing_sides": missing,
                    "gate": {"both_sides_complete": False},
                    "message": "两边答卷未交齐，揭盲保持关闭；漏交一方不得查看原配方",
                }
            round_obj.status = RoundStatus.UNBLINDED
            round_obj.unblinded_at = time.time()
            for seal in self.registry.for_round(round_id):
                round_obj.scan_payloads[seal.cup_code] = seal.reveal_payload()
            report = build_round_report(self, round_id)
            snapshot = {
                "round_id": round_id,
                "status": RoundStatus.UNBLINDED.value,
                "unblinded_at": round_obj.unblinded_at,
                "report": report,
                "answers": [a.public_dict() for a in round_obj.answers],
                "seals": [
                    {k: getattr(seal, k) for k in
                     ("round_id", "cup_code", "bottle_id", "pair_id", "role",
                      "recipe_id", "recipe_name", "batch_id", "incarnation")}
                    for seal in self.registry.for_round(round_id)
                ],
                "scan_payloads": dict(round_obj.scan_payloads),
            }
            round_obj.snapshot = snapshot
            self.snapshots[round_id] = snapshot
            return report

    def unblind_or_raise(self, round_id: str) -> dict[str, Any]:
        report = self.unblind(round_id)
        if not report.get("ok", True) and report.get("status") == "locked":
            raise GateClosed(round_id, report.get("missing_sides", []))
        return report

    def scan_cup(self, round_id: str, cup_code: str,
                 requester: str | None = None) -> dict[str, Any]:
        """Scan an anonymous cup code and receive the original recipe.

        This is the hot path: after unblinding it is an in-memory precomputed
        lookup.  Before the gate opens it raises :class:`GateClosed` and never
        discloses recipe/batch information.
        """
        with self._lock:
            round_obj = self._get_round(round_id)
            if round_obj.status not in REVEALED_STATUSES:
                raise GateClosed(round_id, self.missing_sides(round_id))
            payload = round_obj.scan_payloads.get(cup_code)
            if payload is None:
                seal = self.registry.resolve(round_id, cup_code)
                payload = seal.reveal_payload()
            result = dict(payload)
            if requester is not None:
                result["requester"] = requester
            return result

    def peek_cup(self, round_id: str, cup_code: str) -> dict[str, Any]:
        """Anonymous-only view available even before unblinding."""
        with self._lock:
            self.registry.resolve(round_id, cup_code)
            return {"round_id": round_id, "cup_code": cup_code, "anonymous": True}

    def get_snapshot(self, round_id: str) -> dict[str, Any]:
        with self._lock:
            snap = self.snapshots.get(round_id)
            if snap is None:
                raise ExchangeError(f"round {round_id!r} has no frozen snapshot")
            return snap

    def report(self, round_id: str) -> dict[str, Any]:
        from .exchange_report import build_round_report
        with self._lock:
            return build_round_report(self, round_id)

    # -- bottle-code reissue + batch change ---------------------------------

    def start_reissue_round(
        self,
        parent_round_id: str,
        reissue_specs: Sequence[dict[str, Any]],
        new_round_id: str | None = None,
        n_pairs: int = DEFAULT_N_PAIRS,
        seed: int = 20261211,
        sides: tuple[str, ...] | None = None,
        reference_composition: dict[str, float] | None = None,
        pair_recipes: Sequence[tuple[str, str, str, str, str, str]] | None = None,
    ) -> Round:
        """Create a new round that reuses old cup codes on changed-batch bottles.

        Each spec: ``{"parent_bottle_id": ..., "new_recipe_id",
        "new_recipe_name", "new_batch_id", "new_incarnation"?}``.  The reused
        code is taken from the parent seal bound to ``parent_bottle_id``.
        """
        with self._lock:
            parent = self._get_round(parent_round_id)
            new_id = new_round_id or f"{parent_round_id}-reissue-{uuid.uuid4().hex[:6]}"
            code_overrides: dict[tuple[str, str], str] = {}
            recipe_overrides: dict[tuple[str, str], tuple[str, str, str]] = {}
            reissues: list[CodeReissue] = []
            for spec in reissue_specs:
                old_bid = spec["parent_bottle_id"]
                old_bottle = parent.bottles[old_bid]
                key = (old_bottle.pair_id, old_bottle.role)
                code_overrides[key] = old_bottle.cup_code
                recipe_overrides[key] = (
                    spec["new_recipe_id"], spec["new_recipe_name"], spec["new_batch_id"]
                )
                reissues.append(CodeReissue(
                    cup_code=old_bottle.cup_code,
                    parent_round_id=parent_round_id,
                    old_bottle_id=old_bid,
                    old_recipe_id=old_bottle.recipe_id,
                    old_batch_id=old_bottle.batch_id,
                    new_round_id=new_id,
                    new_bottle_id=f"BTL-{new_id}-{old_bottle.pair_id}-{old_bottle.role}",
                    new_recipe_id=spec["new_recipe_id"],
                    new_recipe_name=spec.get("new_recipe_name", spec["new_recipe_id"]),
                    new_batch_id=spec["new_batch_id"],
                    recipe_changed=old_bottle.recipe_id != spec["new_recipe_id"],
                    batch_changed=old_bottle.batch_id != spec["new_batch_id"],
                ))

            new_round = self.create_round(
                new_id, n_pairs=n_pairs, sides=sides or parent.sides,
                pair_recipes=pair_recipes,
                seed=seed, code_overrides=code_overrides,
                recipe_overrides=recipe_overrides,
                shuffle_delivery_seed=seed + 101,
                reference_composition=reference_composition,
                meta={"reissue_of": parent_round_id,
                      "reused_codes": [r.cup_code for r in reissues]},
            )
            new_round.parent_round_id = parent_round_id
            new_round.reissues = reissues
            # The reused code is a second incarnation on a new physical bottle.
            for r in reissues:
                bottle = new_round.bottles[r.new_bottle_id]
                new_round.bottles[r.new_bottle_id] = replace(bottle, incarnation=2)
                seal = self.registry.get(new_id, r.cup_code)
                if seal is not None:
                    seal.incarnation = 2
            return new_round

    def add_independent_verification_bottle(
        self, round_id: str, batch_id: str, recipe_id: str, recipe_name: str,
        bottle_id: str | None = None, cup_code: str | None = None,
    ) -> Bottle:
        """Add an independent real bottle from a batch (distinct from reissued)."""
        with self._lock:
            round_obj = self._get_round(round_id)
            bid = bottle_id or f"BTL-{round_id}-VERIFY-{uuid.uuid4().hex[:6]}"
            code = cup_code or f"VERIFY-{uuid.uuid4().hex[:10].upper()}"
            bottle = Bottle(
                bottle_id=bid, round_id=round_id, pair_id="VERIFY", role="V",
                recipe_id=recipe_id, recipe_name=recipe_name, batch_id=batch_id,
                cup_code=code, incarnation=1, independent_verification=True,
            )
            round_obj.bottles[bid] = bottle
            self.registry.bind(CupSeal(
                round_id=round_id, cup_code=code, bottle_id=bid, pair_id="VERIFY",
                role="V", recipe_id=recipe_id, recipe_name=recipe_name, batch_id=batch_id,
            ))
            return bottle

    def record_independent_verification(
        self, round_id: str, bottle_id: str, passed: bool,
        detail: str = "", verified_at: float | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            round_obj = self._get_round(round_id)
            bottle = round_obj.bottles.get(bottle_id)
            if bottle is None:
                raise UnknownCupCode(f"verification bottle {bottle_id!r} missing")
            if not bottle.independent_verification:
                raise ExchangeError(
                    "verification must use an independent real bottle "
                    "(not the reissued-code sample itself)"
                )
            record = {
                "bottle_id": bottle_id,
                "cup_code": bottle.cup_code,
                "batch_id": bottle.batch_id,
                "recipe_id": bottle.recipe_id,
                "passed": bool(passed),
                "detail": detail,
                "verified_at": verified_at or time.time(),
            }
            round_obj.verification = record
            return dict(record)

    def run_independent_bottle_check(self, round_id: str, bottle_id: str,
                                      seed: int = 7) -> dict[str, Any]:
        """Deterministic blind confirmation of an independent new-batch bottle.

        The check compares the independent bottle's sealed batch against the
        reissue target batch; the simulated calibrated panel confirms the
        changed recipe with a seeded outcome.
        """
        import random as _random

        with self._lock:
            round_obj = self._get_round(round_id)
            bottle = round_obj.bottles[bottle_id]
            target_batches = {r.new_batch_id for r in round_obj.reissues}
            batch_matches = bottle.batch_id in target_batches
            rng = _random.Random(seed + hash(bottle_id) % 100000)
            # Calibrated blind confirmation: 96% sensitivity on a real change.
            confirmed = batch_matches and rng.random() < 0.96
            detail = (
                f"独立真瓶 {bottle_id} 来自新批次 {bottle.batch_id}；"
                + ("标定组盲测确认配方已更换" if confirmed else "盲测未能确认更换")
            )
            return self.record_independent_verification(
                round_id, bottle_id, confirmed, detail
            )

    def republish_decision(self, round_id: str) -> dict[str, Any]:
        """Gate decision for re-publishing the reformulated recipe."""
        with self._lock:
            round_obj = self._get_round(round_id)
            checks: list[dict[str, Any]] = []
            blockers: list[str] = []

            gate_ok = round_obj.status in REVEALED_STATUSES
            checks.append({"check": "both_sides_unblinded", "passed": gate_ok})
            if not gate_ok:
                blockers.append("新一轮双端答卷未交齐或尚未揭盲")

            if not round_obj.reissues:
                checks.append({"check": "code_reissue_present", "passed": False})
                blockers.append("本轮没有瓶码重发记录")
            for r in round_obj.reissues:
                ok = bool(r.recipe_changed and r.batch_changed)
                checks.append({
                    "check": f"recipe_batch_changed:{r.cup_code}",
                    "passed": ok,
                    "detail": f"{r.old_batch_id} -> {r.new_batch_id}",
                })
                if not ok:
                    blockers.append(f"重发码 {r.cup_code} 未伴随真实配方批次更换")

            ver = round_obj.verification
            if ver is None:
                checks.append({"check": "independent_real_bottle_verified", "passed": False})
                blockers.append("缺少独立真瓶验证记录")
            else:
                reissued_bottles = {r.new_bottle_id for r in round_obj.reissues}
                independent = ver["bottle_id"] not in reissued_bottles
                batch_ok = any(r.new_batch_id == ver["batch_id"] for r in round_obj.reissues)
                passed = bool(ver["passed"]) and independent and batch_ok
                checks.append({
                    "check": "independent_real_bottle_verified",
                    "passed": passed,
                    "detail": ver.get("detail", ""),
                    "bottle_id": ver["bottle_id"],
                    "batch_id": ver["batch_id"],
                })
                if not passed:
                    if not ver["passed"]:
                        blockers.append("独立真瓶盲测未通过，不能重新发布")
                    elif not independent:
                        blockers.append("验证瓶与重发码样瓶是同一实体，不构成独立验证")
                    elif not batch_ok:
                        blockers.append("验证瓶批次与改配方批次不一致")

            allowed = not blockers
            decision = {
                "round_id": round_id,
                "allowed": allowed,
                "blockers": blockers,
                "checks": checks,
                "decided_at": time.time(),
            }
            return decision

    def republish(self, round_id: str, new_round_id: str | None = None) -> Round:
        """Create the next published edition after the republish gate passes."""
        with self._lock:
            decision = self.republish_decision(round_id)
            if not decision["allowed"]:
                raise RepublishBlocked(decision)
            round_obj = self._get_round(round_id)
            first = round_obj.reissues[0]
            pub_id = new_round_id or f"PUBLISH-{round_id}-{uuid.uuid4().hex[:6]}"
            published = self.create_round(
                pub_id, n_pairs=round_obj.n_pairs,
                sides=round_obj.sides, seed=hash(pub_id) & 0xFFFFFFFF,
                pair_recipes=[
                    (first.new_recipe_id, first.new_recipe_name, first.new_batch_id,
                     f"CTRL-{i:02d}", "对照配方", f"CTRL-BATCH-{i:02d}")
                    for i in range(round_obj.n_pairs)
                ],
                meta={"republished_from": round_id, "batch": first.new_batch_id},
            )
            round_obj.status = RoundStatus.REPUBLISHED
            round_obj.republish = {
                "new_round_id": pub_id, "at": time.time(),
                "decision": decision, "batch_id": first.new_batch_id,
            }
            return published

    # -- helpers ------------------------------------------------------------

    def _get_round(self, round_id: str) -> Round:
        round_obj = self.rounds.get(round_id)
        if round_obj is None:
            raise ExchangeError(f"unknown round {round_id!r}")
        return round_obj

    def all_round_ids(self) -> list[str]:
        with self._lock:
            return list(self.rounds)


def pardef(i: int) -> str:
    """Stable Chinese-ish recipe suffix for default generated pairs."""
    return f"{i + 1:02d}"
