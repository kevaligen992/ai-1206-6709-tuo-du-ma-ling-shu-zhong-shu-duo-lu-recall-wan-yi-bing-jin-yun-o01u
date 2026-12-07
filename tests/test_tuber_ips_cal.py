"""Unit tests for tuber_ips_cal shifted softmax, clipped IPS, ECE, and OOD gate."""

from __future__ import annotations

import math
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from seed_potato_recall.base_multi_hit import BaseCandidateHit, SeedTuberBaseRecord
from seed_potato_recall.core import ConfigCacheRegistry
from seed_potato_recall.tuber_ips_cal import CalibrationStatus, TuberIpsCalService
from seed_potato_recall.tuber_query_prep import TuberQueryPrepService


def _make_candidate(base_id: str, fused_score: float, propensity: float) -> BaseCandidateHit:
    base = SeedTuberBaseRecord.from_dict(
        {
            "base_id": base_id,
            "base_name": f"基地-{base_id}",
            "zone_code": "GS-DINGXI",
            "province": "甘肃",
            "variety": "陇薯7号",
            "variety_aliases": [],
            "generation": "G1",
            "trait_tags": ["抗旱", "抗晚疫病", "脱毒原种"],
            "altitude_m": 2100.0,
            "cold_tolerance_c": -3.5,
            "maturity_days": 115,
            "starch_pct": 18.0,
            "latitude": 35.58,
            "longitude": 104.62,
            "available_bags": 500,
            "virus_rate_pct": 0.4,
            "cellar_temp_c": 2.4,
            "corridor_temp_c": 3.0,
            "exposure_position": 5,
            "logged_propensity": propensity,
        }
    )
    return BaseCandidateHit(
        base=base,
        raw_path_scores={"agronomic_trait_inverted": 12.0},
        quantile_scores={"agronomic_trait_inverted": fused_score},
        rrf_scores={"agronomic_trait_inverted": 0.03},
        z_scores={"agronomic_trait_inverted": 1.0},
        fused_score=fused_score,
        fused_rank=1,
        distance_km=50.0,
    )


class TestTuberIpsCal(unittest.TestCase):
    def setUp(self) -> None:
        self.prep = TuberQueryPrepService()
        self.registry = ConfigCacheRegistry()
        self.cal = TuberIpsCalService(cache_registry=self.registry)

    def test_shifted_logsumexp_and_softmax_extreme_logits_no_nan_inf(self) -> None:
        extreme_high = [500.0, 498.5, -500.0]
        probs = self.cal.safe_softmax(extreme_high, temperature=1.0)
        self.assertTrue(all(math.isfinite(p) for p in probs))
        self.assertAlmostEqual(sum(probs), 1.0, places=12)

        # High-precision reference shifted by -500
        ref_lse = 500.0 + math.log(1.0 + math.exp(-1.5) + math.exp(-1000.0))
        self.assertAlmostEqual(self.cal.safe_logsumexp(extreme_high), ref_lse, places=9)

        extreme_low = [-500.0, -502.0, -505.0]
        probs_low = self.cal.safe_softmax(extreme_low, temperature=1.0)
        self.assertTrue(all(math.isfinite(p) for p in probs_low))
        self.assertAlmostEqual(sum(probs_low), 1.0, places=12)

    def test_decimal_probability_simplex_unity_conservation(self) -> None:
        probs = [1.0 / 3.0, 1.0 / 3.0, 1.0 / 3.0]
        q_probs = self.cal.quantize_simplex(probs)
        self.assertEqual(sum(q_probs, Decimal("0")), Decimal("1.000000"))

        skewed = [0.7123456, 0.2123456, 0.0753088]
        q_skewed = self.cal.quantize_simplex(skewed)
        self.assertEqual(sum(q_skewed, Decimal("0")), Decimal("1.000000"))

    def test_clipped_ips_bounds_zero_propensity_and_lifts_tail_base(self) -> None:
        clipped_p, weight = self.cal.clipped_ips_weight(1e-9)
        self.assertEqual(clipped_p, 0.05)
        self.assertEqual(weight, 20.0)

        query = self.prep.prepare(
            {
                "request_id": "REQ-IPS-01",
                "cooperative_id": "COOP-1",
                "variety": "陇薯7号",
                "generation": "G1",
                "cold_tolerance_min_c": -3.5,
                "planting_altitude_m": 2100.0,
                "target_bags": 100,
                "destination_region": "GS-DINGXI",
                "latitude": 35.58,
                "longitude": 104.62,
                "requested_at": "2026-03-20T10:00:00Z",
                "trait_tags": ["抗旱", "抗晚疫病", "脱毒原种"],
            }
        )
        # Top-slot heavily exposed base vs under-exposed high-quality tail base
        top_exposed = _make_candidate("TOP-BIAS", fused_score=0.80, propensity=0.92)
        tail_gem = _make_candidate("TAIL-GEM", fused_score=0.78, propensity=0.02)

        self.registry.invalidate_on_hash_change("h-ips")
        res = self.cal.calibrate(query, [top_exposed, tail_gem], config_hash="h-ips")
        self.assertEqual(res.status, CalibrationStatus.CALIBRATED)
        self.assertEqual(res.decimal_prob_sum, Decimal("1.000000"))
        self.assertEqual(res.candidates[0].hit.base.base_id, "TAIL-GEM")

    def test_temperature_scaling_reduces_ece_on_overconfident_logits(self) -> None:
        # Deliberately overconfident logits (high magnitude with ~75% accuracy)
        logits = []
        labels = []
        for idx in range(40):
            if idx % 4 == 0:
                logits.append([4.2, 0.0])
                labels.append(1)  # misclassified with high confidence!
            else:
                logits.append([4.2, 0.0])
                labels.append(0)
        report = self.cal.fit_temperature(logits, labels)
        self.assertGreater(report.optimal_temperature, 1.0)
        self.assertLess(report.calibrated_ece, report.uncalibrated_ece)

    def test_helmholtz_free_energy_rejects_ood_non_tuber_query(self) -> None:
        ood_query = self.prep.prepare(
            {
                "request_id": "REQ-OOD-01",
                "cooperative_id": "COOP-OOD",
                "variety": "植保无人机T50",
                "generation": "G1",
                "cold_tolerance_min_c": -1.0,
                "planting_altitude_m": 400.0,
                "target_bags": 50,
                "destination_region": "HN-ZM",
                "latitude": 33.0,
                "longitude": 114.0,
                "requested_at": "2026-03-20T10:00:00Z",
                "trait_tags": ["农药喷洒", "电池快充"],
                "query_text": "多光谱无人机租赁",
            }
        )
        hits = [_make_candidate("DX-1", fused_score=0.45, propensity=0.5)]
        self.registry.invalidate_on_hash_change("h-ood")
        res = self.cal.calibrate(ood_query, hits, config_hash="h-ood")
        self.assertEqual(res.status, CalibrationStatus.OOD_REJECTED)
        self.assertTrue(res.is_ood)
        self.assertEqual(res.reject_reason, "OOD_NON_SEED_TUBER_QUERY")
        self.assertGreater(res.helmholtz_free_energy, res.ood_energy_threshold)

    def test_cache_invalidated_when_config_hash_changes(self) -> None:
        query = self.prep.prepare(
            {
                "request_id": "REQ-IPS-CACHE",
                "cooperative_id": "COOP-1",
                "variety": "陇薯7号",
                "generation": "G1",
                "cold_tolerance_min_c": -3.5,
                "planting_altitude_m": 2100.0,
                "target_bags": 100,
                "destination_region": "GS-DINGXI",
                "latitude": 35.58,
                "longitude": 104.62,
                "requested_at": "2026-03-20T10:00:00Z",
                "trait_tags": ["抗旱", "脱毒原种"],
            }
        )
        hits = [_make_candidate("DX-1", fused_score=0.85, propensity=0.3)]
        self.registry.invalidate_on_hash_change("hash-a")
        r1 = self.cal.calibrate(query, hits, config_hash="hash-a")
        r2 = self.cal.calibrate(query, hits, config_hash="hash-a")
        self.assertFalse(r1.cache_hit)
        self.assertTrue(r2.cache_hit)

        self.registry.invalidate_on_hash_change("hash-b")
        r3 = self.cal.calibrate(query, hits, config_hash="hash-b")
        self.assertFalse(r3.cache_hit)


if __name__ == "__main__":
    unittest.main()
