"""End-to-end integration tests for CLI, HTTP server, sample_data, and state propagation."""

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
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT / "src"))

from seed_potato_recall.cli import SeedPotatoRuntime, main as cli_main
from seed_potato_recall.server import create_server


def _http_request(
    base_url: str,
    method: str,
    path: str,
    body: dict | None = None,
) -> tuple[int, dict]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode("utf-8"))


class TestEndToEndPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._tmpdir.name)
        self.db_path = self.tmp_path / "e2e.sqlite3"
        self.export_dir = self.tmp_path / "exports"
        self.runtime = SeedPotatoRuntime(
            db_path=self.db_path,
            export_dir=self.export_dir,
            policy_path=PROJECT_ROOT / "configs" / "recall_calibration_policy.json",
            rules_path=PROJECT_ROOT / "configs" / "quarantine_ban_rules.json",
            bases_path=PROJECT_ROOT / "sample_data" / "seed_tuber_bases.json",
        )
        self.server = create_server("127.0.0.1", 0, runtime=self.runtime)
        self.port = self.server.server_address[1]
        self.base_url = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=3)
        self._tmpdir.cleanup()

    def test_http_healthz_and_routes_catalog(self) -> None:
        status, health = _http_request(self.base_url, "GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(health["status"], "ok")
        self.assertEqual(health["wal_mode"], "wal")
        self.assertEqual(health["active_version"], 1)

        r_status, routes = _http_request(self.base_url, "GET", "/routes")
        self.assertEqual(r_status, 200)
        paths = {item["path"] for item in routes["routes"]}
        self.assertEqual(
            paths,
            {
                "/healthz",
                "/routes",
                "/api/tuber/recall",
                "/api/tuber/quarantine/publish",
                "/api/tuber/quarantine/rollback",
                "/api/tuber/audit",
                "/api/tuber/dispatch/orders",
                "/api/tuber/dispatch/orders/{order_id}",
                "/api/tuber/dispatch/orders/{order_id}/adjudicate",
                "/api/tuber/dispatch/orders/{order_id}/reviews",
                "/api/tuber/dispatch/orders/{order_id}/conclusions",
            },
        )

    def test_http_recall_and_malformed_400_handling(self) -> None:
        sample_reqs = json.loads((PROJECT_ROOT / "sample_data" / "coop_recall_requests.json").read_text("utf-8"))
        req_payload = sample_reqs["normal_requests"][1]  # 青薯9号, G1, Weining blocked vs Xining cleared
        status, res = _http_request(self.base_url, "POST", "/api/tuber/recall", req_payload)
        self.assertEqual(status, 200)
        self.assertEqual(res["total_allocated_bags"], 245)
        self.assertTrue(res["quota_plan"]["conservation_verified"])
        intercepted_ids = {t["base_id"] for t in res["gate_decision"]["intercept_tickets"]}
        self.assertIn("BASE-WN-01", intercepted_ids)
        allocated_ids = {a["base_id"] for a in res["quota_plan"]["allocations"]}
        self.assertNotIn("BASE-WN-01", allocated_ids)

        bad_status, bad_err = _http_request(
            self.base_url,
            "POST",
            "/api/tuber/recall",
            {**req_payload, "target_bags": -5},
        )
        self.assertEqual(bad_status, 400)
        self.assertEqual(bad_err["error_code"], "ERR_INVALID_QUANTITY")

    def test_http_publish_rollback_and_cross_module_config_hash_propagation(self) -> None:
        ledger = json.loads((PROJECT_ROOT / "sample_data" / "phytosanitary_ledger.json").read_text("utf-8"))
        base_rules = json.loads((PROJECT_ROOT / "configs" / "quarantine_ban_rules.json").read_text("utf-8"))["rules"]
        # Add Dingxi late_blight_ban so BASE-DX-01/BASE-DX-02 become blocked!
        updated_rules = base_rules + [
            {
                "rule_id": "RULE-BLIGHT-DX-E2E",
                "category": "late_blight_ban",
                "target_zones": ["GS-DINGXI"],
                "affected_generations": ["G0", "G1", "G2"],
                "action": "BLOCK",
                "reason_code": "ERR_LATE_BLIGHT_ACTIVE_ZONE",
                "effective_from": "2026-03-01T00:00:00Z",
                "effective_to": "2026-06-01T00:00:00Z",
            }
        ] + ledger["publish_update_scenario"]["new_rules"]

        pub_status, pub_res = _http_request(
            self.base_url,
            "POST",
            "/api/tuber/quarantine/publish",
            {"rules": updated_rules, "expected_version": 1, "actor": "e2e", "reason": "ban dingxi"},
        )
        self.assertEqual(pub_status, 200)
        self.assertEqual(pub_res["version"], 2)
        self.assertTrue(pub_res["invalidation"]["invalidated"])
        self.assertEqual(
            set(pub_res["invalidation"]["cleared_modules"]),
            {"blight_ban_gate", "tuber_audit_log", "tuber_ips_cal"},
        )

        # Stale version 1 must return 409 ERR_STALE_VERSION
        stale_status, stale_err = _http_request(
            self.base_url,
            "POST",
            "/api/tuber/quarantine/publish",
            {"rules": updated_rules, "expected_version": 1, "actor": "stale", "reason": "conflict"},
        )
        self.assertEqual(stale_status, 409)
        self.assertEqual(stale_err["error_code"], "ERR_STALE_VERSION")

        # Recall now must intercept BASE-DX-01 under v2 config_hash
        sample_reqs = json.loads((PROJECT_ROOT / "sample_data" / "coop_recall_requests.json").read_text("utf-8"))
        _, rec_v2 = _http_request(self.base_url, "POST", "/api/tuber/recall", sample_reqs["normal_requests"][0])
        self.assertEqual(rec_v2["config_hash"], pub_res["config_hash"])
        intercepted_v2 = {t["base_id"] for t in rec_v2["gate_decision"]["intercept_tickets"]}
        self.assertIn("BASE-DX-01", intercepted_v2)

        # Rollback to version 1 restores BASE-DX-01 eligibility
        rb_status, rb_res = _http_request(
            self.base_url,
            "POST",
            "/api/tuber/quarantine/rollback",
            {"target_version": 1, "expected_version": 2, "actor": "e2e", "reason": "lift dingxi ban"},
        )
        self.assertEqual(rb_status, 200)
        self.assertEqual(rb_res["version"], 3)

        _, rec_v3 = _http_request(self.base_url, "POST", "/api/tuber/recall", sample_reqs["normal_requests"][0])
        self.assertEqual(rec_v3["config_hash"], rb_res["config_hash"])
        intercepted_v3 = {t["base_id"] for t in rec_v3["gate_decision"]["intercept_tickets"]}
        self.assertNotIn("BASE-DX-01", intercepted_v3)

        audit_status, audit_res = _http_request(self.base_url, "GET", "/api/tuber/audit")
        self.assertEqual(audit_status, 200)
        self.assertEqual(audit_res["run_count"], 2)

    def test_sample_data_demo_and_degraded_suites(self) -> None:
        demo = self.runtime.run_demo_suite()
        self.assertEqual(demo["run_count"], 3)
        for run in demo["runs"]:
            self.assertFalse(run["is_ood"])
            self.assertTrue(run["quota_plan"]["conservation_verified"])

        degraded = self.runtime.run_degraded_suite()
        self.assertEqual(degraded["scenario_count"], 4)
        by_name = {item["scenario"]: item for item in degraded["outcomes"]}
        self.assertEqual(by_name["ood_non_seed_tuber_query"]["result"]["calibration_status"], "OOD_REJECTED")
        self.assertEqual(by_name["empty_pool_zero_stock_variety"]["result"]["pool_status"], "ZERO_MATCH_RECALL")
        self.assertEqual(by_name["malformed_negative_tonnage"]["status"], "REJECTED")
        self.assertEqual(by_name["malformed_negative_tonnage"]["error"]["error_code"], "ERR_INVALID_GENERATION")
        # Boundary exact end 2026-04-15T00:00:00Z excludes frost embargo on BASE-WC-01
        boundary_tickets = by_name["frost_window_boundary_exact_end"]["result"]["gate_decision"]["intercept_tickets"]
        self.assertNotIn("BASE-WC-01", {t["base_id"] for t in boundary_tickets})

    def test_cli_demo_degraded_publish_rollback_and_audit_roundtrip(self) -> None:
        cli_db = self.tmp_path / "cli.sqlite3"
        cli_exp = self.tmp_path / "cli_exports"

        def _run_cli(args: list[str]) -> tuple[int, dict]:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli_main(["--db-path", str(cli_db), "--export-dir", str(cli_exp), *args])
            return rc, json.loads(buf.getvalue())

        rc_demo, out_demo = _run_cli(["demo"])
        self.assertEqual(rc_demo, 0)
        self.assertEqual(out_demo["run_count"], 3)

        rc_deg, out_deg = _run_cli(["degraded"])
        self.assertEqual(rc_deg, 0)
        self.assertEqual(out_deg["scenario_count"], 4)

        rules_file = PROJECT_ROOT / "configs" / "quarantine_ban_rules.json"
        rc_pub, out_pub = _run_cli(
            ["publish", "--rules-file", str(rules_file), "--expected-version", "1", "--actor", "cli-test"]
        )
        self.assertEqual(rc_pub, 0)
        self.assertEqual(out_pub["version"], 2)

        rc_rb, out_rb = _run_cli(
            ["rollback", "--target-version", "1", "--expected-version", "2", "--actor", "cli-test"]
        )
        self.assertEqual(rc_rb, 0)
        self.assertEqual(out_rb["version"], 3)

        export_target = self.tmp_path / "cli_audit_export.json"
        rc_aud, out_aud = _run_cli(["audit", "--export-file", str(export_target)])
        self.assertEqual(rc_aud, 0)
        self.assertGreaterEqual(out_aud["run_count"], 3)
        self.assertTrue(export_target.is_file())

    def test_unordered_phytosanitary_ledger_produces_identical_config_hash(self) -> None:
        ledger = json.loads((PROJECT_ROOT / "sample_data" / "phytosanitary_ledger.json").read_text("utf-8"))
        unordered = ledger["rules_unordered"]
        rt_a = SeedPotatoRuntime(db_path=self.tmp_path / "a.sqlite3")
        rt_b = SeedPotatoRuntime(db_path=self.tmp_path / "b.sqlite3")
        pub_a = rt_a.vault.publish_rules(unordered, expected_version=1, actor="a", reason="fwd")
        pub_b = rt_b.vault.publish_rules(list(reversed(unordered)), expected_version=1, actor="b", reason="rev")
        self.assertEqual(pub_a.config_hash, pub_b.config_hash)


if __name__ == "__main__":
    unittest.main()
