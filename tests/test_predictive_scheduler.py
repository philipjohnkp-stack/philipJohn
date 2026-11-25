import shutil
import unittest
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

from predictive_scheduler import PredictiveScheduleStore, ScheduleError, next_run_at, normalize_schedule
from storage import Store


class PredictiveScheduleStoreTests(unittest.TestCase):
    def setUp(self):
        root = Path(__file__).resolve().parents[1] / ".test-scheduler"
        root.mkdir(mode=0o700, exist_ok=True)
        self.folder = root / uuid4().hex
        self.folder.mkdir(mode=0o700)
        self.addCleanup(shutil.rmtree, self.folder, ignore_errors=True)
        self.store = Store(self.folder / "scheduler.db")
        self.schedules = PredictiveScheduleStore(self.store)
        self.now = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc).timestamp()

    def create(self, **changes):
        values = {
            "owner": "owner-1",
            "session_id": "session-1",
            "operation": "retrain",
            "schedule": "*/15 * * * *",
            "source_ref": {"kind": "story", "id": "story-123"},
            "payload": {"name": "daily churn"},
            "now": self.now,
        }
        values.update(changes)
        return self.schedules.create(**values)

    def test_schedule_validation_and_next_minute_are_utc(self):
        self.assertEqual(normalize_schedule("@hourly"), "0 * * * *")
        self.assertEqual(next_run_at("0 13 * * *", self.now), datetime(
            2026, 1, 5, 13, 0, tzinfo=timezone.utc).timestamp())
        self.assertEqual(next_run_at("*/15 * * * *", self.now), self.now + 15 * 60)
        for invalid in ("61 * * * *", "* * * *", "*/0 * * * *", "1-2-3 * * * *", "@sometimes"):
            with self.subTest(invalid=invalid), self.assertRaises(ScheduleError):
                normalize_schedule(invalid)

    def test_jobs_persist_and_are_owner_and_session_scoped(self):
        job = self.create()
        reopened = PredictiveScheduleStore(self.store)
        self.assertEqual(reopened.get("owner-1", "session-1", job["id"]), job)
        with self.assertRaises(ScheduleError):
            reopened.get("owner-1", "session-2", job["id"])
        with self.assertRaises(ScheduleError):
            reopened.get("owner-2", "session-1", job["id"])
        self.assertEqual(reopened.due(owner="owner-1", session_id="session-1", now=self.now), [])
        self.assertEqual(
            reopened.due(owner="owner-1", session_id="session-1", now=job["next_run_at"])[0]["id"],
            job["id"],
        )

    def test_source_reference_rejects_secrets_paths_and_unknown_connectors(self):
        invalid = [
            {"kind": "story", "id": "mysql://user:password@host/db"},
            {"kind": "story", "id": "../../upload.csv"},
            {"kind": "connector", "id": "sales-db"},
            {"kind": "story", "id": "abc", "connection_string": "secret"},
        ]
        for reference in invalid:
            with self.subTest(reference=reference), self.assertRaises(ScheduleError):
                self.create(source_ref=reference)

    def test_enable_update_resets_due_and_retry_state(self):
        job = self.create()
        changed = self.schedules.update(
            "owner-1", "session-1", job["id"], schedule="@hourly", enabled=False, now=self.now,
        )
        self.assertFalse(changed["enabled"])
        self.assertEqual(self.schedules.due(owner="owner-1", session_id="session-1", now=self.now + 86400), [])
        changed = self.schedules.update(
            "owner-1", "session-1", job["id"], enabled=True, now=self.now,
        )
        self.assertTrue(changed["enabled"])
        self.assertEqual(changed["next_run_at"], next_run_at("@hourly", self.now))

    def test_callback_succeeds_without_starting_worker_and_schedules_again(self):
        job = self.create()
        received = []
        completed, result = self.schedules.run_job(
            job, lambda current: received.append(current) or {"run": "new-version"},
            now=job["next_run_at"],
        )
        self.assertEqual(received[0]["source_ref"], {"kind": "story", "id": "story-123"})
        self.assertEqual(received[0]["payload"], {"name": "daily churn"})
        self.assertEqual(result, {"run": "new-version"})
        self.assertEqual(completed["status"], "scheduled")
        self.assertEqual(completed["retry_count"], 0)
        self.assertEqual(completed["last_run_at"], job["next_run_at"])
        self.assertGreater(completed["next_run_at"], completed["last_run_at"])

    def test_failure_persists_redacted_error_and_backoff_then_exhaustion(self):
        job = self.create(max_retries=1)

        def failing(_job):
            raise RuntimeError("token=very-secret at https://user:password@example.test/db")

        completed, result = self.schedules.run_job(job, failing, now=job["next_run_at"])
        self.assertIsNone(result)
        self.assertEqual(completed["status"], "retry")
        self.assertEqual(completed["retry_count"], 1)
        self.assertNotIn("very-secret", completed["last_error"])
        self.assertNotIn("user:password", completed["last_error"])
        retry_due = completed["next_run_at"]
        completed, _ = self.schedules.run_job(completed, failing, now=retry_due)
        self.assertEqual(completed["status"], "error")
        self.assertEqual(completed["retry_count"], 1)
        self.assertGreater(completed["next_run_at"], retry_due)

    def test_claim_is_atomic_and_run_due_only_executes_available_jobs(self):
        first, second = self.create(), self.create(source_ref={"kind": "run", "id": "run-456"})
        due = self.schedules.due(now=first["next_run_at"])
        self.assertEqual({item["id"] for item in due}, {first["id"], second["id"]})
        self.assertIsNotNone(self.schedules.claim(first["id"], now=first["next_run_at"]))
        self.assertIsNone(self.schedules.claim(first["id"], now=first["next_run_at"]))
        seen = []
        self.schedules.run_due(lambda job: seen.append(job["id"]), now=first["next_run_at"])
        self.assertEqual(seen, [second["id"]])

    def test_delete_owner_removes_all_session_schedules(self):
        self.create()
        self.create(session_id="session-2")
        self.create(owner="owner-2", session_id="session-1")
        self.assertEqual(self.schedules.delete_owner("owner-1"), 2)
        self.assertEqual(self.schedules.list("owner-1", "session-1"), [])
        self.assertEqual(len(self.schedules.list("owner-2", "session-1")), 1)

    def test_updates_cannot_clear_a_running_claim(self):
        job = self.create()
        claimed = self.schedules.claim(job["id"], now=job["next_run_at"])
        updated = self.schedules.update(
            "owner-1", "session-1", job["id"], enabled=False, now=job["next_run_at"] + 1,
        )
        self.assertTrue(claimed)
        self.assertEqual(updated["status"], "running")
        self.assertFalse(updated["enabled"])
        self.assertIsNone(self.schedules.claim(job["id"], now=job["next_run_at"] + 1))


if __name__ == "__main__":
    unittest.main()
