"""Data contracts for config-hash-bound recall audit archives and atomic exports."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class ExportReceipt:
    """Result metadata of an atomic JSON audit export attempt."""

    status: str
    path: str
    bytes_written: int = 0
    error_code: str | None = None
    reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": self.status,
            "path": self.path,
            "bytes_written": self.bytes_written,
        }
        if self.error_code:
            payload["error_code"] = self.error_code
        if self.reason:
            payload["reason"] = self.reason
        return payload


@dataclass(frozen=True)
class RecallAuditRecord:
    """Complete immutable audit record binding calibrated pool and intercept tickets."""

    run_id: str
    request_id: str
    cooperative_id: str
    config_hash: str
    snapshot_version: int
    pool_status: str
    calibration_status: str
    is_ood: bool
    total_allocated_bags: int
    total_allocated_tonnes: str
    total_intercepted: int
    created_at_utc: str
    payload: dict[str, Any]
    export_receipt: ExportReceipt | None = None

    def to_dict(self) -> dict[str, Any]:
        data = dict(self.payload)
        if self.export_receipt is not None:
            data["export_receipt"] = self.export_receipt.to_dict()
        return data


@dataclass(frozen=True)
class AuditQuerySummary:
    """Config-hash-scoped audit query output with cache hit diagnostics."""

    active_config_hash: str
    run_count: int
    ticket_count: int
    ood_count: int
    total_allocated_bags: int
    cache_hit: bool
    runs: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    intercept_tickets: tuple[dict[str, Any], ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "active_config_hash": self.active_config_hash,
            "run_count": self.run_count,
            "ticket_count": self.ticket_count,
            "ood_count": self.ood_count,
            "total_allocated_bags": self.total_allocated_bags,
            "cache_hit": self.cache_hit,
            "runs": list(self.runs),
            "intercept_tickets": list(self.intercept_tickets),
        }
