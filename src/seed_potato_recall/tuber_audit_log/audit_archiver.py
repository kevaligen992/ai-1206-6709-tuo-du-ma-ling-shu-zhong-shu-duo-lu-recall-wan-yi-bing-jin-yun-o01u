"""Audit archiving, config_hash-bound summary caching, and atomic JSON export."""

from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any

from seed_potato_recall.base_multi_hit.contracts import MultiPathRecallResult
from seed_potato_recall.blight_ban_gate.contracts import GateDecisionSummary
from seed_potato_recall.core import (
    ConfigCacheRegistry,
    TuberWalStore,
    atomic_write_json,
    utc_now_iso,
)
from seed_potato_recall.lot_quota_split.contracts import QuotaAllocationPlan
from seed_potato_recall.tuber_audit_log.contracts import (
    AuditQuerySummary,
    ExportReceipt,
    RecallAuditRecord,
)
from seed_potato_recall.tuber_ips_cal.contracts import CalibrationPoolResult
from seed_potato_recall.tuber_query_prep.contracts import NormalizedTuberQuery


def build_run_id(request_id: str, config_hash: str, timestamp_utc: str) -> str:
    """Derive a deterministic run identifier bound to request and config_hash."""
    digest = hashlib.sha256(f"{request_id}:{config_hash}:{timestamp_utc}".encode("utf-8")).hexdigest()[:12].upper()
    return f"RUN-{digest}"


class TuberAuditArchiver:
    """Persists config-hash-tagged recall runs and manages invalidated audit caches."""

    def __init__(
        self,
        store: TuberWalStore,
        cache_registry: ConfigCacheRegistry | None = None,
        *,
        export_dir: Path | None = None,
    ) -> None:
        self.store = store
        self.cache_registry = cache_registry
        self.export_dir = export_dir
        if self.cache_registry is not None:
            self.cache_registry.register_module("tuber_audit_log")

    def archive_pipeline_run(
        self,
        *,
        query: NormalizedTuberQuery,
        recall: MultiPathRecallResult,
        gate: GateDecisionSummary,
        calibration: CalibrationPoolResult,
        quota_plan: QuotaAllocationPlan,
        export_file: Path | None = None,
    ) -> RecallAuditRecord:
        """Persist recall outcome and intercept tickets into SQLite WAL and optional JSON."""
        created_at = utc_now_iso()
        run_id = build_run_id(query.request_id, gate.config_hash, created_at)
        tickets_dicts = [t.to_dict() for t in gate.intercept_tickets]

        payload: dict[str, Any] = {
            "run_id": run_id,
            "request_id": query.request_id,
            "cooperative_id": query.cooperative_id,
            "config_hash": gate.config_hash,
            "snapshot_version": gate.snapshot_version,
            "pool_status": recall.pool_status.value,
            "calibration_status": calibration.status.value,
            "is_ood": calibration.is_ood,
            "total_allocated_bags": quota_plan.total_allocated_bags,
            "total_allocated_tonnes": str(quota_plan.total_allocated_tonnes),
            "total_intercepted": len(tickets_dicts),
            "created_at_utc": created_at,
            "query": query.to_dict(),
            "recall_summary": {
                "pool_status": recall.pool_status.value,
                "candidate_count": recall.candidate_count,
                "active_stock_count": recall.active_stock_count,
                "hit_count": len(recall.hits),
                "path_stats": recall.path_stats,
            },
            "gate_decision": gate.to_dict(),
            "calibration": calibration.to_dict(),
            "quota_plan": quota_plan.to_dict(),
        }

        self.store.save_recall_audit(run_record=payload, tickets=tickets_dicts)

        if self.cache_registry is not None:
            # Clear stale audit query views for current config_hash after new run insertion
            self.cache_registry.register_module("tuber_audit_log")

        target_path = export_file
        if target_path is None and self.export_dir is not None:
            target_path = self.export_dir / f"{run_id}.json"

        receipt: ExportReceipt | None = None
        if target_path is not None:
            receipt = self.export_atomic(target_path, payload)

        return RecallAuditRecord(
            run_id=run_id,
            request_id=query.request_id,
            cooperative_id=query.cooperative_id,
            config_hash=gate.config_hash,
            snapshot_version=gate.snapshot_version,
            pool_status=recall.pool_status.value,
            calibration_status=calibration.status.value,
            is_ood=calibration.is_ood,
            total_allocated_bags=quota_plan.total_allocated_bags,
            total_allocated_tonnes=str(quota_plan.total_allocated_tonnes),
            total_intercepted=len(tickets_dicts),
            created_at_utc=created_at,
            payload=payload,
            export_receipt=receipt,
        )

    def export_atomic(self, target_path: Path, payload: dict[str, Any]) -> ExportReceipt:
        """Write JSON audit payload atomically and report read-only fallback cleanly."""
        res = atomic_write_json(target_path, payload)
        return ExportReceipt(
            status=str(res["status"]),
            path=str(res["path"]),
            bytes_written=int(res.get("bytes", 0)),
            error_code=res.get("error_code"),
            reason=res.get("reason"),
        )

    def query_summary(
        self,
        *,
        active_config_hash: str,
        run_id: str | None = None,
        filter_by_active_hash: bool = False,
        limit: int = 50,
    ) -> AuditQuerySummary:
        """Fetch audit summary cached against active_config_hash."""
        runs = self.store.query_audit_runs(
            run_id=run_id,
            config_hash=active_config_hash if filter_by_active_hash else None,
            limit=limit,
        )
        tickets = self.store.query_intercept_tickets(
            run_id=run_id,
            config_hash=active_config_hash if filter_by_active_hash else None,
            limit=limit * 4,
        )
        cache_key = f"summary:{run_id or 'ALL'}:{int(filter_by_active_hash)}:{limit}:{len(runs)}:{len(tickets)}"
        if self.cache_registry is not None:
            cached = self.cache_registry.get("tuber_audit_log", cache_key, active_config_hash)
            if isinstance(cached, AuditQuerySummary):
                return AuditQuerySummary(
                    active_config_hash=cached.active_config_hash,
                    run_count=cached.run_count,
                    ticket_count=cached.ticket_count,
                    ood_count=cached.ood_count,
                    total_allocated_bags=cached.total_allocated_bags,
                    cache_hit=True,
                    runs=cached.runs,
                    intercept_tickets=cached.intercept_tickets,
                )

        ood_count = sum(1 for r in runs if r.get("is_ood"))
        total_bags = sum(int(r.get("total_allocated_bags", 0)) for r in runs)
        summary = AuditQuerySummary(
            active_config_hash=active_config_hash,
            run_count=len(runs),
            ticket_count=len(tickets),
            ood_count=ood_count,
            total_allocated_bags=total_bags,
            cache_hit=False,
            runs=tuple(runs),
            intercept_tickets=tuple(tickets),
        )
        if self.cache_registry is not None:
            self.cache_registry.put("tuber_audit_log", cache_key, active_config_hash, summary)
        return summary
