"""Standard-library ThreadingHTTPServer API for seed_potato_recall."""

from __future__ import annotations

import json
import os
import signal
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any
from urllib.parse import parse_qs, urlparse

from seed_potato_recall.cli import SeedPotatoRuntime
from seed_potato_recall.core import SeedPotatoError, ValidationError

ROUTE_CATALOG: list[dict[str, str]] = [
    {"method": "GET", "path": "/healthz", "description": "Service readiness and active quarantine snapshot metadata"},
    {"method": "GET", "path": "/routes", "description": "Enumerate registered HTTP API routes"},
    {"method": "POST", "path": "/api/tuber/recall", "description": "Execute multi-path recall, quarantine gate, IPS calibration, and Hamilton split"},
    {"method": "POST", "path": "/api/tuber/quarantine/publish", "description": "Publish new quarantine rules with optimistic version lock"},
    {"method": "POST", "path": "/api/tuber/quarantine/rollback", "description": "Roll back quarantine rules to a prior snapshot version"},
    {"method": "GET", "path": "/api/tuber/audit", "description": "Query config-hash-bound recall pool and intercept ticket archive"},
    {"method": "GET", "path": "/api/tuber/dispatch/orders", "description": "List bagged distribution orders with effective shipping conclusions"},
    {"method": "POST", "path": "/api/tuber/dispatch/orders", "description": "Register a bagged pending-shipment distribution order manifest"},
    {"method": "GET", "path": "/api/tuber/dispatch/orders/{order_id}", "description": "Query one order's effective version-bound conclusion, history, and reviews"},
    {"method": "POST", "path": "/api/tuber/dispatch/orders/{order_id}/adjudicate", "description": "Re-adjudicate an order against the active quarantine version"},
    {"method": "POST", "path": "/api/tuber/dispatch/orders/{order_id}/reviews", "description": "Submit an idempotent review (复核) for a stopped order"},
    {"method": "GET", "path": "/api/tuber/dispatch/orders/{order_id}/conclusions", "description": "List append-only conclusion history for an order"},
]


class SeedPotatoHttpHandler(BaseHTTPRequestHandler):
    """HTTP request handler dispatching JSON APIs to SeedPotatoRuntime."""

    runtime: SeedPotatoRuntime  # injected via subclass factory

    def log_message(self, format: str, *args: Any) -> None:
        # Suppress noisy stderr logging during test runs; structured errors are returned in JSON
        return

    def _send_json(self, status_code: int, payload: dict[str, Any]) -> None:
        body = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        self.send_response(status_code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json_body(self) -> dict[str, Any]:
        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            raise ValidationError("ERR_MISSING_BODY", "Content-Length header and JSON body are required")
        try:
            length = int(raw_len)
        except ValueError as exc:
            raise ValidationError("ERR_INVALID_CONTENT_LENGTH", f"Invalid Content-Length: {raw_len}") from exc
        if length <= 0 or length > 2_097_152:
            raise ValidationError("ERR_INVALID_BODY_SIZE", f"Request body size {length} out of bounds")
        raw_bytes = self.rfile.read(length)
        try:
            decoded = json.loads(raw_bytes.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValidationError("ERR_INVALID_JSON", f"Malformed JSON payload: {exc}") from exc
        if not isinstance(decoded, dict):
            raise ValidationError("ERR_INVALID_PAYLOAD", "Request body must be a JSON object")
        return decoded

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        path = parsed.path
        params = parse_qs(parsed.query)
        try:
            if path == "/healthz":
                snap = self.runtime.vault.get_active_snapshot()
                self._send_json(
                    HTTPStatus.OK,
                    {
                        "status": "ok",
                        "service": "seed-potato-recall",
                        "wal_mode": self.runtime.store.journal_mode(),
                        "read_only_fallback": self.runtime.store.read_only_fallback,
                        "active_version": snap.version,
                        "config_hash": snap.config_hash,
                    },
                )
                return

            if path == "/routes":
                self._send_json(HTTPStatus.OK, {"routes": ROUTE_CATALOG})
                return

            if path == "/api/tuber/audit":
                snap = self.runtime.vault.get_active_snapshot()
                run_id = params.get("run_id", [None])[0]
                active_only = params.get("active_only", ["false"])[0].lower() in {"1", "true", "yes"}
                limit_raw = params.get("limit", ["50"])[0]
                try:
                    limit = int(limit_raw)
                except ValueError as exc:
                    raise ValidationError("ERR_INVALID_QUERY_PARAM", f"Invalid limit '{limit_raw}'") from exc
                summary = self.runtime.auditor.query_audit(
                    active_snapshot=snap,
                    run_id=run_id,
                    filter_by_active_hash=active_only,
                    limit=limit,
                )
                payload = summary.to_dict()
                payload["cache_stats"] = self.runtime.cache_registry.stats()
                self._send_json(HTTPStatus.OK, payload)
                return

            dispatch_prefix = "/api/tuber/dispatch/orders"
            if path == dispatch_prefix:
                self._send_json(HTTPStatus.OK, self.runtime.dispatch.list_orders())
                return
            if path.startswith(dispatch_prefix + "/"):
                segments = [segment for segment in path[len(dispatch_prefix) + 1:].split("/") if segment]
                if len(segments) == 1 and segments[0] != "conclusions":
                    order_id = segments[0]
                    refresh_raw = params.get("refresh", ["true"])[0].lower()
                    refresh = refresh_raw in {"1", "true", "yes"}
                    self._send_json(
                        HTTPStatus.OK,
                        self.runtime.dispatch.get_order_status(order_id, refresh=refresh),
                    )
                    return
                if len(segments) == 2 and segments[1] == "conclusions":
                    order_id = segments[0]
                    history = self.runtime.store.list_dispatch_conclusions(order_id)
                    self._send_json(
                        HTTPStatus.OK,
                        {
                            "order_id": order_id,
                            "conclusion_count": len(history),
                            "conclusions": [
                                {
                                    "conclusion_id": row["conclusion_id"],
                                    "kind": row["kind"],
                                    "scope": row["scope"],
                                    "snapshot_version": row["snapshot_version"],
                                    "config_hash": row["config_hash"],
                                    "is_effective": row["is_effective"],
                                    "created_at_utc": row["created_at_utc"],
                                    "payload": row["payload"],
                                }
                                for row in history
                            ],
                        },
                    )
                    return

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error_code": "ERR_ROUTE_NOT_FOUND", "message": f"Unknown GET route: {path}"},
            )
        except SeedPotatoError as exc:
            self._send_json(exc.http_status, exc.to_dict())

    def do_POST(self) -> None:
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
            if path == "/api/tuber/recall":
                bases_override = body.get("bases")
                request_obj = body.get("request", body)
                if not isinstance(request_obj, dict):
                    raise ValidationError("ERR_INVALID_PAYLOAD", "Field 'request' must be a JSON object")
                if bases_override is not None and not isinstance(bases_override, list):
                    raise ValidationError("ERR_INVALID_PAYLOAD", "Field 'bases' must be a list when provided")
                result = self.runtime.execute_recall(request_obj, bases_override=bases_override)
                self._send_json(HTTPStatus.OK, result)
                return

            if path == "/api/tuber/quarantine/publish":
                rules = body.get("rules")
                expected_version = body.get("expected_version")
                if not isinstance(expected_version, int) or isinstance(expected_version, bool):
                    raise ValidationError("ERR_INVALID_VERSION", "expected_version must be an integer")
                actor = str(body.get("actor", "http-operator"))
                reason = str(body.get("reason", "http quarantine publish"))
                strict_ro = bool(body.get("strict_readonly", False))
                mutation = self.runtime.vault.publish_rules(
                    rules,
                    expected_version=expected_version,
                    actor=actor,
                    reason=reason,
                    strict_readonly=strict_ro,
                )
                self._send_json(HTTPStatus.OK, mutation.to_dict())
                return

            if path == "/api/tuber/quarantine/rollback":
                target_version = body.get("target_version")
                expected_version = body.get("expected_version")
                if (
                    not isinstance(target_version, int)
                    or isinstance(target_version, bool)
                    or not isinstance(expected_version, int)
                    or isinstance(expected_version, bool)
                ):
                    raise ValidationError(
                        "ERR_INVALID_VERSION",
                        "Both target_version and expected_version must be integers",
                    )
                actor = str(body.get("actor", "http-operator"))
                reason = str(body.get("reason", "http quarantine rollback"))
                strict_ro = bool(body.get("strict_readonly", False))
                mutation = self.runtime.vault.rollback_rules(
                    target_version=target_version,
                    expected_version=expected_version,
                    actor=actor,
                    reason=reason,
                    strict_readonly=strict_ro,
                )
                self._send_json(HTTPStatus.OK, mutation.to_dict())
                return

            dispatch_prefix = "/api/tuber/dispatch/orders"
            if path == dispatch_prefix:
                order_obj = body.get("order", body)
                if not isinstance(order_obj, dict):
                    raise ValidationError("ERR_INVALID_PAYLOAD", "Dispatch order body must be a JSON object")
                manifest = self.runtime.dispatch.register_order(order_obj)
                self._send_json(HTTPStatus.OK, {"registered": True, "order": manifest})
                return

            if path.startswith(dispatch_prefix + "/"):
                segments = [segment for segment in path[len(dispatch_prefix) + 1:].split("/") if segment]
                if len(segments) == 2 and segments[1] == "adjudicate":
                    conclusion = self.runtime.dispatch.adjudicate_order(segments[0])
                    self._send_json(HTTPStatus.OK, conclusion)
                    return
                if len(segments) == 2 and segments[1] == "reviews":
                    decision = body.get("decision")
                    if not isinstance(decision, str):
                        raise ValidationError("ERR_INVALID_PAYLOAD", "Field 'decision' must be APPROVE or REJECT")
                    line_ids = body.get("line_ids")
                    if line_ids is not None and (
                        not isinstance(line_ids, list) or not all(isinstance(item, str) for item in line_ids)
                    ):
                        raise ValidationError("ERR_INVALID_PAYLOAD", "Field 'line_ids' must be a list of strings")
                    result = self.runtime.dispatch.submit_review(
                        segments[0],
                        reviewer=str(body.get("reviewer", "http-reviewer")),
                        decision=decision,
                        note=str(body.get("note", "")),
                        line_ids=line_ids,
                        idempotency_key=body.get("idempotency_key"),
                    )
                    self._send_json(HTTPStatus.OK, result)
                    return

            self._send_json(
                HTTPStatus.NOT_FOUND,
                {"error_code": "ERR_ROUTE_NOT_FOUND", "message": f"Unknown POST route: {path}"},
            )
        except SeedPotatoError as exc:
            self._send_json(exc.http_status, exc.to_dict())


def create_server(
    host: str | None = None,
    port: int | None = None,
    *,
    runtime: SeedPotatoRuntime | None = None,
) -> ThreadingHTTPServer:
    """Create a configured ThreadingHTTPServer bound to SeedPotatoRuntime."""
    bind_host = host or os.environ.get("SPR_HOST", "0.0.0.0")
    bind_port = int(port if port is not None else os.environ.get("SPR_PORT", "8000"))
    rt = runtime or SeedPotatoRuntime()

    class BoundHandler(SeedPotatoHttpHandler):
        runtime = rt

    return ThreadingHTTPServer((bind_host, bind_port), BoundHandler)


def serve_forever() -> None:
    """Run ThreadingHTTPServer until SIGINT or SIGTERM."""
    server = create_server()

    def _shutdown_handler(signum: int, frame: Any) -> None:
        raise KeyboardInterrupt()

    signal.signal(signal.SIGTERM, _shutdown_handler)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    serve_forever()
