"""Unit tests for blight_ban_gate priority arbitration and UTC interval semantics."""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from seed_potato_recall.base_multi_hit import BaseCandidateHit, SeedTuberBaseRecord
from seed_potato_recall.blight_ban_gate import BlightBanGateService
from seed_potato_recall.core import ConfigCacheRegistry
from seed_potato_recall.tuber_query_prep import TuberQueryPrepService


def _make_hit(
    base_id: str,
    zone_code: str,
    *,
    generation: str = "G1",
    virus_rate_pct: float = 0.5,
    corridor_temp_c: float = 2.0,
) -> BaseCandidateHit:
    base = SeedTuberBaseRecord.from_dict(
        {
            "base_id": base_id,
            "base_name": f"基地-{base_id}",
            "zone_code": zone_code,
            "province": "测试",
            "variety": "青薯9号",
            "variety_aliases": [],
            "generation": generation,
            "trait_tags": ["脱毒原种"],
            "altitude_m": 2200.0,
            "cold_tolerance_c": -3.0,
            "maturity_days": 115,
            "starch_pct": 16.5,
            "latitude": 26.86,
            "longitude": 104.28,
            "available_bags": 500,
            "virus_rate_pct": virus_rate_pct,
            "cellar_temp_c": 2.5,
            "corridor_temp_c": corridor_temp_c,
            "exposure_position": 2,
            "logged_propensity": 0.4,
        }
    )
    return BaseCandidateHit(
        base=base,
        raw_path_scores={"agronomic_trait_inverted": 5.0},
        quantile_scores={"agronomic_trait_inverted": 1.0},
        rrf_scores={"agronomic_trait_inverted": 0.03},
        z_scores={"agronomic_trait_inverted": 1.0},
        fused_score=0.9,
        fused_rank=1,
        distance_km=120.0,
    )


def _conflict_rules() -> list[dict]:
    return [
        {
            "rule_id": "R-DEFAULT",
            "category": "default",
            "target_zones": ["*"],
            "affected_generations": ["G0", "G1", "G2"],
            "action": "ALLOW_WITH_CERT",
            "reason_code": "OK_PHYTOSANITARY_CLEARED",
            "effective_from": "2026-01-01T00:00:00Z",
            "effective_to": "2027-01-01T00:00:00Z",
            "max_virus_rate_pct": 3.5,
        },
        {
            "rule_id": "R-VIRUS",
            "category": "virus_threshold",
            "target_zones": ["*"],
            "affected_generations": ["G0", "G1"],
            "action": "BLOCK_ON_EXCEED",
            "reason_code": "ERR_VIRUS_INCIDENCE_EXCEEDED",
            "effective_from": "2026-01-01T00:00:00Z",
            "effective_to": "2027-01-01T00:00:00Z",
            "max_virus_rate_pct": 1.2,
        },
        {
            "rule_id": "R-FROST",
            "category": "frost_embargo",
            "target_zones": ["GZ-WEINING", "NM-WUCHUAN"],
            "affected_generations": ["G0", "G1", "G2"],
            "action": "BLOCK",
            "reason_code": "ERR_FROST_CORRIDOR_EMBARGO",
            "effective_from": "2026-03-01T00:00:00Z",
            "effective_to": "2026-04-15T00:00:00Z",
        },
        {
            "rule_id": "R-BLIGHT",
            "category": "late_blight_ban",
            "target_zones": ["GZ-WEINING"],
            "affected_generations": ["G0", "G1", "G2"],
            "action": "BLOCK",
            "reason_code": "ERR_LATE_BLIGHT_ACTIVE_ZONE",
            "effective_from": "2026-03-01T00:00:00Z",
            "effective_to": "2026-06-01T00:00:00Z",
        },
    ]


class TestBlightBanGate(unittest.TestCase):
    def setUp(self) -> None:
        self.prep = TuberQueryPrepService()
        self.registry = ConfigCacheRegistry()
        self.gate = BlightBanGateService(cache_registry=self.registry)

    def _query(self, requested_at: str = "2026-03-20T10:00:00Z", region: str = "GS-DINGXI"):
        return self.prep.prepare(
            {
                "request_id": "REQ-BG-01",
                "cooperative_id": "COOP-1",
                "variety": "青薯9号",
                "generation": "G1",
                "cold_tolerance_min_c": -3.0,
                "planting_altitude_m": 2100.0,
                "target_bags": 100,
                "destination_region": region,
                "latitude": 35.58,
                "longitude": 104.62,
                "requested_at": requested_at,
            }
        )

    def test_priority_hierarchy_late_blight_beats_frost_and_virus(self) -> None:
        hit = _make_hit("WN-1", "GZ-WEINING", virus_rate_pct=2.1)
        summary = self.gate.evaluate_with_raw_rules(
            self._query(),
            [hit],
            _conflict_rules(),
            config_hash="hash-v1",
        )
        self.assertEqual(len(summary.eligible_hits), 0)
        self.assertEqual(len(summary.intercept_tickets), 1)
        ticket = summary.intercept_tickets[0]
        self.assertEqual(ticket.winning_rule_id, "R-BLIGHT")
        self.assertEqual(ticket.priority, 400)
        self.assertEqual(ticket.shadowed_rule_ids, ("R-FROST", "R-VIRUS", "R-DEFAULT"))

    def test_rule_order_invariance_when_shuffled(self) -> None:
        hit = _make_hit("WN-1", "GZ-WEINING", virus_rate_pct=2.1)
        rules = _conflict_rules()
        res_forward = self.gate.evaluate_with_raw_rules(self._query(), [hit], rules, config_hash="h1")
        res_reversed = self.gate.evaluate_with_raw_rules(self._query(), [hit], list(reversed(rules)), config_hash="h2")
        self.assertEqual(
            res_forward.intercept_tickets[0].winning_rule_id,
            res_reversed.intercept_tickets[0].winning_rule_id,
        )
        self.assertEqual(
            res_forward.intercept_tickets[0].shadowed_rule_ids,
            res_reversed.intercept_tickets[0].shadowed_rule_ids,
        )

    def test_half_open_utc_boundary_start_included_end_excluded(self) -> None:
        hit = _make_hit("WC-1", "NM-WUCHUAN", virus_rate_pct=0.4)
        # Exact start timestamp 2026-03-01T00:00:00Z -> included in R-FROST [start, end)
        at_start = self.gate.evaluate_with_raw_rules(
            self._query("2026-03-01T00:00:00Z"),
            [hit],
            _conflict_rules(),
            config_hash="h-bound",
        )
        self.assertEqual(len(at_start.intercept_tickets), 1)
        self.assertEqual(at_start.intercept_tickets[0].winning_rule_id, "R-FROST")

        # Exact end timestamp 2026-04-15T00:00:00Z -> excluded from R-FROST, falls through to R-DEFAULT
        at_end = self.gate.evaluate_with_raw_rules(
            self._query("2026-04-15T00:00:00Z"),
            [hit],
            _conflict_rules(),
            config_hash="h-bound",
        )
        self.assertEqual(len(at_end.eligible_hits), 1)
        self.assertEqual(at_end.verdicts[0].winning_rule_id, "R-DEFAULT")

    def test_timezone_offset_equivalent_hits_same_window(self) -> None:
        hit = _make_hit("WC-1", "NM-WUCHUAN", virus_rate_pct=0.4)
        # 2026-04-15T08:00:00+08:00 == 2026-04-15T00:00:00Z (exact end -> excluded)
        res_plus8 = self.gate.evaluate_with_raw_rules(
            self._query("2026-04-15T08:00:00+08:00"),
            [hit],
            _conflict_rules(),
            config_hash="h-tz",
        )
        self.assertEqual(len(res_plus8.eligible_hits), 1)

    def test_virus_threshold_blocks_high_pvy_base(self) -> None:
        hit = _make_hit("LT-1", "GS-LINTAO", generation="G1", virus_rate_pct=1.48)
        summary = self.gate.evaluate_with_raw_rules(
            self._query(),
            [hit],
            _conflict_rules(),
            config_hash="h-virus",
        )
        self.assertEqual(len(summary.eligible_hits), 0)
        self.assertEqual(summary.intercept_tickets[0].winning_rule_id, "R-VIRUS")
        self.assertEqual(summary.intercept_tickets[0].reason_code, "ERR_VIRUS_INCIDENCE_EXCEEDED")

    def test_config_hash_cache_hit_and_invalidation(self) -> None:
        hit = _make_hit("DX-1", "GS-DINGXI", virus_rate_pct=0.4)
        self.registry.invalidate_on_hash_change("hash-v1")
        first = self.gate.evaluate_with_raw_rules(self._query(), [hit], _conflict_rules(), config_hash="hash-v1")
        second = self.gate.evaluate_with_raw_rules(self._query(), [hit], _conflict_rules(), config_hash="hash-v1")
        self.assertEqual(first.cache_misses, 1)
        self.assertEqual(second.cache_hits, 1)

        self.registry.invalidate_on_hash_change("hash-v2")
        third = self.gate.evaluate_with_raw_rules(self._query(), [hit], _conflict_rules(), config_hash="hash-v2")
        self.assertEqual(third.cache_misses, 1)
        self.assertEqual(third.cache_hits, 0)


if __name__ == "__main__":
    unittest.main()
