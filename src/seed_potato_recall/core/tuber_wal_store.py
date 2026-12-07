"""SQLite WAL persistence, optimistic locking, atomic export, and cache invalidation."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


class SeedPotatoError(Exception):
    """Structured domain exception carrying machine-readable error code."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        http_status: int = 400,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details or {}

    def to_dict(self) -> dict[str, Any]:
        return {
            "error_code": self.code,
            "message": self.message,
            "details": self.details,
        }


class ValidationError(SeedPotatoError):
    """Raised when cooperative query or quarantine rule payloads are malformed."""

    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(code, message, http_status=400, details=details)


class StaleVersionError(SeedPotatoError):
    """Raised on optimistic lock version mismatch during publish or rollback."""

    def __init__(
        self,
        expected_version: int,
        actual_version: int,
        details: dict[str, Any] | None = None,
    ) -> None:
        payload = {"expected_version": expected_version, "actual_version": actual_version}
        if details:
            payload.update(details)
        super().__init__(
            "ERR_STALE_VERSION",
            f"Optimistic lock mismatch: expected version {expected_version}, active version is {actual_version}",
            http_status=409,
            details=payload,
        )


class CycleDetectedError(SeedPotatoError):
    """Raised when rule supersession or stage graph contains a directed cycle."""

    def __init__(self, cycle_path: list[str]) -> None:
        super().__init__(
            "ERR_DEPENDENCY_CYCLE",
            f"Cycle detected in dependency graph: {' -> '.join(cycle_path)}",
            http_status=400,
            details={"cycle_path": cycle_path},
        )


class StorageReadOnlyError(SeedPotatoError):
    """Raised when target SQLite or export directory cannot be written."""

    def __init__(self, target_path: str, reason: str) -> None:
        super().__init__(
            "ERR_STORAGE_READONLY",
            f"Storage path '{target_path}' is not writable: {reason}",
            http_status=503,
            details={"target_path": target_path, "reason": reason},
        )


def canonical_json(data: Any) -> str:
    """Serialize Python objects deterministically for hashing and auditing."""
    return json.dumps(data, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compute_config_hash(data: Any) -> str:
    """Return SHA-256 hex digest of canonicalized rule or policy configuration."""
    return hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()


def utc_now_iso() -> str:
    """Return current UTC timestamp formatted with trailing Z."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def utc_parse_iso(raw: str) -> datetime:
    """Parse an ISO-8601 timestamp with explicit offset and normalize to UTC."""
    if not isinstance(raw, str) or not raw.strip():
        raise ValidationError("ERR_INVALID_TIMESTAMP", "Timestamp must be a non-empty ISO-8601 string")
    text = raw.strip()
    if text.endswith("Z") or text.endswith("z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValidationError("ERR_INVALID_TIMESTAMP", f"Malformed timestamp '{raw}': {exc}") from exc
    if parsed.tzinfo is None:
        raise ValidationError(
            "ERR_NAIVE_TIMESTAMP",
            f"Timestamp '{raw}' must include explicit timezone offset or 'Z'",
        )
    return parsed.astimezone(timezone.utc)


def in_half_open_utc(moment: datetime, start: datetime, end: datetime) -> bool:
    """Evaluate strict half-open UTC interval membership: start <= moment < end."""
    if end <= start:
        raise ValidationError(
            "ERR_INVALID_INTERVAL",
            f"Interval end {end.isoformat()} must be strictly after start {start.isoformat()}",
        )
    return start <= moment < end


def detect_dependency_cycle(adjacency: dict[str, list[str]]) -> list[str] | None:
    """Iterative 3-color DFS cycle detector returning the exact cycle path if present."""
    state: dict[str, int] = {}  # 0=unvisited, 1=visiting, 2=visited
    all_nodes = sorted(set(adjacency.keys()) | {dst for srcs in adjacency.values() for dst in srcs})

    for start in all_nodes:
        if state.get(start, 0) != 0:
            continue
        stack: list[tuple[str, int]] = [(start, 0)]
        path: list[str] = [start]
        path_index: dict[str, int] = {start: 0}
        state[start] = 1

        while stack:
            node, idx = stack[-1]
            neighbors = adjacency.get(node, [])
            if idx < len(neighbors):
                stack[-1] = (node, idx + 1)
                nxt = neighbors[idx]
                nxt_state = state.get(nxt, 0)
                if nxt_state == 1:
                    cycle_start = path_index[nxt]
                    return path[cycle_start:] + [nxt]
                if nxt_state == 0:
                    state[nxt] = 1
                    path_index[nxt] = len(path)
                    path.append(nxt)
                    stack.append((nxt, 0))
            else:
                state[node] = 2
                stack.pop()
                removed = path.pop()
                path_index.pop(removed, None)
    return None


def atomic_write_json(target_path: Path, payload: Any) -> dict[str, Any]:
    """Write JSON atomically using NamedTemporaryFile + fsync + os.replace."""
    resolved = Path(target_path)
    parent = resolved.parent
    tmp_path: str | None = None
    try:
        parent.mkdir(parents=True, exist_ok=True)
        encoded = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(parent),
            prefix=f".{resolved.stem}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = handle.name
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, resolved)
        tmp_path = None
        return {"status": "WRITTEN", "path": str(resolved), "bytes": len(encoded.encode("utf-8"))}
    except OSError as exc:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        return {
            "status": "READ_ONLY_FALLBACK",
            "error_code": "ERR_STORAGE_READONLY",
            "path": str(resolved),
            "reason": str(exc),
        }


class ConfigCacheRegistry:
    """Thread-safe cross-module cache registry keyed by active config_hash."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._active_hash: str = ""
        self._caches: dict[str, dict[str, Any]] = {}
        self._invalidation_counts: dict[str, int] = {}

    @property
    def active_hash(self) -> str:
        with self._lock:
            return self._active_hash

    def register_module(self, module_name: str) -> None:
        with self._lock:
            self._caches.setdefault(module_name, {})
            self._invalidation_counts.setdefault(module_name, 0)

    def get(self, module_name: str, key: str, expected_hash: str) -> Any | None:
        with self._lock:
            if not self._active_hash or expected_hash != self._active_hash:
                return None
            bucket = self._caches.get(module_name)
            if not bucket:
                return None
            entry = bucket.get(key)
            if entry is None:
                return None
            entry_hash, value = entry
            if entry_hash != expected_hash:
                bucket.pop(key, None)
                self._invalidation_counts[module_name] = self._invalidation_counts.get(module_name, 0) + 1
                return None
            return value

    def put(self, module_name: str, key: str, config_hash: str, value: Any) -> None:
        with self._lock:
            self.register_module(module_name)
            if not self._active_hash:
                self._active_hash = config_hash
            if config_hash != self._active_hash:
                return
            self._caches[module_name][key] = (config_hash, value)

    def invalidate_on_hash_change(self, new_hash: str) -> dict[str, Any]:
        with self._lock:
            previous = self._active_hash
            cleared_modules: list[str] = []
            if new_hash != previous:
                self._active_hash = new_hash
                for module_name, bucket in self._caches.items():
                    if bucket:
                        bucket.clear()
                    self._invalidation_counts[module_name] = self._invalidation_counts.get(module_name, 0) + 1
                    cleared_modules.append(module_name)
            return {
                "previous_hash": previous,
                "active_hash": new_hash,
                "invalidated": new_hash != previous,
                "cleared_modules": sorted(cleared_modules),
                "invalidation_counts": dict(self._invalidation_counts),
            }

    def stats(self) -> dict[str, Any]:
        with self._lock:
            return {
                "active_hash": self._active_hash,
                "entries_per_module": {m: len(b) for m, b in self._caches.items()},
                "invalidation_counts": dict(self._invalidation_counts),
            }


def resolve_default_paths(project_root: Path | None = None) -> dict[str, Path]:
    """Resolve runtime file paths from environment variables or repository defaults."""
    base_dir = project_root or Path(__file__).resolve().parents[3]
    db_path = Path(os.environ.get("SPR_DB_PATH", str(base_dir / "data" / "seed_potato_recall.sqlite3")))
    export_dir = Path(os.environ.get("SPR_EXPORT_DIR", str(base_dir / "data" / "exports")))
    policy_path = Path(os.environ.get("SPR_POLICY_PATH", str(base_dir / "configs" / "recall_calibration_policy.json")))
    rules_path = Path(os.environ.get("SPR_RULES_PATH", str(base_dir / "configs" / "quarantine_ban_rules.json")))
    bases_path = Path(os.environ.get("SPR_BASES_PATH", str(base_dir / "sample_data" / "seed_tuber_bases.json")))
    return {
        "db_path": db_path,
        "export_dir": export_dir,
        "policy_path": policy_path,
        "rules_path": rules_path,
        "bases_path": bases_path,
    }


class TuberWalStore:
    """SQLite WAL persistence backend with BEGIN IMMEDIATE optimistic locking."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self._lock = threading.RLock()
        self.read_only_fallback = False
        self.fallback_reason: str | None = None
        self._memory_conn: sqlite3.Connection | None = None
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        if self.read_only_fallback:
            if self._memory_conn is None:
                self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
                self._memory_conn.row_factory = sqlite3.Row
            return self._memory_conn
        try:
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None, check_same_thread=False)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            conn.execute("PRAGMA busy_timeout=5000")
            return conn
        except (OSError, sqlite3.Error) as exc:
            self.read_only_fallback = True
            self.fallback_reason = str(exc)
            if self._memory_conn is None:
                self._memory_conn = sqlite3.connect(":memory:", check_same_thread=False)
                self._memory_conn.row_factory = sqlite3.Row
            return self._memory_conn

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.executescript(
                    """
                    CREATE TABLE IF NOT EXISTS quarantine_snapshots (
                        version INTEGER PRIMARY KEY,
                        config_hash TEXT NOT NULL,
                        rules_json TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        created_at_utc TEXT NOT NULL,
                        is_active INTEGER NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS quarantine_audit_events (
                        event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                        action TEXT NOT NULL,
                        from_version INTEGER,
                        to_version INTEGER NOT NULL,
                        config_hash TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        reason TEXT NOT NULL,
                        created_at_utc TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS recall_audit_runs (
                        run_id TEXT PRIMARY KEY,
                        request_id TEXT NOT NULL,
                        cooperative_id TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        pool_status TEXT NOT NULL,
                        is_ood INTEGER NOT NULL,
                        total_allocated_bags INTEGER NOT NULL,
                        total_intercepted INTEGER NOT NULL,
                        payload_json TEXT NOT NULL,
                        created_at_utc TEXT NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS intercept_tickets (
                        ticket_id TEXT PRIMARY KEY,
                        run_id TEXT NOT NULL,
                        base_id TEXT NOT NULL,
                        winning_rule_id TEXT NOT NULL,
                        category TEXT NOT NULL,
                        priority INTEGER NOT NULL,
                        reason_code TEXT NOT NULL,
                        config_hash TEXT NOT NULL,
                        payload_json TEXT NOT NULL,
                        created_at_utc TEXT NOT NULL
                    );
                    """
                )
            finally:
                if not self.read_only_fallback:
                    conn.close()

    def journal_mode(self) -> str:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute("PRAGMA journal_mode").fetchone()
                return str(row[0]).lower() if row else "unknown"
            finally:
                if not self.read_only_fallback:
                    conn.close()

    def get_active_snapshot(self) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT version, config_hash, rules_json, actor, reason, created_at_utc
                    FROM quarantine_snapshots
                    WHERE is_active = 1
                    ORDER BY version DESC
                    LIMIT 1
                    """
                ).fetchone()
                if row is None:
                    return None
                return {
                    "version": int(row["version"]),
                    "config_hash": str(row["config_hash"]),
                    "rules": json.loads(row["rules_json"]),
                    "actor": str(row["actor"]),
                    "reason": str(row["reason"]),
                    "created_at_utc": str(row["created_at_utc"]),
                }
            finally:
                if not self.read_only_fallback:
                    conn.close()

    def seed_initial_snapshot(
        self,
        *,
        version: int,
        config_hash: str,
        rules: list[dict[str, Any]],
        actor: str,
        reason: str,
    ) -> dict[str, Any]:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                existing = conn.execute("SELECT COUNT(*) FROM quarantine_snapshots").fetchone()[0]
                if existing == 0:
                    now = utc_now_iso()
                    conn.execute(
                        """
                        INSERT INTO quarantine_snapshots
                        (version, config_hash, rules_json, actor, reason, created_at_utc, is_active)
                        VALUES (?, ?, ?, ?, ?, ?, 1)
                        """,
                        (version, config_hash, canonical_json(rules), actor, reason, now),
                    )
                    conn.execute(
                        """
                        INSERT INTO quarantine_audit_events
                        (action, from_version, to_version, config_hash, actor, reason, created_at_utc)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        ("SEED", None, version, config_hash, actor, reason, now),
                    )
                conn.execute("COMMIT")
            except Exception:
                conn.execute("ROLLBACK")
                raise
            finally:
                if not self.read_only_fallback:
                    conn.close()
        snap = self.get_active_snapshot()
        assert snap is not None
        return snap

    def commit_optimistic_snapshot(
        self,
        *,
        expected_version: int,
        rules: list[dict[str, Any]],
        config_hash: str,
        actor: str,
        reason: str,
        action: str = "PUBLISH",
        strict_readonly: bool = False,
    ) -> dict[str, Any]:
        if strict_readonly and self.read_only_fallback:
            raise StorageReadOnlyError(str(self.db_path), self.fallback_reason or "read-only filesystem")
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                active = conn.execute(
                    "SELECT version FROM quarantine_snapshots WHERE is_active = 1 ORDER BY version DESC LIMIT 1"
                ).fetchone()
                current_version = int(active["version"]) if active else 0
                if current_version != expected_version:
                    conn.execute("ROLLBACK")
                    raise StaleVersionError(expected_version, current_version)
                max_row = conn.execute("SELECT COALESCE(MAX(version), 0) AS max_v FROM quarantine_snapshots").fetchone()
                new_version = int(max_row["max_v"]) + 1
                now = utc_now_iso()
                conn.execute("UPDATE quarantine_snapshots SET is_active = 0 WHERE is_active = 1")
                conn.execute(
                    """
                    INSERT INTO quarantine_snapshots
                    (version, config_hash, rules_json, actor, reason, created_at_utc, is_active)
                    VALUES (?, ?, ?, ?, ?, ?, 1)
                    """,
                    (new_version, config_hash, canonical_json(rules), actor, reason, now),
                )
                conn.execute(
                    """
                    INSERT INTO quarantine_audit_events
                    (action, from_version, to_version, config_hash, actor, reason, created_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (action, current_version, new_version, config_hash, actor, reason, now),
                )
                conn.execute("COMMIT")
                return {
                    "version": new_version,
                    "previous_version": current_version,
                    "config_hash": config_hash,
                    "rules": rules,
                    "actor": actor,
                    "reason": reason,
                    "created_at_utc": now,
                    "read_only_fallback": self.read_only_fallback,
                }
            except StaleVersionError:
                raise
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                if not self.read_only_fallback:
                    conn.close()

    def get_snapshot_by_version(self, target_version: int) -> dict[str, Any] | None:
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    """
                    SELECT version, config_hash, rules_json, actor, reason, created_at_utc, is_active
                    FROM quarantine_snapshots
                    WHERE version = ?
                    """,
                    (target_version,),
                ).fetchone()
                if row is None:
                    return None
                return {
                    "version": int(row["version"]),
                    "config_hash": str(row["config_hash"]),
                    "rules": json.loads(row["rules_json"]),
                    "actor": str(row["actor"]),
                    "reason": str(row["reason"]),
                    "created_at_utc": str(row["created_at_utc"]),
                    "is_active": bool(row["is_active"]),
                }
            finally:
                if not self.read_only_fallback:
                    conn.close()

    def list_snapshots(self) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT version, config_hash, actor, reason, created_at_utc, is_active
                    FROM quarantine_snapshots
                    ORDER BY version ASC
                    """
                ).fetchall()
                return [
                    {
                        "version": int(r["version"]),
                        "config_hash": str(r["config_hash"]),
                        "actor": str(r["actor"]),
                        "reason": str(r["reason"]),
                        "created_at_utc": str(r["created_at_utc"]),
                        "is_active": bool(r["is_active"]),
                    }
                    for r in rows
                ]
            finally:
                if not self.read_only_fallback:
                    conn.close()

    def save_recall_audit(
        self,
        *,
        run_record: dict[str, Any],
        tickets: list[dict[str, Any]],
    ) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute(
                    """
                    INSERT OR REPLACE INTO recall_audit_runs
                    (run_id, request_id, cooperative_id, config_hash, pool_status, is_ood,
                     total_allocated_bags, total_intercepted, payload_json, created_at_utc)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_record["run_id"],
                        run_record["request_id"],
                        run_record["cooperative_id"],
                        run_record["config_hash"],
                        run_record["pool_status"],
                        1 if run_record["is_ood"] else 0,
                        int(run_record["total_allocated_bags"]),
                        int(run_record["total_intercepted"]),
                        canonical_json(run_record),
                        run_record["created_at_utc"],
                    ),
                )
                for ticket in tickets:
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO intercept_tickets
                        (ticket_id, run_id, base_id, winning_rule_id, category, priority,
                         reason_code, config_hash, payload_json, created_at_utc)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            ticket["ticket_id"],
                            run_record["run_id"],
                            ticket["base_id"],
                            ticket["winning_rule_id"],
                            ticket["category"],
                            int(ticket["priority"]),
                            ticket["reason_code"],
                            ticket["config_hash"],
                            canonical_json(ticket),
                            run_record["created_at_utc"],
                        ),
                    )
                conn.execute("COMMIT")
            except Exception:
                try:
                    conn.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            finally:
                if not self.read_only_fallback:
                    conn.close()

    def query_audit_runs(
        self,
        *,
        run_id: str | None = None,
        config_hash: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                clauses: list[str] = []
                params: list[Any] = []
                if run_id:
                    clauses.append("run_id = ?")
                    params.append(run_id)
                if config_hash:
                    clauses.append("config_hash = ?")
                    params.append(config_hash)
                where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                params.append(max(1, min(limit, 500)))
                rows = conn.execute(
                    f"""
                    SELECT payload_json
                    FROM recall_audit_runs
                    {where}
                    ORDER BY created_at_utc DESC, rowid DESC
                    LIMIT ?
                    """,
                    params,
                ).fetchall()
                return [json.loads(r["payload_json"]) for r in rows]
            finally:
                if not self.read_only_fallback:
                    conn.close()

    def query_intercept_tickets(
        self,
        *,
        run_id: str | None = None,
        config_hash: str | None = None,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                clauses: list[str] = []
                params: list[Any] = []
                if run_id:
                    clauses.append("run_id = ?")
                    params.append(run_id)
                if config_hash:
                    clauses.append("config_hash = ?")
                    params.append(config_hash)
                where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
                params.append(max(1, min(limit, 500)))
                rows = conn.execute(
                    f"""
                    SELECT payload_json
                    FROM intercept_tickets
                    {where}
                    ORDER BY created_at_utc DESC, rowid DESC
                    LIMIT ?
                    """,
                    params,
                ).fetchall()
                return [json.loads(r["payload_json"]) for r in rows]
            finally:
                if not self.read_only_fallback:
                    conn.close()
