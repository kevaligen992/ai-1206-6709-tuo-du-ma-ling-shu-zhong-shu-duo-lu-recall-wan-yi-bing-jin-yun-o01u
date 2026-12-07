"""Unit tests for tuber_query_prep cooperative request validation and normalization."""

from __future__ import annotations

import math
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from seed_potato_recall.core import ValidationError
from seed_potato_recall.tuber_query_prep import TuberQueryPrepService


def _base_payload() -> dict:
    return {
        "request_id": "REQ-QP-001",
        "cooperative_id": "COOP-DINGXI-01",
        "variety": "陇薯7号",
        "generation": "g1",
        "cold_tolerance_min_c": -3.5,
        "planting_altitude_m": 2050.0,
        "target_bags": 200,
        "destination_region": "gs-dingxi",
        "latitude": 35.58,
        "longitude": 104.62,
        "requested_at": "2026-03-20T14:00:00+08:00",
        "trait_tags": ["抗旱", "抗晚疫病", "脱毒原种"],
        "query_text": "定西脱毒原种陇薯7号",
    }


class TestTuberQueryPrep(unittest.TestCase):
    def setUp(self) -> None:
        self.svc = TuberQueryPrepService()

    def test_normal_bags_and_utc_normalization(self) -> None:
        norm = self.svc.prepare(_base_payload())
        self.assertEqual(norm.generation, "G1")
        self.assertEqual(norm.destination_region, "GS-DINGXI")
        self.assertEqual(norm.target_bags, 200)
        self.assertEqual(norm.target_tonnage, Decimal("10.000"))
        self.assertEqual(norm.requested_at_utc, "2026-03-20T06:00:00Z")
        self.assertGreater(norm.domain_overlap_ratio, 0.2)

    def test_exact_tonnage_to_bags_conversion(self) -> None:
        payload = _base_payload()
        del payload["target_bags"]
        payload["target_tonnage"] = "12.50"
        norm = self.svc.prepare(payload)
        self.assertEqual(norm.target_bags, 250)
        self.assertEqual(norm.target_tonnage, Decimal("12.500"))

    def test_rejects_non_integral_tonnage_and_mismatched_bags(self) -> None:
        payload = _base_payload()
        del payload["target_bags"]
        payload["target_tonnage"] = "1.23"
        with self.assertRaises(ValidationError) as ctx:
            self.svc.prepare(payload)
        self.assertEqual(ctx.exception.code, "ERR_NON_INTEGRAL_BAGS")

        mismatch = _base_payload()
        mismatch["target_tonnage"] = "99.0"
        with self.assertRaises(ValidationError) as ctx2:
            self.svc.prepare(mismatch)
        self.assertEqual(ctx2.exception.code, "ERR_QUANTITY_MISMATCH")

    def test_rejects_invalid_generation_and_naive_timestamp(self) -> None:
        bad_gen = _base_payload()
        bad_gen["generation"] = "G4"
        with self.assertRaises(ValidationError) as ctx:
            self.svc.prepare(bad_gen)
        self.assertEqual(ctx.exception.code, "ERR_INVALID_GENERATION")

        naive_ts = _base_payload()
        naive_ts["requested_at"] = "2026-03-20T14:00:00"
        with self.assertRaises(ValidationError) as ctx2:
            self.svc.prepare(naive_ts)
        self.assertEqual(ctx2.exception.code, "ERR_NAIVE_TIMESTAMP")

    def test_rejects_non_finite_and_out_of_range_values(self) -> None:
        nan_payload = _base_payload()
        nan_payload["planting_altitude_m"] = math.nan
        with self.assertRaises(ValidationError) as ctx:
            self.svc.prepare(nan_payload)
        self.assertEqual(ctx.exception.code, "ERR_NON_FINITE_NUMBER")

        high_alt = _base_payload()
        high_alt["planting_altitude_m"] = 9500.0
        with self.assertRaises(ValidationError) as ctx2:
            self.svc.prepare(high_alt)
        self.assertEqual(ctx2.exception.code, "ERR_OUT_OF_RANGE")

    def test_batch_partitioned_and_feature_explanation(self) -> None:
        bad = _base_payload()
        bad["request_id"] = "REQ-BAD"
        bad["target_bags"] = -10
        report = self.svc.validate_batch_partitioned([_base_payload(), bad])
        self.assertEqual(len(report["accepted"]), 1)
        self.assertEqual(len(report["rejected"]), 1)
        self.assertEqual(report["rejected"][0]["error_code"], "ERR_INVALID_QUANTITY")

        norm = self.svc.prepare(_base_payload())
        explained = self.svc.explain_features(norm)
        self.assertEqual(explained["variety"], "陇薯7号")
        self.assertEqual(len(explained["climate_dimensions"]), 4)


if __name__ == "__main__":
    unittest.main()
