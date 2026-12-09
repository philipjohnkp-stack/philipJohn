"""Persistent scheduling primitives for predictive refresh and retraining jobs.

The scheduler deliberately has no worker thread or source connector.  Applications
discover due jobs and supply an execution callback; that callback decides how a
stored source reference is resolved and how a refresh or retraining is performed.
"""
from __future__ import annotations

import json
import math
import re
import time
from datetime import datetime, timezone
from typing import Any, Callable, Mapping
from uuid import uuid4

from storage import Store

SCHEDULE_ALIASES = {
    "@hourly": "0 * * * *",
    "@daily": "0 0 * * *",
    "@weekly": "0 0 * * 0",
    "@monthly": "0 0 1 * *",
}
FIELD_LIMITS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))
IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}$")
SOURCE_KINDS = frozenset({"story", "run"})
ScheduleCallback = Callable[[dict[str, Any]], Any]


class ScheduleError(ValueError):
    """A schedule, source reference, or job operation was invalid."""


def normalize_schedule(expression: str) -> str:
    """Validate and canonicalize a five-field cron expression (UTC).

    Fields are minute, hour, day-of-month, month and day-of-week.  ``*``,
    comma-separated values/ranges and stepped values such as ``*/15`` are
    supported.  Sunday may be written as either 0 or 7.
    """
    if not isinstance(expression, str):
        raise ScheduleError("Schedule must be a cron string.")
    expression = expression.strip().lower()
    expression = SCHEDULE_ALIASES.get(expression, expression)
    fields = expression.split()
    if len(fields) != 5:
        raise ScheduleError("Schedule must have five cron fields: minute hour day month weekday.")
    normalized = []
    for field, (low, high) in zip(fields, FIELD_LIMITS):
        if len(field) > 100:
            raise ScheduleError("Schedule fields are too long.")
        parts = field.split(",")
        if not parts or any(not part for part in parts):
            raise ScheduleError("Schedule contains an empty value.")
        for part in parts:
            base, separator, step_text = part.partition("/")
            if separator:
                if not step_text.isdigit() or not 1 <= int(step_text) <= high - low + 1:
                    raise ScheduleError("Cron step is outside its field range.")
                if base == "*":
                    step = int(step_text)
                    continue
                values = _cron_values(base, low, high)
                if values is None:
                    raise ScheduleError("Invalid cron range.")
                if len(values) > 1 and step_text:
                    continue
                raise ScheduleError("Cron steps are supported for '*' and ranges only.")
            if base != "*" and _cron_values(base, low, high) is None:
                raise ScheduleError("Invalid cron value.")
        normalized.append(field)
    return " ".join(normalized)


def _cron_values(value: str, low: int, high: int) -> list[int] | None:
    try:
        if "-" in value:
            if value.count("-") != 1:
                return None
            start_text, end_text = value.split("-")
            start, end = int(start_text), int(end_text)
            if start < low or end > high or start > end:
                return None
            return list(range(start, end + 1))
        number = int(value)
    except (TypeError, ValueError):
        return None
    return [number] if low <= number <= high else None


def _field_values(field: str, low: int, high: int) -> set[int]:
    if field == "*":
        return set(range(low, high + 1))
    values: set[int] = set()
    for part in field.split(","):
        base, separator, step_text = part.partition("/")
        step = int(step_text) if separator else 1
        candidates = range(low, high + 1) if base == "*" else _cron_values(base, low, high)
        if candidates is None:
            raise ScheduleError("Invalid cron field.")
        values.update(list(candidates)[::step])
    if low == 0 and high == 7:
        values = {0 if value == 7 else value for value in values}
    return values


def next_run_at(expression: str, after: float | None = None) -> float:
    """Return the next UTC minute matching *expression*, strictly after *after*."""
    normalized = normalize_schedule(expression)
    minute, hour, day, month, weekday = normalized.split()
    fields = [
        _field_values(minute, 0, 59), _field_values(hour, 0, 23),
        _field_values(day, 1, 31), _field_values(month, 1, 12),
        _field_values(weekday, 0, 7),
    ]
    cursor = int(_timestamp(after) // 60) * 60 + 60
    # Three leap-year cycles cover every legal cron combination.
    for _ in range(3 * 366 * 24 * 60):
        instant = datetime.fromtimestamp(cursor, timezone.utc)
        cron_weekday = (instant.weekday() + 1) % 7
        if (
            instant.minute in fields[0] and instant.hour in fields[1]
            and instant.month in fields[3]
            and (
                (day == "*" and weekday == "*")
                or (day == "*" and cron_weekday in fields[4])
                or (weekday == "*" and instant.day in fields[2])
                or (instant.day in fields[2] or cron_weekday in fields[4])
            )
        ):
            return float(cursor)
        cursor += 60
    raise ScheduleError("Schedule does not occur within the supported three-year horizon.")


def normalize_source_reference(reference: Mapping[str, Any]) -> dict[str, str]:
    """Validate an opaque source identity; credentials and connector data are not accepted."""
    if not isinstance(reference, Mapping):
        raise ScheduleError("Source reference must be an object.")
    if set(reference) - {"kind", "id"}:
        raise ScheduleError("Source reference accepts only kind and id.")
    kind, identity = reference.get("kind"), reference.get("id")
    if kind not in SOURCE_KINDS:
        raise ScheduleError("Source kind must be story or run.")
    if not isinstance(identity, str) or not IDENTIFIER.fullmatch(identity):
        raise ScheduleError("Source id must be a bounded opaque identity.")
    return {"kind": kind, "id": identity}


def _timestamp(value: float | None) -> float:
    timestamp = time.time() if value is None else float(value)
    if not math.isfinite(timestamp) or not 0 <= timestamp <= 253402300799:
        raise ScheduleError("Time must be a finite UTC epoch value.")
    return timestamp


def _error_text(error: BaseException) -> str:
    text = f"{type(error).__name__}: {error}"
    text = re.sub(r"(?i)(password|token|secret|key)\s*[=:]\s*\S+", r"\1=<redacted>", text)
    text = re.sub(r"([A-Za-z][A-Za-z0-9+.-]*://)[^/@\s]+@",
                  r"\1<redacted>@", text)
    return " ".join(text.split())[:1000]


class PredictiveScheduleStore:
    """SQLite-backed, owner/session-scoped scheduled predictive jobs."""

    def __init__(self, store: Store):
        self.store = store
        with store.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS ml_schedules (
                    id TEXT PRIMARY KEY,
                    owner TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    operation TEXT NOT NULL CHECK (operation IN ('refresh', 'retrain')),
                    schedule TEXT NOT NULL,
                    source_ref TEXT NOT NULL,
                    payload TEXT NOT NULL DEFAULT '{}',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    next_run_at REAL NOT NULL,
                    status TEXT NOT NULL DEFAULT 'scheduled',
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    max_retries INTEGER NOT NULL DEFAULT 3,
                    last_attempt_at REAL,
                    last_run_at REAL,
                    last_error TEXT,
                    lease_until REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS ml_schedules_due
                    ON ml_schedules(enabled, next_run_at, status);
                CREATE INDEX IF NOT EXISTS ml_schedules_scope
                    ON ml_schedules(owner, session_id, created_at);
                """
            )

    def create(
        self, owner: str, session_id: str, operation: str, schedule: str,
        source_ref: Mapping[str, Any], *, payload: Mapping[str, Any] | None = None,
        enabled: bool = True, max_retries: int = 3, now: float | None = None,
    ) -> dict[str, Any]:
        owner, session_id = self._scope(owner, session_id)
        if operation not in {"refresh", "retrain"}:
            raise ScheduleError("Operation must be refresh or retrain.")
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or not 0 <= max_retries <= 20:
            raise ScheduleError("max_retries must be between 0 and 20.")
        if payload is None:
            payload = {}
        if not isinstance(payload, Mapping):
            raise ScheduleError("Payload must be an object.")
        try:
            encoded_payload = json.dumps(dict(payload), allow_nan=False)
        except (TypeError, ValueError) as error:
            raise ScheduleError("Payload must contain JSON values.") from error
        normalized = normalize_schedule(schedule)
        reference = normalize_source_reference(source_ref)
        timestamp = _timestamp(now)
        identity = uuid4().hex
        due = next_run_at(normalized, timestamp) if enabled else timestamp
        with self.store.connect() as db:
            db.execute(
                """INSERT INTO ml_schedules
                   (id, owner, session_id, operation, schedule, source_ref, payload,
                    enabled, next_run_at, max_retries, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (identity, owner, session_id, operation, normalized, json.dumps(reference),
                 encoded_payload, int(bool(enabled)), due, max_retries, timestamp, timestamp),
            )
        return self.get(owner, session_id, identity)

    def list(self, owner: str, session_id: str) -> list[dict[str, Any]]:
        owner, session_id = self._scope(owner, session_id)
        with self.store.connect() as db:
            rows = db.execute(
                "SELECT * FROM ml_schedules WHERE owner=? AND session_id=? ORDER BY created_at DESC",
                (owner, session_id),
            ).fetchall()
        return [self._public(row) for row in rows]

    def get(self, owner: str, session_id: str, job_id: str) -> dict[str, Any]:
        row = self._row(owner, session_id, job_id)
        if row is None:
            raise ScheduleError("Scheduled job not found.")
        return self._public(row)

    def update(
        self, owner: str, session_id: str, job_id: str, *,
        schedule: str | None = None, source_ref: Mapping[str, Any] | None = None,
        payload: Mapping[str, Any] | None = None, enabled: bool | None = None,
        max_retries: int | None = None, now: float | None = None,
    ) -> dict[str, Any]:
        owner, session_id = self._scope(owner, session_id)
        timestamp = _timestamp(now)
        normalized = normalize_schedule(schedule) if schedule is not None else None
        reference = normalize_source_reference(source_ref) if source_ref is not None else None
        encoded = None
        if payload is not None:
            if not isinstance(payload, Mapping):
                raise ScheduleError("Payload must be an object.")
            try:
                encoded = json.dumps(dict(payload), allow_nan=False)
            except (TypeError, ValueError) as error:
                raise ScheduleError("Payload must contain JSON values.") from error
        if enabled is not None and not isinstance(enabled, bool):
            raise ScheduleError("enabled must be true or false.")
        if max_retries is not None and (
            isinstance(max_retries, bool) or not isinstance(max_retries, int) or not 0 <= max_retries <= 20
        ):
            raise ScheduleError("max_retries must be between 0 and 20.")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM ml_schedules WHERE id=? AND owner=? AND session_id=?",
                (job_id, owner, session_id),
            ).fetchone()
            if row is None:
                raise ScheduleError("Scheduled job not found.")
            current = self._public(row)
            fields: list[str] = []
            values: list[Any] = []
            if normalized is not None:
                fields.extend(("schedule=?", "next_run_at=?"))
                values.extend((normalized, next_run_at(normalized, timestamp)))
            if reference is not None:
                fields.append("source_ref=?")
                values.append(json.dumps(reference))
            if encoded is not None:
                fields.append("payload=?")
                values.append(encoded)
            if enabled is not None:
                fields.append("enabled=?")
                values.append(int(enabled))
                if enabled and not current["enabled"]:
                    fields.append("next_run_at=?")
                    values.append(next_run_at(normalized or current["schedule"], timestamp))
            if max_retries is not None:
                fields.append("max_retries=?")
                values.append(max_retries)
            if not fields:
                return current
            running = current["status"] == "running" and (current["lease_until"] or 0) > timestamp
            if running:
                fields.append("updated_at=?")
            else:
                fields.extend(("retry_count=0", "last_error=NULL", "status='scheduled'", "updated_at=?"))
            values.extend((timestamp, job_id, owner, session_id))
            db.execute(
                f"UPDATE ml_schedules SET {', '.join(fields)} WHERE id=? AND owner=? AND session_id=?",
                values,
            )
            updated = db.execute(
                "SELECT * FROM ml_schedules WHERE id=? AND owner=? AND session_id=?",
                (job_id, owner, session_id),
            ).fetchone()
        return self._public(updated)

    def delete(self, owner: str, session_id: str, job_id: str) -> bool:
        owner, session_id = self._scope(owner, session_id)
        with self.store.connect() as db:
            return db.execute(
                "DELETE FROM ml_schedules WHERE id=? AND owner=? AND session_id=?",
                (job_id, owner, session_id),
            ).rowcount > 0

    def delete_owner(self, owner: str) -> int:
        if not isinstance(owner, str) or not 1 <= len(owner) <= 256:
            raise ScheduleError("owner must be a bounded string.")
        with self.store.connect() as db:
            return db.execute("DELETE FROM ml_schedules WHERE owner=?", (owner,)).rowcount

    def due(
        self, *, owner: str | None = None, session_id: str | None = None,
        limit: int = 100, now: float | None = None,
    ) -> list[dict[str, Any]]:
        if (owner is None) != (session_id is None):
            raise ScheduleError("owner and session_id must be supplied together.")
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ScheduleError("limit must be between 1 and 1000.")
        timestamp = _timestamp(now)
        where = """enabled=1 AND next_run_at<=? AND
                   (status!='running' OR lease_until IS NULL OR lease_until<=?)"""
        values: list[Any] = [timestamp, timestamp]
        if owner is not None:
            owner, session_id = self._scope(owner, session_id or "")
            where += " AND owner=? AND session_id=?"
            values.extend((owner, session_id))
        with self.store.connect() as db:
            rows = db.execute(
                f"SELECT * FROM ml_schedules WHERE {where} ORDER BY next_run_at LIMIT ?",
                [*values, limit],
            ).fetchall()
        return [self._public(row) for row in rows]

    def claim(
        self, job_id: str, *, now: float | None = None, lease_seconds: int = 300,
    ) -> dict[str, Any] | None:
        """Atomically claim a due job, returning a snapshot or None."""
        timestamp = _timestamp(now)
        if not 30 <= lease_seconds <= 3600:
            raise ScheduleError("lease_seconds must be between 30 and 3600.")
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                """SELECT * FROM ml_schedules WHERE id=? AND enabled=1
                   AND next_run_at<=? AND
                   (status!='running' OR lease_until IS NULL OR lease_until<=?)""",
                (job_id, timestamp, timestamp),
            ).fetchone()
            if row is None:
                return None
            db.execute(
                """UPDATE ml_schedules SET status='running', last_attempt_at=?,
                   lease_until=?, updated_at=? WHERE id=?""",
                (timestamp, timestamp + lease_seconds, timestamp, job_id),
            )
            claimed = db.execute("SELECT * FROM ml_schedules WHERE id=?", (job_id,)).fetchone()
        return self._public(claimed)

    def complete(
        self, job_id: str, *, error: BaseException | None = None,
        retry_delay: int = 300, now: float | None = None,
    ) -> dict[str, Any]:
        timestamp = _timestamp(now)
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM ml_schedules WHERE id=?", (job_id,)).fetchone()
            if row is None:
                raise ScheduleError("Scheduled job not found.")
            if error is None:
                next_due = next_run_at(row["schedule"], timestamp)
                db.execute(
                    """UPDATE ml_schedules SET status='scheduled', retry_count=0,
                       last_error=NULL, last_run_at=?, next_run_at=?, lease_until=NULL,
                       updated_at=? WHERE id=?""",
                    (timestamp, next_due, timestamp, job_id),
                )
            else:
                retries = int(row["retry_count"])
                if retries < int(row["max_retries"]):
                    retries += 1
                    delay = min(max(1, retry_delay) * (2 ** (retries - 1)), 86400)
                    status, due = "retry", timestamp + delay
                else:
                    status, due = "error", next_run_at(row["schedule"], timestamp)
                db.execute(
                    """UPDATE ml_schedules SET status=?, retry_count=?, last_error=?,
                       next_run_at=?, lease_until=NULL, updated_at=? WHERE id=?""",
                    (status, retries, _error_text(error), due, timestamp, job_id),
                )
            result = db.execute("SELECT * FROM ml_schedules WHERE id=?", (job_id,)).fetchone()
        return self._public(result)

    def run_job(
        self, job: Mapping[str, Any], callback: ScheduleCallback, *,
        now: float | None = None, lease_seconds: int = 300,
    ) -> tuple[dict[str, Any], Any]:
        """Claim and execute one due job through *callback*; no thread is started."""
        claimed = self.claim(str(job["id"]), now=now, lease_seconds=lease_seconds)
        if claimed is None:
            raise ScheduleError("Scheduled job is no longer due.")
        timestamp = _timestamp(now)
        try:
            result = callback(claimed)
        except Exception as error:
            completed = self.complete(claimed["id"], error=error, now=timestamp)
            return completed, None
        completed = self.complete(claimed["id"], now=timestamp)
        return completed, result

    def run_due(
        self, callback: ScheduleCallback, *, owner: str | None = None,
        session_id: str | None = None, limit: int = 100, now: float | None = None,
    ) -> list[tuple[dict[str, Any], Any]]:
        """Run due jobs synchronously and return their completion state and callback result."""
        jobs = self.due(owner=owner, session_id=session_id, limit=limit, now=now)
        executed = []
        for job in jobs:
            try:
                executed.append(self.run_job(job, callback, now=now))
            except ScheduleError:
                continue  # Another worker may have claimed it.
        return executed

    @staticmethod
    def _scope(owner: str, session_id: str) -> tuple[str, str]:
        if not isinstance(owner, str) or not 1 <= len(owner) <= 256:
            raise ScheduleError("owner must be a bounded string.")
        if not isinstance(session_id, str) or not 1 <= len(session_id) <= 256:
            raise ScheduleError("session_id must be a bounded string.")
        return owner, session_id

    def _row(self, owner: str, session_id: str, job_id: str):
        owner, session_id = self._scope(owner, session_id)
        with self.store.connect() as db:
            return db.execute(
                "SELECT * FROM ml_schedules WHERE id=? AND owner=? AND session_id=?",
                (job_id, owner, session_id),
            ).fetchone()

    @staticmethod
    def _public(row: Any) -> dict[str, Any]:
        return {
            "id": row["id"], "owner": row["owner"], "session_id": row["session_id"],
            "operation": row["operation"], "schedule": row["schedule"],
            "source_ref": json.loads(row["source_ref"]),
            "payload": json.loads(row["payload"]), "enabled": bool(row["enabled"]),
            "next_run_at": row["next_run_at"], "status": row["status"],
            "retry_count": row["retry_count"], "max_retries": row["max_retries"],
            "last_attempt_at": row["last_attempt_at"], "last_run_at": row["last_run_at"],
            "last_error": row["last_error"], "lease_until": row["lease_until"],
            "created_at": row["created_at"], "updated_at": row["updated_at"],
        }


# A concise alias for callers that prefer the generic persistence name.
ScheduleStore = PredictiveScheduleStore
