"""Storage for predictive runs: versioned, encrypted models; experiment tracking; audit log; roles.

Models are pickled by joblib and sealed with Fernet (authenticated encryption) before they reach SQLite. They are
only unpickled after the seal verifies, so a tampered blob is rejected rather than executed. The key comes from
ML_MODEL_KEY (a 32-byte urlsafe-base64 Fernet key, ideally from Key Vault); otherwise it is derived from the
application secret, which protects exported copies of the database but not an attacker who has the whole store.
"""
from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import time
from typing import Any, Mapping, Optional
from uuid import uuid4

import joblib
from cryptography.fernet import Fernet, InvalidToken

from sql_assistant import AssistantError
from storage import Store

LOGGER = logging.getLogger(__name__)
RUN_LIFETIME = 30 * 86400
AUDIT_LIFETIME = 365 * 86400
MAX_RUNS_PER_OWNER = 60
GENESIS = "0" * 64

PERMISSIONS = {
    "viewer": frozenset({"view", "predict", "export"}),
    "analyst": frozenset({"view", "predict", "export", "train"}),
    "admin": frozenset({"view", "predict", "export", "train", "delete", "audit"}),
}


def resolve_role(identity: str, role_map: Mapping[str, str], default: str) -> str:
    """Role for a signed-in identity: an explicit entry, then the "*" entry, then the deployment default."""
    for key in (identity, "*"):
        role = role_map.get(key)
        if role in PERMISSIONS:
            return role
    return default if default in PERMISSIONS else "viewer"


class Vault:
    def __init__(self, secret: str, configured_key: str = ""):
        if configured_key:
            try:
                self.fernet = Fernet(configured_key.encode())
            except ValueError as error:
                raise ValueError("ML_MODEL_KEY must be a 32-byte urlsafe-base64 Fernet key.") from error
            self.source = "ML_MODEL_KEY"
        else:
            derived = base64.urlsafe_b64encode(hashlib.sha256(("sage-ml-models|" + secret).encode()).digest())
            self.fernet = Fernet(derived)
            self.source = "derived from the application secret"

    def seal(self, bundle: Any) -> bytes:
        buffer = io.BytesIO()
        joblib.dump(bundle, buffer, compress=3)
        return self.fernet.encrypt(buffer.getvalue())

    def unseal(self, blob: bytes) -> Any:
        try:
            raw = self.fernet.decrypt(blob)
        except InvalidToken as error:
            LOGGER.error("A stored model failed its integrity check")
            raise AssistantError("This stored model could not be verified and was not loaded. Train it again.") from error
        return joblib.load(io.BytesIO(raw))


class ModelStore:
    def __init__(self, store: Store, vault: Vault):
        self.store = store
        self.vault = vault
        with store.connect() as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS ml_runs (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, story_id TEXT, filename TEXT, name TEXT NOT NULL,
                    version INTEGER NOT NULL, task TEXT NOT NULL, params TEXT NOT NULL, metrics TEXT NOT NULL,
                    result TEXT NOT NULL, model BLOB, created REAL NOT NULL, expires REAL NOT NULL);
                CREATE INDEX IF NOT EXISTS ml_runs_owner ON ml_runs(owner, created);
                CREATE UNIQUE INDEX IF NOT EXISTS ml_runs_version ON ml_runs(owner, name, version);
                CREATE TABLE IF NOT EXISTS ml_audit (
                    id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL NOT NULL, actor TEXT NOT NULL, role TEXT NOT NULL,
                    action TEXT NOT NULL, status TEXT NOT NULL, run_id TEXT, story_id TEXT, detail TEXT NOT NULL,
                    prev_hash TEXT NOT NULL, hash TEXT NOT NULL);
                """
            )

    # ------------------------------------------------------------------ runs
    def add_run(self, owner: str, story_id: str, filename: str, params: dict[str, Any], result: dict[str, Any],
                bundle: Optional[dict[str, Any]], name: str = "") -> dict[str, Any]:
        self.cleanup()
        base = (name.strip() or f"{filename or 'dataset'} · {params.get('task')} · {params.get('target') or params.get('value_column') or 'all columns'}")[:120]
        identity, now = uuid4().hex, time.time()
        scoreable = params.get("task") in {"regression", "classification", "clustering", "anomaly"}
        sealed = self.vault.seal(bundle) if bundle is not None and scoreable else None
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT COUNT(*) FROM ml_runs WHERE owner=?", (owner,)).fetchone()[0] >= MAX_RUNS_PER_OWNER:
                raise AssistantError(f"You already have {MAX_RUNS_PER_OWNER} saved runs. Delete some before training more.")
            version = (db.execute("SELECT COALESCE(MAX(version), 0) FROM ml_runs WHERE owner=? AND name=?", (owner, base)).fetchone()[0]) + 1
            db.execute(
                "INSERT INTO ml_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (identity, owner, story_id, filename, base, version, params["task"], json.dumps(params), json.dumps(result.get("metrics", {})),
                 json.dumps(result), sealed, now, now + RUN_LIFETIME),
            )
        return {"id": identity, "name": base, "version": version, "created": now}

    def list_runs(self, owner: str, story_id: str = "") -> list[dict[str, Any]]:
        query = "SELECT id, story_id, filename, name, version, task, metrics, created, model IS NOT NULL AS has_model FROM ml_runs WHERE owner=? AND expires>?"
        args: list[Any] = [owner, time.time()]
        if story_id:
            query += " AND story_id=?"
            args.append(story_id)
        with self.store.connect() as db:
            rows = db.execute(query + " ORDER BY created DESC", args).fetchall()
        return [{"id": r["id"], "story_id": r["story_id"], "filename": r["filename"], "name": r["name"], "version": r["version"],
                 "task": r["task"], "metrics": json.loads(r["metrics"]), "created": r["created"], "can_predict": bool(r["has_model"])} for r in rows]

    def get_run(self, owner: str, run_id: str) -> dict[str, Any]:
        with self.store.connect() as db:
            row = db.execute("SELECT * FROM ml_runs WHERE id=? AND owner=? AND expires>?", (run_id, owner, time.time())).fetchone()
        if row is None:
            raise AssistantError("This run was not found. It may have expired or been deleted.")
        return {"id": row["id"], "story_id": row["story_id"], "filename": row["filename"], "name": row["name"], "version": row["version"],
                "task": row["task"], "params": json.loads(row["params"]), "metrics": json.loads(row["metrics"]),
                "result": json.loads(row["result"]), "created": row["created"], "can_predict": row["model"] is not None}

    def load_bundle(self, owner: str, run_id: str) -> dict[str, Any]:
        with self.store.connect() as db:
            row = db.execute("SELECT model FROM ml_runs WHERE id=? AND owner=? AND expires>?", (run_id, owner, time.time())).fetchone()
        if row is None or row["model"] is None:
            raise AssistantError("This run has no stored model to score new rows with.")
        return self.vault.unseal(bytes(row["model"]))

    def delete_run(self, owner: str, run_id: str) -> bool:
        with self.store.connect() as db:
            db.execute("PRAGMA secure_delete=ON")
            return db.execute("DELETE FROM ml_runs WHERE id=? AND owner=?", (run_id, owner)).rowcount > 0

    def delete_owner(self, owner: str) -> int:
        with self.store.connect() as db:
            return db.execute("DELETE FROM ml_runs WHERE owner=?", (owner,)).rowcount

    def cleanup(self) -> None:
        with self.store.connect() as db:
            db.execute("DELETE FROM ml_runs WHERE expires<=?", (time.time(),))
            db.execute("DELETE FROM ml_audit WHERE ts<?", (time.time() - AUDIT_LIFETIME,))

    # ------------------------------------------------------------------ audit
    def audit(self, actor: str, role: str, action: str, status: str, run_id: str = "", story_id: str = "",
              detail: Optional[Mapping[str, Any]] = None) -> None:
        """Append a hash-chained record. Details hold parameters and counts only, never row values."""
        payload = json.dumps(detail or {}, sort_keys=True, default=str)[:4000]
        now = time.time()
        with self.store.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            last = db.execute("SELECT hash FROM ml_audit ORDER BY id DESC LIMIT 1").fetchone()
            prev = last["hash"] if last else GENESIS
            digest = hashlib.sha256("|".join([prev, f"{now:.6f}", actor, role, action, status, run_id, story_id, payload]).encode()).hexdigest()
            db.execute("INSERT INTO ml_audit(ts, actor, role, action, status, run_id, story_id, detail, prev_hash, hash) VALUES (?,?,?,?,?,?,?,?,?,?)",
                       (now, actor, role, action, status, run_id, story_id, payload, prev, digest))

    def audit_events(self, limit: int = 200) -> list[dict[str, Any]]:
        with self.store.connect() as db:
            rows = db.execute("SELECT ts, actor, role, action, status, run_id, story_id, detail FROM ml_audit ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [{**{k: r[k] for k in ("ts", "actor", "role", "action", "status", "run_id", "story_id")}, "detail": json.loads(r["detail"])} for r in rows]

    def verify_audit(self) -> dict[str, Any]:
        """Recompute the hash chain; any edited, removed or reordered record breaks it."""
        previous, checked = None, 0
        with self.store.connect() as db:
            rows = db.execute("SELECT id, ts, actor, role, action, status, run_id, story_id, detail, prev_hash, hash FROM ml_audit ORDER BY id").fetchall()
        for row in rows:
            if previous is not None and row["prev_hash"] != previous:
                return {"ok": False, "checked": checked, "broken_at": row["id"]}
            expected = hashlib.sha256("|".join([row["prev_hash"], f"{row['ts']:.6f}", row["actor"], row["role"], row["action"], row["status"],
                                                row["run_id"] or "", row["story_id"] or "", row["detail"]]).encode()).hexdigest()
            if expected != row["hash"]:
                return {"ok": False, "checked": checked, "broken_at": row["id"]}
            previous, checked = row["hash"], checked + 1
        return {"ok": True, "checked": checked, "broken_at": None}
