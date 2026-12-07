"""Unit tests for quarantine_vault WAL optimistic locking, cycles, and hash propagation."""

from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from seed_potato_recall.core import (
    ConfigCacheRegistry,
    CycleDetectedError,
    StaleVersionError,
    StorageReadOnlyError,
    TuberWalStore,
)
from seed_potato_recall.quarantine_vault import QuarantineVaultService


def _sample_rules(extra_zone: str | None = None) -> list[dict]:
    rules = [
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
            "rule_id": "RULE-DEFAULT-PASS",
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
    if extra_zone:
        rules.append(
            {
                "rule_id": f"RULE-BLIGHT-{extra_zone}",
                "category": "late_blight_ban",
                "target_zones": [extra_zone],
                "affected_generations": ["G0", "G1", "G2"],
                "action": "BLOCK",
                "reason_code": "ERR_LATE_BLIGHT_ACTIVE_ZONE",
                "effective_from": "2026-03-01T00:00:00Z",
                "effective_to": "2026-06-01T00:00:00Z",
            }
        )
    return rules


class TestQuarantineVault(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmpdir.name)
        self.db_path = self.tmp_path / "vault.sqlite3"
        self.store = TuberWalStore(self.db_path)
        self.registry = ConfigCacheRegistry()
        self.vault = QuarantineVaultService(self.store, self.registry)
        self.vault.seed_rules(_sample_rules())

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_wal_journal_mode_enabled(self) -> None:
        self.assertEqual(self.store.journal_mode(), "wal")
        snap = self.vault.get_active_snapshot()
        self.assertEqual(snap.version, 1)

    def test_optimistic_lock_rejects_stale_publish_and_rollback(self) -> None:
        pub = self.vault.publish_rules(
            _sample_rules("GS-LINTAO"),
            expected_version=1,
            actor="qa-op",
            reason="add lintao ban",
        )
        self.assertEqual(pub.version, 2)

        with self.assertRaises(StaleVersionError) as ctx:
            self.vault.publish_rules(
                _sample_rules("HE-ZHANGBEI"),
                expected_version=1,  # stale!
                actor="stale-op",
                reason="stale overwrite attempt",
            )
        self.assertEqual(ctx.exception.code, "ERR_STALE_VERSION")

        with self.assertRaises(StaleVersionError) as ctx2:
            self.vault.rollback_rules(
                target_version=1,
                expected_version=1,  # stale!
                actor="stale-op",
                reason="stale rollback",
            )
        self.assertEqual(ctx2.exception.code, "ERR_STALE_VERSION")
        self.assertEqual(self.vault.get_active_snapshot().version, 2)

    def test_rollback_creates_monotonic_version_restoring_v1_hash(self) -> None:
        v1 = self.vault.get_active_snapshot()
        v2 = self.vault.publish_rules(
            _sample_rules("GS-LINTAO"),
            expected_version=1,
            actor="op",
            reason="v2",
        )
        self.assertNotEqual(v1.config_hash, v2.config_hash)

        v3 = self.vault.rollback_rules(
            target_version=1,
            expected_version=2,
            actor="op",
            reason="restore baseline",
        )
        self.assertEqual(v3.version, 3)
        self.assertEqual(v3.config_hash, v1.config_hash)
        self.assertEqual(len(self.vault.list_history()), 3)

    def test_cycle_detection_rejects_cyclic_rule_supersession(self) -> None:
        cyclic_rules = _sample_rules()
        cyclic_rules[0]["supersedes"] = ["RULE-DEFAULT-PASS"]
        cyclic_rules[1]["supersedes"] = ["RULE-BLIGHT-WN"]
        with self.assertRaises(CycleDetectedError) as ctx:
            self.vault.publish_rules(
                cyclic_rules,
                expected_version=1,
                actor="op",
                reason="cycle test",
            )
        self.assertEqual(ctx.exception.code, "ERR_DEPENDENCY_CYCLE")
        self.assertGreaterEqual(len(ctx.exception.details["cycle_path"]), 3)

    def test_publish_invalidates_three_downstream_module_caches(self) -> None:
        v1_hash = self.vault.get_active_snapshot().config_hash
        for mod in ("blight_ban_gate", "tuber_ips_cal", "tuber_audit_log"):
            self.registry.put(mod, "k1", v1_hash, {"cached": True})
            self.assertIsNotNone(self.registry.get(mod, "k1", v1_hash))

        res = self.vault.publish_rules(
            _sample_rules("QH-XINING"),
            expected_version=1,
            actor="op",
            reason="invalidate caches",
        )
        self.assertTrue(res.invalidation["invalidated"])
        for mod in ("blight_ban_gate", "tuber_ips_cal", "tuber_audit_log"):
            self.assertIsNone(self.registry.get(mod, "k1", v1_hash))
            self.assertIsNone(self.registry.get(mod, "k1", res.config_hash))

    def test_unwritable_blocker_file_parent_triggers_readonly_fallback(self) -> None:
        # Use a regular file as parent directory so OSError/NotADirectoryError triggers even under UID 0 (root)
        blocker = self.tmp_path / "blocker_regular_file"
        blocker.write_text("not a directory", encoding="utf-8")
        ro_store = TuberWalStore(blocker / "nested.sqlite3")
        self.assertTrue(ro_store.read_only_fallback)

        ro_reg = ConfigCacheRegistry()
        ro_vault = QuarantineVaultService(ro_store, ro_reg)
        ro_vault.seed_rules(_sample_rules())
        with self.assertRaises(StorageReadOnlyError) as ctx:
            ro_vault.publish_rules(
                _sample_rules("GS-LINTAO"),
                expected_version=1,
                actor="op",
                reason="strict fail",
                strict_readonly=True,
            )
        self.assertEqual(ctx.exception.code, "ERR_STORAGE_READONLY")


if __name__ == "__main__":
    unittest.main()
