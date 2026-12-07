"""Unit tests for base_multi_hit heterogeneous recall and score fusion."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from seed_potato_recall.base_multi_hit import BaseMultiHitService, PoolStatus, SeedTuberBaseRecord
from seed_potato_recall.tuber_query_prep import TuberQueryPrepService


def _sample_bases() -> list[SeedTuberBaseRecord]:
    raw = [
        {
            "base_id": "B-01",
            "base_name": "定西原种站",
            "zone_code": "GS-DINGXI",
            "province": "甘肃",
            "variety": "陇薯7号",
            "variety_aliases": ["longshu7"],
            "generation": "G1",
            "trait_tags": ["抗旱", "抗晚疫病", "高淀粉", "脱毒原种"],
            "altitude_m": 2050.0,
            "cold_tolerance_c": -3.5,
            "maturity_days": 115,
            "starch_pct": 18.4,
            "latitude": 35.58,
            "longitude": 104.62,
            "available_bags": 1000,
            "virus_rate_pct": 0.4,
            "cellar_temp_c": 2.4,
            "corridor_temp_c": 3.0,
            "exposure_position": 1,
            "logged_propensity": 0.85,
        },
        {
            "base_id": "B-02",
            "base_name": "青海高寒原种库",
            "zone_code": "QH-XINING",
            "province": "青海",
            "variety": "青薯9号",
            "variety_aliases": ["qingshu9"],
            "generation": "G1",
            "trait_tags": ["高海拔", "耐寒", "抗晚疫病", "脱毒原种"],
            "altitude_m": 2550.0,
            "cold_tolerance_c": -4.8,
            "maturity_days": 118,
            "starch_pct": 16.5,
            "latitude": 36.84,
            "longitude": 101.95,
            "available_bags": 800,
            "virus_rate_pct": 0.3,
            "cellar_temp_c": 2.0,
            "corridor_temp_c": 1.0,
            "exposure_position": 6,
            "logged_propensity": 0.12,
        },
        {
            "base_id": "B-03",
            "base_name": "张北早熟鲜食站",
            "zone_code": "HE-ZHANGBEI",
            "province": "河北",
            "variety": "费乌瑞它",
            "variety_aliases": ["Favorita"],
            "generation": "G2",
            "trait_tags": ["早熟", "鲜食", "脱毒"],
            "altitude_m": 1450.0,
            "cold_tolerance_c": -2.0,
            "maturity_days": 80,
            "starch_pct": 14.0,
            "latitude": 41.15,
            "longitude": 114.71,
            "available_bags": 1200,
            "virus_rate_pct": 0.8,
            "cellar_temp_c": 2.5,
            "corridor_temp_c": 2.0,
            "exposure_position": 4,
            "logged_propensity": 0.35,
        },
    ]
    return [SeedTuberBaseRecord.from_dict(r) for r in raw]


class TestBaseMultiHit(unittest.TestCase):
    def setUp(self) -> None:
        self.prep = TuberQueryPrepService()
        self.svc = BaseMultiHitService(top_k=10)
        self.query = self.prep.prepare(
            {
                "request_id": "REQ-BMH-01",
                "cooperative_id": "COOP-DX",
                "variety": "陇薯7号",
                "generation": "G1",
                "cold_tolerance_min_c": -3.5,
                "planting_altitude_m": 2080.0,
                "target_bags": 100,
                "destination_region": "GS-DINGXI",
                "latitude": 35.60,
                "longitude": 104.60,
                "requested_at": "2026-03-18T10:00:00Z",
                "trait_tags": ["抗旱", "抗晚疫病", "脱毒原种"],
                "query_text": "陇薯7号高淀粉抗晚疫病G1",
            }
        )

    def test_three_paths_rank_matching_base_first(self) -> None:
        res = self.svc.recall(self.query, _sample_bases())
        self.assertEqual(res.pool_status, PoolStatus.OK)
        self.assertEqual(res.hits[0].base.base_id, "B-01")
        self.assertEqual(len(res.hits[0].raw_path_scores), 3)

    def test_scale_invariance_under_extreme_single_path_multiplier(self) -> None:
        bases = _sample_bases()
        baseline = self.svc.recall(self.query, bases)
        scaled_clim = self.svc.recall(
            self.query,
            bases,
            path_score_multipliers={"altitude_climate_vector": 500.0},
        )
        scaled_agro = self.svc.recall(
            self.query,
            bases,
            path_score_multipliers={"agronomic_trait_inverted": 1000.0},
        )
        self.assertEqual(
            [h.base.base_id for h in baseline.hits],
            [h.base.base_id for h in scaled_clim.hits],
        )
        self.assertEqual(
            [h.base.base_id for h in baseline.hits],
            [h.base.base_id for h in scaled_agro.hits],
        )
        for h0, h1 in zip(baseline.hits, scaled_clim.hits):
            self.assertAlmostEqual(h0.fused_score, h1.fused_score, places=9)

    def test_empty_candidate_pool_safe_guard(self) -> None:
        res = self.svc.recall(self.query, [])
        self.assertEqual(res.pool_status, PoolStatus.EMPTY_CANDIDATE_POOL)
        self.assertEqual(len(res.hits), 0)

    def test_zero_stock_and_strict_zero_match_status_codes(self) -> None:
        zero_stock = [
            SeedTuberBaseRecord.from_dict({**b.to_dict(), "available_bags": 0})
            for b in _sample_bases()
        ]
        res_empty = self.svc.recall(self.query, zero_stock)
        self.assertEqual(res_empty.pool_status, PoolStatus.NO_AVAILABLE_STOCK)

        strict_q = self.prep.prepare(
            {
                "request_id": "REQ-BMH-STRICT",
                "cooperative_id": "COOP-DX",
                "variety": "不存在品种Z99",
                "generation": "G1",
                "cold_tolerance_min_c": -3.5,
                "planting_altitude_m": 2000.0,
                "target_bags": 50,
                "destination_region": "GS-DINGXI",
                "latitude": 35.60,
                "longitude": 104.60,
                "requested_at": "2026-03-18T10:00:00Z",
                "strict_variety_match": True,
            }
        )
        res_zero = self.svc.recall(strict_q, _sample_bases())
        self.assertEqual(res_zero.pool_status, PoolStatus.ZERO_MATCH_RECALL)
        self.assertEqual(len(res_zero.hits), 0)

    def test_evaluate_zero_positive_labels_without_zero_division(self) -> None:
        res = self.svc.recall(self.query, _sample_bases())
        summary = self.svc.evaluate(res.hits, set(), k=5)
        self.assertEqual(summary.empty_positive_queries, 1)
        self.assertEqual(summary.ndcg_at_k, 0.0)
        self.assertEqual(summary.mrr, 0.0)
        self.assertEqual(summary.recall_at_k, 0.0)

    def test_constant_feature_welford_stability(self) -> None:
        ident_bases = [
            SeedTuberBaseRecord.from_dict({**b.to_dict(), "altitude_m": 2000.0, "cold_tolerance_c": -3.5})
            for b in _sample_bases()
        ]
        res = self.svc.recall(self.query, ident_bases)
        self.assertEqual(res.pool_status, PoolStatus.OK)
        for stats in res.path_stats.values():
            self.assertGreater(stats["std"], 0.0)


if __name__ == "__main__":
    unittest.main()
