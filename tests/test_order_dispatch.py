"""Tests for the bagged-order dispatch adjudication, scope ruling, review gate, and idempotent ledger."""

from __future__ import annotations

import contextlib
import io
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from seed_potato_recall.cli import SeedPotatoRuntime, main as cli_main  # noqa: E402
from seed_potato_recall.core import SeedPotatoError  # noqa: E402
from seed_potato_recall.order_dispatch.scenario import run_dispatch_scenario  # noqa: E402
from seed_potato_recall.server import create_server  # noqa: E402

BASELINE_RULES = json.loads(
    (PROJECT_ROOT / "configs" / "quarantine_ban_rules.json").read_text(encoding="utf-8")
)["rules"]
SCENARIO_FIXTURE = json.loads(
    (PROJECT_ROOT / "sample_data" / "dispatch_scenario.json").read_text(encoding="utf-8")
)
DX_BLIGHT_RULE = SCENARIO_FIXTURE["new_blight_rules"][0]

ORDER_ID = "PD-TEST-001"
L1 = f"{ORDER_ID}-L01"
L2 = f"{ORDER_ID}-L02"
L3 = f"{ORDER_ID}-L03"


def _order_payload(*, mode: str = "LINE_MANIFEST", order_id: str = ORDER_ID, lines: list[dict] | None = None) -> dict:
    return {
        "order_id": order_id,
        "cooperative_id": "COOP-DINGXI-LX",
        "cooperative_name": "测试合作社",
        "source_request_id": "REQ-COOP-2026-001",
        "warehouse_id": "WH-TEST",
        "order_status": "BAGGED_PENDING_SHIPMENT",
        "bag_state": "BAGS_SPLIT_AND_PACKED",
        "bag_state_label": "已拆袋分装就位、待发运",
        "reconciliation_mode": mode,
        "check_at_utc": "2026-03-18T10:00:00Z",
        "planned_ship_at_utc": "2026-03-18T16:00:00Z",
        "destination_region": "GS-DINGXI",
        "created_at_utc": "2026-03-18T09:40:00Z",
        "lines": lines or [
            {"line_id": f"{order_id}-L01", "rank_position": 1, "base_id": "BASE-DX-02", "allocated_bags": 144},
            {"line_id": f"{order_id}-L02", "rank_position": 2, "base_id": "BASE-XN-01", "allocated_bags": 86},
            {"line_id": f"{order_id}-L03", "rank_position": 3, "base_id": "BASE-DX-01", "allocated_bags": 47},
        ],
    }


def _http_request(base_url: str, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class DispatchTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmpdir.name)
        self.runtime = SeedPotatoRuntime(
            db_path=self.tmp / "dispatch.sqlite3",
            export_dir=self.tmp / "exports",
            policy_path=PROJECT_ROOT / "configs" / "recall_calibration_policy.json",
            rules_path=PROJECT_ROOT / "configs" / "quarantine_ban_rules.json",
            bases_path=PROJECT_ROOT / "sample_data" / "seed_tuber_bases.json",
        )

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def _publish_dx_ban(self, *, expected_version: int = 1) -> dict:
        return self.runtime.vault.publish_rules(
            [*BASELINE_RULES, DX_BLIGHT_RULE],
            expected_version=expected_version,
            actor="test-station",
            reason="test new dingxi blight ban",
        ).to_dict()

    def _register(self, **kwargs) -> dict:
        return self.runtime.dispatch.register_order(_order_payload(**kwargs))


class TestOrderRegistration(DispatchTestBase):
    def test_register_persists_immutable_manifest_and_lists_order(self) -> None:
        manifest = self._register()
        self.assertEqual(manifest["order_id"], ORDER_ID)
        self.assertEqual(manifest["line_count"], 3)
        self.assertEqual(manifest["total_bags"], 277)
        self.assertEqual(manifest["total_tonnes"], "13.850")
        self.assertEqual([line["rank_position"] for line in manifest["lines"]], [1, 2, 3])
        # Base ledger denormalization + embedded snapshot
        self.assertEqual(manifest["lines"][2]["zone_code"], "GS-DINGXI")
        self.assertIn("base_snapshot", manifest["lines"][2])

        listing = self.runtime.dispatch.list_orders()
        self.assertEqual(listing["order_count"], 1)
        self.assertEqual(listing["orders"][0]["order_id"], ORDER_ID)

        status = self.runtime.dispatch.get_order_status(ORDER_ID)
        self.assertEqual(status["order"]["total_bags"], 277)
        self.assertIsNotNone(status["effective_conclusion"])

    def test_duplicate_registration_same_manifest_is_idempotent_conflict_otherwise(self) -> None:
        first = self._register()
        second = self.runtime.dispatch.register_order(_order_payload())
        self.assertEqual(second["order_id"], first["order_id"])
        with self.assertRaises(SeedPotatoError) as ctx:
            self.runtime.dispatch.register_order(_order_payload(lines=[
                {"line_id": L1, "rank_position": 1, "base_id": "BASE-DX-02", "allocated_bags": 100},
            ]))
        self.assertEqual(ctx.exception.code, "ERR_ORDER_CONFLICT")
        self.assertEqual(ctx.exception.http_status, 409)

    def test_invalid_quantities_tonnage_and_unknown_base_rejected(self) -> None:
        with self.assertRaises(SeedPotatoError) as ctx:
            self.runtime.dispatch.register_order(_order_payload(order_id="PD-BAD-BAGS", lines=[
                {"line_id": "PD-BAD-BAGS-L01", "rank_position": 1, "base_id": "BASE-DX-01", "allocated_bags": 0},
            ]))
        self.assertEqual(ctx.exception.code, "ERR_ORDER_LINE_BAGS_INVALID")

        with self.assertRaises(SeedPotatoError) as ctx:
            self.runtime.dispatch.register_order(_order_payload(order_id="PD-BAD-T", lines=[
                {"line_id": "PD-BAD-T-L01", "rank_position": 1, "base_id": "BASE-DX-01",
                 "allocated_bags": 10, "allocated_tonnes": "0.600"},
            ]))
        self.assertEqual(ctx.exception.code, "ERR_ORDER_TONNAGE_MISMATCH")

        with self.assertRaises(SeedPotatoError) as ctx:
            self.runtime.dispatch.register_order(_order_payload(order_id="PD-BAD-BASE", lines=[
                {"line_id": "PD-BAD-BASE-L01", "rank_position": 1, "base_id": "BASE-NOPE", "allocated_bags": 10},
            ]))
        self.assertEqual(ctx.exception.code, "ERR_ORDER_LINE_BASE_UNKNOWN")

        with self.assertRaises(SeedPotatoError) as ctx:
            self.runtime.dispatch.get_order_status("PD-DOES-NOT-EXIST")
        self.assertEqual(ctx.exception.code, "ERR_ORDER_NOT_FOUND")
        self.assertEqual(ctx.exception.http_status, 404)


class TestScopeAdjudicationAndReview(DispatchTestBase):
    def test_v1_baseline_all_lines_ready_to_ship(self) -> None:
        self._register()
        conclusion = self.runtime.dispatch.adjudicate_order(ORDER_ID)
        active = self.runtime.vault.get_active_snapshot()
        self.assertEqual(conclusion["kind"], "READY_TO_SHIP")
        self.assertEqual(conclusion["scope"], "NONE")
        self.assertEqual(conclusion["config_hash"], active.config_hash)
        self.assertEqual(conclusion["snapshot_version"], 1)
        self.assertTrue(all(line["line_state"] == "SHIP_READY" for line in conclusion["line_decisions"]))
        self.assertTrue(conclusion["reconciliation"]["conservation_verified"])

    def test_new_blight_publish_adjucates_line_partial_hold_with_basis(self) -> None:
        self._register()
        c1 = self.runtime.dispatch.adjudicate_order(ORDER_ID)
        self.assertFalse(c1["idempotent_replay"])

        pub = self._publish_dx_ban()
        self.assertEqual(pub["version"], 2)

        c2 = self.runtime.dispatch.adjudicate_order(ORDER_ID)
        self.assertFalse(c2["idempotent_replay"])
        self.assertEqual(c2["kind"], "PARTIAL_HOLD")
        self.assertEqual(c2["scope"], "LINE_PARTIAL")
        self.assertEqual(c2["config_hash"], pub["config_hash"])
        self.assertEqual(c2["snapshot_version"], 2)

        states = {line["line_id"]: line for line in c2["line_decisions"]}
        self.assertEqual(states[L1]["line_state"], "SHIP_READY")
        self.assertEqual(states[L2]["line_state"], "SHIP_READY")
        self.assertEqual(states[L3]["line_state"], "HELD_BAN")
        self.assertTrue(states[L1]["dispatchable"])
        self.assertFalse(states[L3]["dispatchable"])

        basis = states[L3]["hold_basis"]
        self.assertEqual(basis["winning_rule_id"], "RULE-BLIGHT-DX-2026")
        self.assertEqual(basis["category"], "late_blight_ban")
        self.assertEqual(basis["priority"], 400)
        self.assertEqual(basis["reason_code"], "ERR_LATE_BLIGHT_ACTIVE_ZONE")
        self.assertEqual(basis["effective_from"], "2026-03-18T00:00:00Z")
        self.assertEqual(basis["effective_to"], "2026-06-01T00:00:00Z")
        self.assertIsNotNone(states[L3]["intercept_ticket"]["ticket_id"])
        self.assertEqual(states[L3]["intercept_ticket"]["config_hash"], pub["config_hash"])

        recon = c2["reconciliation"]
        ship_group = next(g for g in recon["dispatch_groups"] if g["group_type"] == "SHIP_NOW_SPLIT")
        hold_group = next(g for g in recon["dispatch_groups"] if g["group_type"] == "HOLD_QUARANTINE_BAN")
        self.assertEqual(ship_group["line_ids"], [L1, L2])
        self.assertEqual(ship_group["total_bags"], 230)
        self.assertEqual(ship_group["total_tonnes"], "11.500")
        self.assertEqual(hold_group["line_ids"], [L3])
        self.assertEqual(hold_group["total_bags"], 47)
        self.assertTrue(recon["conservation_verified"])
        self.assertIn("LINE_PARTIAL", c2["headline"])
        self.assertIn("RULE-BLIGHT-DX-2026", c2["headline"])
        self.assertIn(L1, "".join(c2["scope_rationale"]))

        # Identical adjudication retry is a replay and adds no conclusion row.
        c2_retry = self.runtime.dispatch.adjudicate_order(ORDER_ID)
        self.assertTrue(c2_retry["idempotent_replay"])
        self.assertEqual(c2_retry["conclusion_id"], c2["conclusion_id"])
        history = self.runtime.store.list_dispatch_conclusions(ORDER_ID)
        self.assertEqual([row["kind"] for row in history], ["READY_TO_SHIP", "PARTIAL_HOLD"])
        effective = self.runtime.store.get_effective_dispatch_conclusion(ORDER_ID)
        self.assertEqual(effective["conclusion_id"], c2["conclusion_id"])

    def test_all_lines_hit_forces_whole_order(self) -> None:
        self.runtime.dispatch.register_order(_order_payload(
            order_id="PD-ALL-HIT",
            lines=[{"line_id": "PD-ALL-HIT-L01", "rank_position": 1, "base_id": "BASE-DX-01", "allocated_bags": 47}],
        ))
        self._publish_dx_ban()
        c = self.runtime.dispatch.adjudicate_order("PD-ALL-HIT")
        self.assertEqual(c["kind"], "FULL_HOLD")
        self.assertEqual(c["scope"], "WHOLE_ORDER")
        self.assertEqual(c["line_decisions"][0]["line_state"], "HELD_BAN")

    def test_sealed_order_uses_whole_order_scope_on_single_hit(self) -> None:
        self._register(mode="ORDER_SEALED")
        self._publish_dx_ban()
        c = self.runtime.dispatch.adjudicate_order(ORDER_ID)
        self.assertEqual(c["kind"], "FULL_HOLD")
        self.assertEqual(c["scope"], "WHOLE_ORDER")
        self.assertEqual(
            {line["line_state"] for line in c["line_decisions"]},
            {"SHIP_READY", "HELD_BAN"},
        )

    def test_approve_review_blocked_while_active_ban_hits(self) -> None:
        self._register()
        self._publish_dx_ban()
        self.runtime.dispatch.adjudicate_order(ORDER_ID)
        with self.assertRaises(SeedPotatoError) as ctx:
            self.runtime.dispatch.submit_review(
                ORDER_ID,
                reviewer="reviewer",
                decision="APPROVE",
                note="try to override active ban",
                idempotency_key="bad-approve",
            )
        self.assertEqual(ctx.exception.code, "ERR_REVIEW_BAN_ACTIVE")
        self.assertEqual(ctx.exception.http_status, 409)
        self.assertEqual(self.runtime.store.list_dispatch_reviews(ORDER_ID), [])
        effective = self.runtime.store.get_effective_dispatch_conclusion(ORDER_ID)
        self.assertEqual(effective["kind"], "PARTIAL_HOLD")

    def test_rollback_requires_review_and_concurrent_retries_are_idempotent(self) -> None:
        self._register()
        c1 = self.runtime.dispatch.adjudicate_order(ORDER_ID)
        pub = self._publish_dx_ban()
        c2 = self.runtime.dispatch.adjudicate_order(ORDER_ID)

        rb = self.runtime.vault.rollback_rules(
            target_version=1,
            expected_version=pub["version"],
            actor="station",
            reason="rollback blight package",
        )
        self.assertEqual(rb.version, 3)
        self.assertEqual(rb.config_hash, c1["config_hash"])

        c3 = self.runtime.dispatch.adjudicate_order(ORDER_ID)
        self.assertEqual(c3["kind"], "REVIEW_PENDING")
        self.assertEqual(c3["scope"], "LINE_PARTIAL")
        states3 = {line["line_id"]: line["line_state"] for line in c3["line_decisions"]}
        self.assertEqual(states3[L1], "SHIP_READY")
        self.assertEqual(states3[L2], "SHIP_READY")
        self.assertEqual(states3[L3], "HELD_PENDING_REVIEW")
        # The original v2 interception basis remains traceable on the pending line.
        l3_c3 = next(line for line in c3["line_decisions"] if line["line_id"] == L3)
        self.assertEqual(l3_c3["hold_basis"]["winning_rule_id"], "RULE-BLIGHT-DX-2026")
        self.assertEqual(l3_c3["hold_basis"]["snapshot_version"], 2)

        # Concurrent identical review retries + sequential retries.
        key = "REV-TEST-L3-001"

        def _review(_index: int) -> dict:
            result = self.runtime.dispatch.submit_review(
                ORDER_ID,
                reviewer="王检疫",
                decision="APPROVE",
                note="复核合格",
                idempotency_key=key,
            )
            return {
                "replayed": result["replayed"],
                "review_id": result["review"]["review_id"],
                "conclusion_id": result["conclusion"]["conclusion_id"],
            }

        with ThreadPoolExecutor(max_workers=8) as pool:
            storm = list(pool.map(_review, range(8)))
        sequential = [_review(i) for i in range(3)]
        calls = storm + sequential

        reviews = self.runtime.store.list_dispatch_reviews(ORDER_ID)
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0]["line_ids"], [L3])
        self.assertEqual(sum(1 for call in calls if not call["replayed"]), 1)
        self.assertEqual(len({call["conclusion_id"] for call in calls}), 1)
        c4_id = calls[0]["conclusion_id"]

        history = self.runtime.store.list_dispatch_conclusions(ORDER_ID)
        self.assertEqual(len(history), 4)
        self.assertEqual([row["kind"] for row in history], [
            "READY_TO_SHIP", "PARTIAL_HOLD", "REVIEW_PENDING", "RELEASED_AFTER_REVIEW",
        ])
        self.assertEqual([row["conclusion_id"] for row in history][-1], c4_id)

        status = self.runtime.dispatch.get_order_status(ORDER_ID)
        self.assertTrue(status["version_consistent"])
        self.assertEqual(status["active_snapshot"]["version"], 3)
        self.assertEqual(status["active_snapshot"]["config_hash"], c1["config_hash"])
        self.assertEqual(status["effective_conclusion"]["conclusion_id"], c4_id)
        l3_final = next(
            line for line in status["effective_conclusion"]["line_decisions"] if line["line_id"] == L3
        )
        self.assertEqual(l3_final["line_state"], "REVIEW_RELEASED")
        self.assertEqual(l3_final["review"]["reviewer"], "王检疫")
        self.assertIn("RELEASED_AFTER_REVIEW", status["headline"])

    def test_reject_review_upholds_hold_and_retry_dedups_without_key(self) -> None:
        self._register()
        pub = self._publish_dx_ban()
        self.runtime.dispatch.adjudicate_order(ORDER_ID)
        self.runtime.vault.rollback_rules(target_version=1, expected_version=pub["version"])
        self.runtime.dispatch.adjudicate_order(ORDER_ID)

        first = self.runtime.dispatch.submit_review(
            ORDER_ID, reviewer="reviewer", decision="REJECT", note="证书不全"
        )
        self.assertFalse(first["replayed"])
        self.assertEqual(first["conclusion"]["kind"], "REVIEW_PENDING")
        l3 = next(line for line in first["conclusion"]["line_decisions"] if line["line_id"] == L3)
        self.assertEqual(l3["line_state"], "HELD_REVIEW_REJECTED")

        retry = self.runtime.dispatch.submit_review(
            ORDER_ID, reviewer="reviewer", decision="REJECT", note="证书不全"
        )
        self.assertTrue(retry["replayed"])
        self.assertEqual(retry["review"]["review_id"], first["review"]["review_id"])
        self.assertEqual(len(self.runtime.store.list_dispatch_reviews(ORDER_ID)), 1)

    def test_concurrent_publish_has_single_optimistic_winner(self) -> None:
        rules = [*BASELINE_RULES, DX_BLIGHT_RULE]
        outcomes: list[dict] = []
        lock = threading.Lock()

        def _publish(actor: str) -> None:
            try:
                result = self.runtime.vault.publish_rules(
                    rules, expected_version=1, actor=actor, reason="race"
                )
                with lock:
                    outcomes.append({"actor": actor, "ok": True, "version": result.version})
            except SeedPotatoError as exc:
                with lock:
                    outcomes.append({"actor": actor, "ok": False, "code": exc.code})

        threads = [threading.Thread(target=_publish, args=(f"pub-{i}",)) for i in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        committed = [item for item in outcomes if item["ok"]]
        rejected = [item for item in outcomes if not item["ok"]]
        self.assertEqual(len(committed), 1)
        self.assertEqual(committed[0]["version"], 2)
        self.assertEqual(len(rejected), 1)
        self.assertEqual(rejected[0]["code"], "ERR_STALE_VERSION")
        self.assertEqual([snap["version"] for snap in self.runtime.vault.list_history()], [1, 2])


class TestScenarioRunnerAndHttpCli(DispatchTestBase):
    def test_scenario_runner_reports_all_invariants(self) -> None:
        report_path = self.tmp / "scenario_report.json"
        report = run_dispatch_scenario(self.runtime, report_path=report_path)
        self.assertTrue(report["all_invariants_verified"], msg=json.dumps(report["checks"], ensure_ascii=False, indent=1))
        self.assertTrue(report_path.is_file())
        self.assertIn("PARTIAL_HOLD", report["headline_embargo_moment"])
        self.assertIn("RULE-BLIGHT-DX-2026", report["headline_embargo_moment"])
        self.assertIn("RELEASED_AFTER_REVIEW", report["headline_final_after_review"])

        status = self.runtime.dispatch.get_order_status(SCENARIO_FIXTURE["order"]["order_id"])
        self.assertTrue(status["version_consistent"])
        self.assertEqual(status["active_snapshot"]["version"], 3)

    def test_http_dispatch_routes_full_lifecycle(self) -> None:
        server = create_server("127.0.0.1", 0, runtime=self.runtime)
        port = server.server_address[1]
        base_url = f"http://127.0.0.1:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            status, listing = _http_request(base_url, "GET", "/api/tuber/dispatch/orders")
            self.assertEqual(status, 200)
            self.assertEqual(listing["order_count"], 0)

            status, registered = _http_request(
                base_url, "POST", "/api/tuber/dispatch/orders", _order_payload()
            )
            self.assertEqual(status, 200)
            self.assertTrue(registered["registered"])

            status, view = _http_request(base_url, "GET", f"/api/tuber/dispatch/orders/{ORDER_ID}")
            self.assertEqual(status, 200)
            self.assertEqual(view["effective_conclusion"]["kind"], "READY_TO_SHIP")
            self.assertTrue(view["version_consistent"])

            status, adjudged = _http_request(
                base_url, "POST", f"/api/tuber/dispatch/orders/{ORDER_ID}/adjudicate", {}
            )
            self.assertEqual(status, 200)
            self.assertTrue(adjudged["idempotent_replay"])

            status, pub = _http_request(
                base_url,
                "POST",
                "/api/tuber/quarantine/publish",
                {"rules": [*BASELINE_RULES, DX_BLIGHT_RULE], "expected_version": 1, "actor": "http"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(pub["version"], 2)

            status, view = _http_request(base_url, "GET", f"/api/tuber/dispatch/orders/{ORDER_ID}")
            self.assertEqual(status, 200)
            self.assertEqual(view["effective_conclusion"]["kind"], "PARTIAL_HOLD")
            self.assertEqual(view["effective_conclusion"]["scope"], "LINE_PARTIAL")

            status, rb = _http_request(
                base_url,
                "POST",
                "/api/tuber/quarantine/rollback",
                {"target_version": 1, "expected_version": 2, "actor": "http"},
            )
            self.assertEqual(status, 200)
            self.assertEqual(rb["version"], 3)

            status, pending = _http_request(
                base_url, "POST", f"/api/tuber/dispatch/orders/{ORDER_ID}/adjudicate", {}
            )
            self.assertEqual(status, 200)
            self.assertEqual(pending["kind"], "REVIEW_PENDING")

            review_body = {
                "reviewer": "http-reviewer",
                "decision": "APPROVE",
                "note": "http 复核通过",
                "idempotency_key": "HTTP-REVIEW-001",
            }
            status, reviewed = _http_request(
                base_url, "POST", f"/api/tuber/dispatch/orders/{ORDER_ID}/reviews", review_body
            )
            self.assertEqual(status, 200)
            self.assertFalse(reviewed["replayed"])
            self.assertEqual(reviewed["conclusion"]["kind"], "RELEASED_AFTER_REVIEW")

            status, retry = _http_request(
                base_url, "POST", f"/api/tuber/dispatch/orders/{ORDER_ID}/reviews", review_body
            )
            self.assertEqual(status, 200)
            self.assertTrue(retry["replayed"])
            self.assertEqual(retry["conclusion"]["conclusion_id"], reviewed["conclusion"]["conclusion_id"])

            status, history = _http_request(
                base_url, "GET", f"/api/tuber/dispatch/orders/{ORDER_ID}/conclusions"
            )
            self.assertEqual(status, 200)
            self.assertEqual(history["conclusion_count"], 4)

            status, missing = _http_request(base_url, "GET", "/api/tuber/dispatch/orders/PD-NOPE")
            self.assertEqual(status, 404)
            self.assertEqual(missing["error_code"], "ERR_ORDER_NOT_FOUND")

            status, blocked = _http_request(
                base_url,
                "POST",
                "/api/tuber/quarantine/publish",
                {"rules": [*BASELINE_RULES, DX_BLIGHT_RULE], "expected_version": 1},
            )
            self.assertEqual(status, 409)
            self.assertEqual(blocked["error_code"], "ERR_STALE_VERSION")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=3)

    def test_cli_dispatch_scenario_command_roundtrip(self) -> None:
        cli_db = self.tmp / "cli_scenario.sqlite3"
        report_file = self.tmp / "cli_report.json"
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main([
                "--db-path", str(cli_db),
                "dispatch-scenario",
                "--reset",
                "--report-file", str(report_file),
            ])
        self.assertEqual(rc, 0)
        report = json.loads(buf.getvalue())
        self.assertTrue(report["all_invariants_verified"])
        self.assertTrue(report_file.is_file())

        show_buf = io.StringIO()
        with contextlib.redirect_stdout(show_buf):
            rc_show = cli_main([
                "--db-path", str(cli_db),
                "dispatch-show",
                "--order-id", SCENARIO_FIXTURE["order"]["order_id"],
            ])
        self.assertEqual(rc_show, 0)
        show = json.loads(show_buf.getvalue())
        self.assertTrue(show["version_consistent"])
        self.assertEqual(show["effective_conclusion"]["kind"], "RELEASED_AFTER_REVIEW")


if __name__ == "__main__":
    unittest.main()
