import tempfile
import unittest
from pathlib import Path

from predictive_store import ModelStore, Vault, resolve_role
from storage import Store


class ModelStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.models = ModelStore(Store(Path(self.tmp.name) / "t.db"), Vault("secret"))

    def add(self, owner="o1", name="m"):
        return self.models.add_run(owner, "s1", "f.csv", {"task": "regression", "target": "y"}, {"metrics": {"r2": 0.5}}, {"w": [1, 2, 3]}, name)

    def test_versions_increment_per_name(self):
        self.assertEqual([self.add()["version"], self.add()["version"], self.add(name="other")["version"]], [1, 2, 1])

    def test_bundle_is_sealed_and_owner_scoped(self):
        run = self.add()
        self.assertEqual(self.models.load_bundle("o1", run["id"])["w"], [1, 2, 3])
        with self.assertRaises(Exception):
            self.models.load_bundle("someone-else", run["id"])
        with self.models.store.connect() as db:
            blob = db.execute("SELECT model FROM ml_runs").fetchone()[0]
        self.assertNotIn(b"\x80", blob[:1])

    def test_audit_chain_detects_tampering(self):
        for i in range(3):
            self.models.audit("a", "admin", "train", "ok", detail={"i": i})
        self.assertTrue(self.models.verify_audit()["ok"])
        with self.models.store.connect() as db:
            db.execute("UPDATE ml_audit SET status='fail' WHERE id=2")
        result = self.models.verify_audit()
        self.assertFalse(result["ok"])
        self.assertEqual(result["broken_at"], 2)

    def test_resolve_role(self):
        self.assertEqual(resolve_role("u1", {"u1": "admin"}, "analyst"), "admin")
        self.assertEqual(resolve_role("u2", {"u1": "admin"}, "analyst"), "analyst")


if __name__ == "__main__":
    unittest.main()
