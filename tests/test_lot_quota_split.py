"""Unit tests for lot_quota_split Hamilton largest-remainder bag & tonnage conservation."""

from __future__ import annotations

import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from seed_potato_recall.base_multi_hit import BaseCandidateHit, SeedTuberBaseRecord
from seed_potato_recall.lot_quota_split import AllocationStatus, LotQuotaSplitService
from seed_potato_recall.tuber_ips_cal import (
    CalibratedBaseCandidate,
    CalibrationPoolResult,
    CalibrationStatus,
)
from seed_potato_recall.tuber_query_prep import TuberQueryPrepService


def _build_calibrated_pool(specs: list[tuple[str, str, int]]) -> CalibrationPoolResult:
    candidates = []
    for idx, (base_id, dec_prob, avail_bags) in enumerate(specs, start=1):
        base = SeedTuberBaseRecord.from_dict(
            {
                "base_id": base_id,
                "base_name": f"基地-{base_id}",
                "zone_code": "GS-DINGXI",
                "province": "甘肃",
                "variety": "陇薯7号",
                "variety_aliases": [],
                "generation": "G1",
                "trait_tags": ["脱毒原种"],
                "altitude_m": 2050.0,
                "cold_tolerance_c": -3.5,
                "maturity_days": 115,
                "starch_pct": 18.0,
                "latitude": 35.58,
                "longitude": 104.62,
                "available_bags": avail_bags,
                "virus_rate_pct": 0.4,
                "cellar_temp_c": 2.4,
                "corridor_temp_c": 3.0,
                "exposure_position": idx,
                "logged_propensity": 0.3,
            }
        )
        hit = BaseCandidateHit(
            base=base,
            raw_path_scores={"agronomic_trait_inverted": 8.0},
            quantile_scores={"agronomic_trait_inverted": 0.8},
            rrf_scores={"agronomic_trait_inverted": 0.03},
            z_scores={"agronomic_trait_inverted": 0.5},
            fused_score=0.85,
            fused_rank=idx,
            distance_km=40.0,
        )
        candidates.append(
            CalibratedBaseCandidate(
                hit=hit,
                raw_propensity=0.3,
                clipped_propensity=0.3,
                ips_weight=3.33,
                raw_logit=5.0,
                calibrated_prob=float(dec_prob),
                decimal_prob=Decimal(dec_prob),
                calibrated_rank=idx,
            )
        )
    return CalibrationPoolResult(
        request_id="REQ-LQS-01",
        config_hash="h-lqs",
        status=CalibrationStatus.CALIBRATED,
        is_ood=False,
        reject_reason=None,
        helmholtz_free_energy=-5.2,
        ood_energy_threshold=-2.15,
        temperature=1.35,
        decimal_prob_sum=Decimal("1.000000"),
        candidates=tuple(candidates),
    )


class TestLotQuotaSplit(unittest.TestCase):
    def setUp(self) -> None:
        self.prep = TuberQueryPrepService()
        self.svc = LotQuotaSplitService(min_lot_bags=10)

    def _query(self, target_bags: int):
        return self.prep.prepare(
            {
                "request_id": "REQ-LQS-01",
                "cooperative_id": "COOP-1",
                "variety": "陇薯7号",
                "generation": "G1",
                "cold_tolerance_min_c": -3.5,
                "planting_altitude_m": 2050.0,
                "target_bags": target_bags,
                "destination_region": "GS-DINGXI",
                "latitude": 35.58,
                "longitude": 104.62,
                "requested_at": "2026-03-20T10:00:00Z",
                "trait_tags": ["脱毒原种"],
            }
        )

    def test_hamilton_conserves_total_where_naive_rounding_fails(self) -> None:
        # Naive round(100 * 0.333333) * 3 == 99 != 100
        # Naive round(100 * 0.336) + round(100 * 0.336) + round(100 * 0.328) == 34 + 34 + 33 == 101 != 100
        rows = self.svc.split_raw(
            100,
            [Decimal("0.336000"), Decimal("0.336000"), Decimal("0.328000")],
            [500, 500, 500],
            ["BASE-A", "BASE-B", "BASE-C"],
        )
        self.assertEqual(sum(r["allocated_bags"] for r in rows), 100)
        self.assertEqual([r["allocated_bags"] for r in rows], [34, 33, 33])

    def test_exact_decimal_tonnage_and_bag_conservation_in_plan(self) -> None:
        pool = _build_calibrated_pool(
            [
                ("B1", "0.333334", 500),
                ("B2", "0.333333", 500),
                ("B3", "0.333333", 500),
            ]
        )
        plan = self.svc.allocate(self._query(100), pool)
        self.assertEqual(plan.status, AllocationStatus.FULFILLED)
        self.assertEqual(plan.total_allocated_bags, 100)
        self.assertEqual(plan.total_allocated_tonnes, Decimal("5.000"))
        self.assertEqual(plan.unfulfilled_bags, 0)
        check = self.svc.verify_conservation(plan)
        self.assertTrue(check["all_invariants_ok"])

    def test_capacity_capped_spillover_redistribution(self) -> None:
        # B1 gets ~80% of 100 = 80 bags, but only has 30 bags available -> 50 bags must spill over
        pool = _build_calibrated_pool(
            [
                ("B1", "0.800000", 30),
                ("B2", "0.120000", 100),
                ("B3", "0.080000", 100),
            ]
        )
        plan = self.svc.allocate(self._query(100), pool)
        self.assertEqual(plan.status, AllocationStatus.FULFILLED)
        self.assertEqual(plan.total_allocated_bags, 100)
        by_id = {a.base_id: a.allocated_bags for a in plan.allocations}
        self.assertEqual(by_id["B1"], 30)
        self.assertEqual(by_id["B2"] + by_id["B3"], 70)
        self.assertTrue(self.svc.verify_conservation(plan)["all_invariants_ok"])

    def test_partial_stock_constrained_when_demand_exceeds_total_stock(self) -> None:
        pool = _build_calibrated_pool([("B1", "0.600000", 40), ("B2", "0.400000", 25)])
        plan = self.svc.allocate(self._query(100), pool)
        self.assertEqual(plan.status, AllocationStatus.PARTIAL_STOCK_CONSTRAINED)
        self.assertEqual(plan.total_allocated_bags, 65)
        self.assertEqual(plan.unfulfilled_bags, 35)
        self.assertEqual(plan.total_allocated_tonnes, Decimal("3.250"))
        self.assertTrue(self.svc.verify_conservation(plan)["all_invariants_ok"])

    def test_ood_aborted_and_empty_pool_safe_plans(self) -> None:
        ood_pool = CalibrationPoolResult(
            request_id="REQ-LQS-01",
            config_hash="h",
            status=CalibrationStatus.OOD_REJECTED,
            is_ood=True,
            reject_reason="OOD_NON_SEED_TUBER_QUERY",
            helmholtz_free_energy=2.5,
            ood_energy_threshold=-2.15,
            temperature=1.35,
            decimal_prob_sum=Decimal("0"),
            candidates=(),
        )
        plan_ood = self.svc.allocate(self._query(80), ood_pool)
        self.assertEqual(plan_ood.status, AllocationStatus.OOD_ABORTED)
        self.assertEqual(plan_ood.total_allocated_bags, 0)
        self.assertEqual(plan_ood.unfulfilled_bags, 80)

        empty_pool = _build_calibrated_pool([])
        plan_empty = self.svc.allocate(self._query(80), empty_pool)
        self.assertEqual(plan_empty.status, AllocationStatus.EMPTY_ELIGIBLE_POOL)
        self.assertEqual(plan_empty.total_allocated_bags, 0)

    def test_deterministic_tie_break_on_equal_remainders(self) -> None:
        rows_1 = self.svc.split_raw(
            10,
            [Decimal("0.25"), Decimal("0.25"), Decimal("0.25"), Decimal("0.25")],
            [50, 50, 50, 50],
            ["BASE-D", "BASE-B", "BASE-A", "BASE-C"],
        )
        # 10 / 4 = 2.5 each -> 2 extra bags awarded to BASE-A and BASE-B lexicographically
        by_id = {r["item_id"]: r["allocated_bags"] for r in rows_1}
        self.assertEqual(by_id, {"BASE-A": 3, "BASE-B": 3, "BASE-C": 2, "BASE-D": 2})


if __name__ == "__main__":
    unittest.main()
