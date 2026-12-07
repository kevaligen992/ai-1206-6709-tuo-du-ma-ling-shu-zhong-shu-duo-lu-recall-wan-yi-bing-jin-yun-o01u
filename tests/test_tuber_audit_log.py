"""Unit tests for tuber_audit_log WAL persistence, cache invalidation, and atomic export."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from seed_potato_recall.base_multi_hit import BaseMultiHitService, SeedTuberBaseRecord
from seed_potato_recall.blight_ban_gate import BlightBanGateService
from seed_potato_recall.core import ConfigCacheRegistry, TuberWalStore
from seed_potato_recall.lot_quota_split import LotQuotaSplitService
from seed_potato_recall.quarantine_vault import QuarantineVaultService
from seed_potato_recall.tuber_audit_log import TuberAuditLogService
from seed_potato_recall.tuber_ips_cal import TuberIpsCalService
from seed_potato_recall.tuber_query_prep import TuberQueryPrepService


class TestTuberAuditLog(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmpdir.name)
        self.store = TuberWalStore(self.tmp_path / "audit.sqlite3")
        self.registry = ConfigCacheRegistry()
        self.export_dir = self.tmp_path / "exports"

        self.prep = TuberQueryPrepService()
        self.retriever = BaseMultiHitService(top_k=5)
        self.vault = QuarantineVaultService(self.store, self.registry)
        self.vault.seed_rules(
            [
                {
                    "rule_id": "RULE-BLIGHT-WN",
                    "category": "late_blight_ban",
                    "target_zones": ["GZ-WEINING"],
                    "affected_generations": ["G0", "G1", "G2"],
                    "action": "BLOCK",
                    "reason_code": "ERR_LATE_BLIGHT_ACTIVE_ZONE",
                    "effective_from": "2026-03-01T00:00:00Z",
                    "effective_to": "2026-06-01T00:00:00Z",
                },
                {
                    "rule_id": "RULE-DEFAULT-OK",
                    "category": "default",
                    "target_zones": ["*"],
                    "affected_generations": ["G0", "G1", "G2"],
                    "action": "ALLOW_WITH_CERT",
                    "reason_code": "OK_PHYTOSANITARY_CLEARED",
                    "effective_from": "2026-01-01T00:00:00Z",
                    "effective_to": "2027-01-01T00:00:00Z",
                    "max_virus_rate_pct": 3.5,
                },
            ]
        )
        self.gate = BlightBanGateService(vault_service=self.vault, cache_registry=self.registry)
        self.cal = TuberIpsCalService(cache_registry=self.registry)
        self.alloc = LotQuotaSplitService()
        self.auditor = TuberAuditLogService(self.store, self.registry, export_dir=self.export_dir)

        self.bases = [
            SeedTuberBaseRecord.from_dict(
                {
                    "base_id": "DX-1",
                    "base_name": "定西原种站",
                    "zone_code": "GS-DINGXI",
                    "province": "甘肃",
                    "variety": "陇薯7号",
                    "variety_aliases": [],
                    "generation": "G1",
                    "trait_tags": ["抗旱", "脱毒原种"],
                    "altitude_m": 2050.0,
                    "cold_tolerance_c": -3.5,
                    "maturity_days": 115,
                    "starch_pct": 18.0,
                    "latitude": 35.58,
                    "longitude": 104.62,
                    "available_bags": 500,
                    "virus_rate_pct": 0.4,
                    "cellar_temp_c": 2.4,
                    "corridor_temp_c": 3.0,
                    "exposure_position": 2,
                    "logged_propensity": 0.4,
                }
            ),
            SeedTuberBaseRecord.from_dict(
                {
                    "base_id": "WN-1",
                    "base_name": "威宁种薯场",
                    "zone_code": "GZ-WEINING",
                    "province": "贵州",
                    "variety": "陇薯7号",
                    "variety_aliases": [],
                    "generation": "G1",
                    "trait_tags": ["抗晚疫病", "脱毒原种"],
                    "altitude_m": 2200.0,
                    "cold_tolerance_c": -2.0,
                    "maturity_days": 116,
                    "starch_pct": 16.5,
                    "latitude": 26.86,
                    "longitude": 104.28,
                    "available_bags": 600,
                    "virus_rate_pct": 0.5,
                    "cellar_temp_c": 3.0,
                    "corridor_temp_c": 7.0,
                    "exposure_position": 1,
                    "logged_propensity": 0.85,
                }
            ),
        ]

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _run_once(self, req_id: str = "REQ-AUD-1"):
        q = self.prep.prepare(
            {
                "request_id": req_id,
                "cooperative_id": "COOP-DX",
                "variety": "陇薯7号",
                "generation": "G1",
                "cold_tolerance_min_c": -3.5,
                "planting_altitude_m": 2050.0,
                "target_bags": 100,
                "destination_region": "GS-DINGXI",
                "latitude": 35.58,
                "longitude": 104.62,
                "requested_at": "2026-03-20T10:00:00Z",
                "trait_tags": ["抗旱", "脱毒原种"],
            }
        )
        snap = self.vault.get_active_snapshot()
        rec = self.retriever.recall(q, self.bases)
        gate = self.gate.evaluate(q, rec.hits, snapshot=snap)
        cal = self.cal.calibrate(q, gate.eligible_hits, config_hash=snap.config_hash)
        plan = self.alloc.allocate(q, cal)
        return self.auditor.record_run(query=q, recall=rec, gate=gate, calibration=cal, quota_plan=plan)

    def test_archives_run_and_intercept_tickets_to_wal(self) -> None:
        record = self._run_once()
        self.assertEqual(record.total_allocated_bags, 100)
        self.assertEqual(record.total_intercepted, 1)
        summary = self.auditor.query_audit(active_snapshot=self.vault.get_active_snapshot())
        self.assertEqual(summary.run_count, 1)
        self.assertEqual(summary.ticket_count, 1)
        self.assertEqual(summary.intercept_tickets[0]["base_id"], "WN-1")

    def test_atomic_json_export_succeeds_without_leftover_temp_files(self) -> None:
        record = self._run_once()
        self.assertIsNotNone(record.export_receipt)
        assert record.export_receipt is not None
        self.assertEqual(record.export_receipt.status, "WRITTEN")
        exported = Path(record.export_receipt.path)
        self.assertTrue(exported.is_file())
        parsed = json.loads(exported.read_text(encoding="utf-8"))
        self.assertEqual(parsed["run_id"], record.run_id)
        leftover_tmps = list(self.export_dir.glob("*.tmp"))
        self.assertEqual(leftover_tmps, [])

    def test_readonly_export_path_returns_structured_fallback(self) -> None:
        blocker = self.tmp_path / "blocker_file"
        blocker.write_text("regular file", encoding="utf-8")
        receipt = self.auditor.export_snapshot_report(blocker / "audit.json", {"ok": False})
        self.assertEqual(receipt.status, "READ_ONLY_FALLBACK")
        self.assertEqual(receipt.error_code, "ERR_STORAGE_READONLY")

    def test_audit_summary_cache_hit_and_config_hash_invalidation(self) -> None:
        self._run_once()
        snap_v1 = self.vault.get_active_snapshot()
        s1 = self.auditor.query_audit(active_snapshot=snap_v1)
        s2 = self.auditor.query_audit(active_snapshot=snap_v1)
        self.assertFalse(s1.cache_hit)
        self.assertTrue(s2.cache_hit)

        # Publish new rule -> config_hash changes -> audit cache must invalidate
        new_rules = [r.to_dict() for r in snap_v1.rules] + [
            {
                "rule_id": "RULE-FROST-DX",
                "category": "frost_embargo",
                "target_zones": ["GS-DINGXI"],
                "affected_generations": ["G0", "G1"],
                "action": "BLOCK",
                "reason_code": "ERR_FROST_CORRIDOR_EMBARGO",
                "effective_from": "2026-03-01T00:00:00Z",
                "effective_to": "2026-04-15T00:00:00Z",
            }
        ]
        self.vault.publish_rules(new_rules, expected_version=1, actor="op", reason="freeze dingxi")
        snap_v2 = self.vault.get_active_snapshot()
        s3 = self.auditor.query_audit(active_snapshot=snap_v2)
        self.assertFalse(s3.cache_hit)
        self.assertEqual(s3.active_config_hash, snap_v2.config_hash)

    def test_filter_by_active_hash_isolates_historical_runs(self) -> None:
        self._run_once("REQ-V1")
        snap_v1 = self.vault.get_active_snapshot()
        new_rules = [r.to_dict() for r in snap_v1.rules] + [
            {
                "rule_id": "RULE-BLIGHT-HL",
                "category": "late_blight_ban",
                "target_zones": ["HLJ-HAILUN"],
                "affected_generations": ["G0", "G1", "G2"],
                "action": "BLOCK",
                "reason_code": "ERR_LATE_BLIGHT_ACTIVE_ZONE",
                "effective_from": "2026-03-01T00:00:00Z",
                "effective_to": "2026-06-01T00:00:00Z",
            }
        ]
        self.vault.publish_rules(new_rules, expected_version=1, actor="op", reason="v2")
        snap_v2 = self.vault.get_active_snapshot()
        self._run_once("REQ-V2")

        active_only = self.auditor.query_audit(active_snapshot=snap_v2, filter_by_active_hash=True)
        self.assertEqual(active_only.run_count, 1)
        self.assertEqual(active_only.runs[0]["request_id"], "REQ-V2")

    def test_filter_by_run_id_returns_single_run(self) -> None:
        rec1 = self._run_once("REQ-A")
        self._run_once("REQ-B")
        res = self.auditor.query_audit(active_snapshot=self.vault.get_active_snapshot(), run_id=rec1.run_id)
        self.assertEqual(res.run_count, 1)
        self.assertEqual(res.runs[0]["request_id"], "REQ-A")


if __name__ == "__main__":
    unittest.main()
