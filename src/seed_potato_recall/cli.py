"""Command-line interface and pipeline orchestrator for seed_potato_recall."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from seed_potato_recall.base_multi_hit import BaseMultiHitService, SeedTuberBaseRecord
from seed_potato_recall.blight_ban_gate import BlightBanGateService
from seed_potato_recall.core import (
    ConfigCacheRegistry,
    SeedPotatoError,
    TuberWalStore,
    ValidationError,
    resolve_default_paths,
)
from seed_potato_recall.lot_quota_split import LotQuotaSplitService
from seed_potato_recall.order_dispatch import OrderDispatchService
from seed_potato_recall.quarantine_vault import QuarantineVaultService
from seed_potato_recall.tuber_audit_log import TuberAuditLogService
from seed_potato_recall.tuber_ips_cal import TuberIpsCalService
from seed_potato_recall.tuber_query_prep import TuberQueryPrepService


class SeedPotatoRuntime:
    """Assembles the seven independent domain services over shared WAL & config_hash cache."""

    def __init__(
        self,
        *,
        db_path: str | Path | None = None,
        export_dir: str | Path | None = None,
        policy_path: str | Path | None = None,
        rules_path: str | Path | None = None,
        bases_path: str | Path | None = None,
    ) -> None:
        defaults = resolve_default_paths()
        self.db_path = Path(db_path) if db_path is not None else defaults["db_path"]
        self.export_dir = Path(export_dir) if export_dir is not None else defaults["export_dir"]
        self.policy_path = Path(policy_path) if policy_path is not None else defaults["policy_path"]
        self.rules_path = Path(rules_path) if rules_path is not None else defaults["rules_path"]
        self.bases_path = Path(bases_path) if bases_path is not None else defaults["bases_path"]

        self.store = TuberWalStore(self.db_path)
        self.cache_registry = ConfigCacheRegistry()

        self.query_prep = TuberQueryPrepService.from_policy_file(self.policy_path)
        self.retriever = BaseMultiHitService.from_policy_file(self.policy_path)
        self.vault = QuarantineVaultService(
            self.store,
            self.cache_registry,
            initial_rules_path=self.rules_path if self.rules_path.is_file() else None,
        )
        self.gate = BlightBanGateService(vault_service=self.vault, cache_registry=self.cache_registry)
        self.calibrator = TuberIpsCalService.from_policy_file(
            self.policy_path,
            cache_registry=self.cache_registry,
        )
        self.allocator = LotQuotaSplitService.from_policy_file(self.policy_path)
        self.auditor = TuberAuditLogService(
            self.store,
            cache_registry=self.cache_registry,
            export_dir=self.export_dir,
        )

        self.default_bases: list[SeedTuberBaseRecord] = (
            BaseMultiHitService.load_bases_from_file(self.bases_path)
            if self.bases_path.is_file()
            else []
        )

        self.dispatch = OrderDispatchService(
            self.store,
            vault=self.vault,
            bases=self.default_bases,
        )

    def execute_recall(
        self,
        request_payload: dict[str, Any],
        *,
        bases_override: list[dict[str, Any] | SeedTuberBaseRecord] | None = None,
        export_file: str | Path | None = None,
    ) -> dict[str, Any]:
        """Run end-to-end recall, quarantine gate, IPS calibration, quota split, and audit."""
        query = self.query_prep.prepare(request_payload)
        bases = bases_override if bases_override is not None else self.default_bases
        snapshot = self.vault.get_active_snapshot()

        recall_res = self.retriever.recall(query, bases)
        gate_res = self.gate.evaluate(query, recall_res.hits, snapshot=snapshot)
        cal_res = self.calibrator.calibrate(query, gate_res.eligible_hits, config_hash=snapshot.config_hash)
        quota_res = self.allocator.allocate(query, cal_res)
        audit_rec = self.auditor.record_run(
            query=query,
            recall=recall_res,
            gate=gate_res,
            calibration=cal_res,
            quota_plan=quota_res,
            export_file=export_file,
        )
        return audit_rec.to_dict()

    def run_demo_suite(self, sample_requests_path: str | Path | None = None) -> dict[str, Any]:
        """Execute normal cooperative recall scenarios from sample_data."""
        req_file = (
            Path(sample_requests_path)
            if sample_requests_path is not None
            else self.bases_path.parent / "coop_recall_requests.json"
        )
        data = json.loads(req_file.read_text(encoding="utf-8"))
        normal_items = data.get("normal_requests", [])
        runs = [self.execute_recall(item) for item in normal_items]
        return {
            "mode": "demo",
            "config_hash": self.vault.get_active_snapshot().config_hash,
            "run_count": len(runs),
            "runs": runs,
        }

    def run_degraded_suite(self, sample_requests_path: str | Path | None = None) -> dict[str, Any]:
        """Execute OOD, empty-pool, UTC-boundary, and malformed payload scenarios."""
        req_file = (
            Path(sample_requests_path)
            if sample_requests_path is not None
            else self.bases_path.parent / "coop_recall_requests.json"
        )
        data = json.loads(req_file.read_text(encoding="utf-8"))
        scenarios = data.get("degraded_and_boundary_requests", [])
        outcomes: list[dict[str, Any]] = []
        for entry in scenarios:
            name = str(entry.get("scenario", "unknown"))
            payload = entry.get("request", {})
            try:
                result = self.execute_recall(payload)
                outcomes.append({"scenario": name, "status": "HANDLED", "result": result})
            except SeedPotatoError as exc:
                outcomes.append({"scenario": name, "status": "REJECTED", "error": exc.to_dict()})
        return {
            "mode": "degraded",
            "config_hash": self.vault.get_active_snapshot().config_hash,
            "scenario_count": len(outcomes),
            "outcomes": outcomes,
        }


def _load_json_arg(file_path: str | None, raw_json: str | None, label: str) -> Any:
    if file_path:
        path = Path(file_path)
        if not path.is_file():
            raise ValidationError("ERR_FILE_NOT_FOUND", f"{label} file not found: {path}")
        return json.loads(path.read_text(encoding="utf-8"))
    if raw_json:
        try:
            return json.loads(raw_json)
        except json.JSONDecodeError as exc:
            raise ValidationError("ERR_INVALID_JSON", f"Malformed JSON for {label}: {exc}") from exc
    raise ValidationError("ERR_MISSING_INPUT", f"Provide either --{label}-file or --{label}-json")


def build_parser() -> argparse.ArgumentParser:
    """Create argparse CLI parser with demo, degraded, recall, publish, rollback, and audit."""
    parser = argparse.ArgumentParser(
        prog="seed-potato-recall",
        description="Virus-free seed potato multi-path recall and late-blight quarantine engine",
    )
    parser.add_argument("--db-path", default=None, help="Override SQLite WAL path")
    parser.add_argument("--export-dir", default=None, help="Override atomic JSON export directory")

    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("demo", help="Run normal cooperative seed-potato recall scenarios")
    sub.add_parser("degraded", help="Run OOD, empty-pool, UTC-boundary, and malformed scenarios")

    p_recall = sub.add_parser("recall", help="Run multi-path recall and quarantine gate on a single request")
    p_recall.add_argument("--request-file", default=None, help="Path to request JSON file")
    p_recall.add_argument("--request-json", default=None, help="Inline JSON request payload")
    p_recall.add_argument("--export-file", default=None, help="Optional explicit export JSON path")

    p_pub = sub.add_parser("publish", help="Publish updated quarantine rules with optimistic lock")
    p_pub.add_argument("--rules-file", required=True, help="Path to quarantine rules JSON file")
    p_pub.add_argument("--expected-version", type=int, required=True, help="Expected current snapshot version")
    p_pub.add_argument("--actor", default="cli-operator", help="Operator identity")
    p_pub.add_argument("--reason", default="cli rule publish", help="Audit reason")

    p_rb = sub.add_parser("rollback", help="Roll back quarantine rules to a previous snapshot version")
    p_rb.add_argument("--target-version", type=int, required=True, help="Historical snapshot version to restore")
    p_rb.add_argument("--expected-version", type=int, required=True, help="Expected current snapshot version")
    p_rb.add_argument("--actor", default="cli-operator", help="Operator identity")
    p_rb.add_argument("--reason", default="cli rule rollback", help="Audit reason")

    p_audit = sub.add_parser("audit", help="Query archived recall pools and quarantine intercept tickets")
    p_audit.add_argument("--run-id", default=None, help="Filter by specific run_id")
    p_audit.add_argument("--active-only", action="store_true", help="Filter runs matching active config_hash")
    p_audit.add_argument("--limit", type=int, default=20, help="Maximum number of audit records")
    p_audit.add_argument("--export-file", default=None, help="Optional atomic JSON export target")

    p_dreg = sub.add_parser("dispatch-register", help="Register a bagged pending-shipment distribution order")
    p_dreg.add_argument("--order-file", required=True, help="Path to dispatch order JSON (or {'order': {...}})")

    sub.add_parser("dispatch-list", help="List dispatch orders with their effective shipping conclusion")

    p_dshow = sub.add_parser("dispatch-show", help="Show one order's effective conclusion, history, and reviews")
    p_dshow.add_argument("--order-id", required=True, help="Dispatch order id (e.g. PD-2026-SPRING-042)")
    p_dshow.add_argument("--no-refresh", action="store_true", help="Do not re-adjudicate against the active snapshot")

    p_dadj = sub.add_parser("dispatch-adjudicate", help="Adjudicate one order against the active quarantine version")
    p_dadj.add_argument("--order-id", required=True, help="Dispatch order id")

    p_drev = sub.add_parser("dispatch-review", help="Submit a review (复核) for a stopped dispatch order")
    p_drev.add_argument("--order-id", required=True, help="Dispatch order id")
    p_drev.add_argument("--reviewer", required=True, help="Reviewer identity")
    p_drev.add_argument("--decision", required=True, choices=["APPROVE", "REJECT"], help="Review decision")
    p_drev.add_argument("--note", default="", help="Review note / inspection evidence")
    p_drev.add_argument("--idempotency-key", default=None, help="Stable key making retries idempotent")
    p_drev.add_argument("--line-ids", default=None, help="Comma-separated line ids (default: all held lines)")

    p_dscn = sub.add_parser(
        "dispatch-scenario",
        help="Run the full bagged-order blight/rollback/review/idempotency narrative scenario",
    )
    p_dscn.add_argument("--scenario-file", default=None, help="Override sample_data/dispatch_scenario.json")
    p_dscn.add_argument("--report-file", default=None, help="Atomic JSON report output path")
    p_dscn.add_argument("--reset", action="store_true", help="Delete the SQLite ledger before running the scenario")

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint emitting deterministic JSON payloads."""
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "dispatch-scenario" and getattr(args, "reset", False):
            db_path = Path(args.db_path) if args.db_path else resolve_default_paths()["db_path"]
            for suffix in ("", "-wal", "-shm"):
                candidate = Path(str(db_path) + suffix) if suffix else db_path
                try:
                    candidate.unlink()
                except FileNotFoundError:
                    pass

        runtime = SeedPotatoRuntime(db_path=args.db_path, export_dir=args.export_dir)
        if args.command == "demo":
            out = runtime.run_demo_suite()
        elif args.command == "degraded":
            out = runtime.run_degraded_suite()
        elif args.command == "recall":
            req = _load_json_arg(args.request_file, args.request_json, "request")
            out = runtime.execute_recall(req, export_file=args.export_file)
        elif args.command == "publish":
            raw = json.loads(Path(args.rules_file).read_text(encoding="utf-8"))
            rules = raw.get("rules", raw) if isinstance(raw, dict) else raw
            res = runtime.vault.publish_rules(
                rules,
                expected_version=args.expected_version,
                actor=args.actor,
                reason=args.reason,
            )
            out = res.to_dict()
        elif args.command == "rollback":
            res = runtime.vault.rollback_rules(
                target_version=args.target_version,
                expected_version=args.expected_version,
                actor=args.actor,
                reason=args.reason,
            )
            out = res.to_dict()
        elif args.command == "audit":
            snap = runtime.vault.get_active_snapshot()
            summary = runtime.auditor.query_audit(
                active_snapshot=snap,
                run_id=args.run_id,
                filter_by_active_hash=bool(args.active_only),
                limit=args.limit,
            )
            out = summary.to_dict()
            if args.export_file:
                receipt = runtime.auditor.export_snapshot_report(args.export_file, out)
                out["export_receipt"] = receipt.to_dict()
        elif args.command == "dispatch-register":
            raw = json.loads(Path(args.order_file).read_text(encoding="utf-8"))
            order_payload = raw.get("order", raw) if isinstance(raw, dict) else raw
            out = runtime.dispatch.register_order(order_payload)
        elif args.command == "dispatch-list":
            out = runtime.dispatch.list_orders()
        elif args.command == "dispatch-show":
            out = runtime.dispatch.get_order_status(args.order_id, refresh=not args.no_refresh)
        elif args.command == "dispatch-adjudicate":
            out = runtime.dispatch.adjudicate_order(args.order_id)
        elif args.command == "dispatch-review":
            line_ids = (
                [part.strip() for part in args.line_ids.split(",") if part.strip()]
                if args.line_ids
                else None
            )
            out = runtime.dispatch.submit_review(
                args.order_id,
                reviewer=args.reviewer,
                decision=args.decision,
                note=args.note,
                line_ids=line_ids,
                idempotency_key=args.idempotency_key,
            )
        elif args.command == "dispatch-scenario":
            from seed_potato_recall.order_dispatch.scenario import run_dispatch_scenario

            out = run_dispatch_scenario(
                runtime,
                scenario_path=args.scenario_file,
                report_path=args.report_file,
            )
        else:
            raise ValidationError("ERR_UNKNOWN_COMMAND", f"Unknown command '{args.command}'")

        print(json.dumps(out, ensure_ascii=False, indent=2))
        return 0
    except SeedPotatoError as exc:
        print(json.dumps(exc.to_dict(), ensure_ascii=False, indent=2), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
