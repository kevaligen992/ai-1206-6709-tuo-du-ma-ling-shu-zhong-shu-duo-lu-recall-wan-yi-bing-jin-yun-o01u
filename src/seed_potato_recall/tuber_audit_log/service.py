"""Public facade service for config-hash-bound recall auditing and atomic exports."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from seed_potato_recall.base_multi_hit.contracts import MultiPathRecallResult
from seed_potato_recall.blight_ban_gate.contracts import GateDecisionSummary
from seed_potato_recall.core import ConfigCacheRegistry, TuberWalStore
from seed_potato_recall.lot_quota_split.contracts import QuotaAllocationPlan
from seed_potato_recall.quarantine_vault.contracts import QuarantineSnapshot
from seed_potato_recall.tuber_audit_log.audit_archiver import TuberAuditArchiver
from seed_potato_recall.tuber_audit_log.contracts import (
    AuditQuerySummary,
    ExportReceipt,
    RecallAuditRecord,
)
from seed_potato_recall.tuber_ips_cal.contracts import CalibrationPoolResult
from seed_potato_recall.tuber_query_prep.contracts import NormalizedTuberQuery


class TuberAuditLogService:
    """Manages calibrated recall pool archives, intercept tickets, and atomic exports."""

    def __init__(
        self,
        store: TuberWalStore,
        cache_registry: ConfigCacheRegistry | None = None,
        *,
        export_dir: str | Path | None = None,
    ) -> None:
        self.store = store
        self.cache_registry = cache_registry
        self.export_dir = Path(export_dir) if export_dir is not None else None
        self._archiver = TuberAuditArchiver(store, cache_registry, export_dir=self.export_dir)

    def record_run(
        self,
        *,
        query: NormalizedTuberQuery,
        recall: MultiPathRecallResult,
        gate: GateDecisionSummary,
        calibration: CalibrationPoolResult,
        quota_plan: QuotaAllocationPlan,
        export_file: str | Path | None = None,
    ) -> RecallAuditRecord:
        """Archive a completed recall + quarantine + quota pipeline run."""
        target = Path(export_file) if export_file is not None else None
        return self._archiver.archive_pipeline_run(
            query=query,
            recall=recall,
            gate=gate,
            calibration=calibration,
            quota_plan=quota_plan,
            export_file=target,
        )

    def query_audit(
        self,
        *,
        active_snapshot: QuarantineSnapshot | None = None,
        active_config_hash: str | None = None,
        run_id: str | None = None,
        filter_by_active_hash: bool = False,
        limit: int = 50,
    ) -> AuditQuerySummary:
        """Query archived recall runs and intercept tickets with config_hash cache check."""
        cfg_hash = active_config_hash
        if cfg_hash is None and active_snapshot is not None:
            cfg_hash = active_snapshot.config_hash
        if cfg_hash is None and self.cache_registry is not None:
            cfg_hash = self.cache_registry.active_hash
        cfg_hash = cfg_hash or ""
        return self._archiver.query_summary(
            active_config_hash=cfg_hash,
            run_id=run_id,
            filter_by_active_hash=filter_by_active_hash,
            limit=limit,
        )

    def export_snapshot_report(self, target_path: str | Path, report: dict[str, Any]) -> ExportReceipt:
        """Export an arbitrary audit report atomically via temp file + os.replace."""
        return self._archiver.export_atomic(Path(target_path), report)
