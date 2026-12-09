import io
import json
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import jwt
import pyarrow.parquet as pq
from cryptography.hazmat.primitives.asymmetric import rsa
from openpyxl import Workbook

import data_story as story
import parquet_store
from app import create_app
from parquet_assistant import ParquetAssistant
from sql_assistant import AssistantError, QueryRejected, Settings

SETTINGS = Settings("https://example.invalid", "key", "2024-01-01", "deployment", "", 3306, "", "")
TENANT = "11111111-1111-4111-8111-111111111111"
CLIENT = "22222222-2222-4222-8222-222222222222"
OWNER = "33333333-3333-4333-8333-333333333333"


class ConversionTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())

    def test_csv_is_chunked_into_typed_partitions(self):
        source = self.folder / "big.csv"
        source.write_text("region,amount,note\n" + "".join(f"R{i % 3},{i},n{i}\n" for i in range(25)) + "R0,oops,x\n")
        stages = []
        with patch("parquet_store.CHUNK_ROWS", 10):
            info = parquet_store.convert(source, self.folder / "out", stages.append)
        self.assertEqual(stages, ["Scanning file", "Converting to Parquet", "Optimizing storage", "Analysis ready"])
        sheet = info["sheets"][0]
        self.assertEqual((sheet["rows"], sheet["columns"], sheet["coerced"]), (26, 3, 1))
        parts = sorted((self.folder / "out" / "data").glob("part-*.parquet"))
        self.assertEqual(len(parts), 3)
        table = parquet_store.dataset(self.folder / "out" / "data").to_table()
        self.assertEqual(str(table.schema.field("amount").type), "double")
        self.assertEqual(str(table.schema.field("region").type), "string")
        self.assertEqual(json.loads((self.folder / "out" / "dataset.json").read_text())["sheets"][0]["rows"], 26)

    def test_json_jsonl_tsv_and_workbook_sheets(self):
        (self.folder / "a.json").write_text(json.dumps({"rows": [{"id": 1, "city": "Pune"}, {"id": 2, "city": "Goa", "zip": 1}]}))
        (self.folder / "b.jsonl").write_text('{"id": 1}\n{"id": 2}\n')
        (self.folder / "c.tsv").write_text("x\ty\n1\t2\n")
        book = Workbook()
        book.active.title = "One"
        book.active.append(["a", "b"])
        book.active.append([1, 2])
        hidden = book.create_sheet("Hidden")
        hidden.append(["z"])
        hidden.append([1])
        hidden.sheet_state = "hidden"
        two = book.create_sheet("Two")
        two.append(["c"])
        two.append(["x"])
        book.save(self.folder / "d.xlsx")
        results = {name: parquet_store.convert(self.folder / name, self.folder / ("out-" + name)) for name in
                   ("a.json", "b.jsonl", "c.tsv", "d.xlsx")}
        self.assertEqual(results["a.json"]["sheets"][0]["columns"], 3)
        self.assertEqual(results["b.jsonl"]["sheets"][0]["rows"], 2)
        self.assertEqual(results["c.tsv"]["sheets"][0]["columns"], 2)
        self.assertEqual([sheet["name"] for sheet in results["d.xlsx"]["sheets"]], ["One", "Two"])
        self.assertLess(results["d.xlsx"]["parquet_bytes"], 10_000)

    def test_unsupported_and_empty_files_are_explained(self):
        (self.folder / "empty.csv").write_text("\n\n")
        (self.folder / "x.pdf").write_bytes(b"%PDF")
        with self.assertRaisesRegex(AssistantError, "no readable table"):
            parquet_store.convert(self.folder / "empty.csv", self.folder / "out")
        self.assertFalse((self.folder / "out").exists())
        with self.assertRaisesRegex(AssistantError, "cannot be converted"):
            parquet_store.convert(self.folder / "x.pdf", self.folder / "out2")

    def test_frame_bytes_round_trip_and_threshold(self):
        frame = story.frame_from_rows([["a", "b"], ["1", ""], ["2", "x"]])
        data = parquet_store.frame_bytes(frame)
        self.assertTrue(parquet_store.is_parquet(data))
        self.assertEqual(parquet_store.frame_from_bytes(data).values.tolist(), [["1", ""], ["2", "x"]])
        self.assertEqual(parquet_store.threshold_bytes({"PARQUET_THRESHOLD_MB": "2"}), 2 * 1024 * 1024)
        self.assertEqual(parquet_store.threshold_bytes({"PARQUET_THRESHOLD_MB": "bad"}), 50 * 1024 * 1024)


class ParquetQueryTests(unittest.TestCase):
    def setUp(self):
        folder = Path(tempfile.mkdtemp())
        (folder / "s.csv").write_text("circle,price\nNorth,10\nNorth,20\nSouth,5\n")
        parquet_store.convert(folder / "s.csv", folder / "out")
        self.assistant = ParquetAssistant(SETTINGS, folder / "out" / "data", "subscribers")
        self.addCleanup(self.assistant.close)
        self.schema = self.assistant.discover_schema()

    def test_aggregates_run_on_parquet(self):
        result = self.assistant.timed_execute(
            "SELECT `circle`, SUM(`price`) AS total FROM `excel`.`records` GROUP BY `circle` ORDER BY total DESC", self.schema)
        self.assertEqual(result.rows, [["North", 30.0], ["South", 5.0]])
        self.assertIn("SUM", result.sql)
        self.assertIsNone(self.assistant.local_query("How many records?", [], self.schema))

    def test_writes_files_and_other_tables_are_refused(self):
        for unsafe in ("DELETE FROM `excel`.`records`", "SELECT * FROM read_csv('/etc/hosts')",
                       "SELECT * FROM `excel`.`other`", "COPY records TO '/tmp/x.csv'"):
            with self.subTest(sql=unsafe), self.assertRaises(QueryRejected):
                self.assistant.timed_execute(unsafe, self.schema)
        with self.assertRaises(Exception):
            self.assistant.connection.execute("SELECT * FROM read_csv('/etc/hosts')").fetchall()


class ParquetAppTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def setUp(self):
        self.folder = Path(tempfile.mkdtemp())
        for module in ("app", "sql_assistant"):
            config = patch(f"{module}.read_config", return_value={})
            config.start()
            self.addCleanup(config.stop)
        keys = patch.object(jwt.PyJWKClient, "get_signing_key_from_jwt", return_value=SimpleNamespace(key=self.key.public_key()))
        keys.start()
        self.addCleanup(keys.stop)
        self.app = create_app({
            "TESTING": True, "PRIVATE_APP": True, "PRIVATE_TENANT_ID": TENANT, "PRIVATE_CLIENT_ID": CLIENT,
            "PRIVATE_OWNER_ID": OWNER, "STORE_PATH": self.folder / "private.sqlite3", "LOG_DIR": self.folder / "logs",
            "PARQUET_THRESHOLD_BYTES": 200, "STORY_UPLOAD_WAIT": 30,
        })
        self.client = self.app.test_client()
        now = int(time.time())
        token = jwt.encode({"iss": f"https://login.microsoftonline.com/{TENANT}/v2.0", "aud": CLIENT, "tid": TENANT,
                            "oid": OWNER, "sub": "s", "iat": now, "nbf": now, "exp": now + 3600}, self.key, algorithm="RS256")
        self.headers = {"X-MS-TOKEN-AAD-ID-TOKEN": token}
        self.client.get("/", headers=self.headers)
        with self.client.session_transaction() as session:
            self.headers["X-CSRF-Token"] = session["csrf"]

    def post(self, path, body):
        return self.client.post(path, json=body, headers=self.headers)

    def upload_large_csv(self):
        content = b"circle,price\n" + b"".join(b"%s,%d\n" % (b"North" if i % 2 else b"South", i) for i in range(60))
        start = self.post("/api/upload-chunks", {"name": "subscribers.csv", "size": len(content)}).json
        piece = self.client.post(f"/api/upload-chunks/{start['upload_id']}/0", data=content,
                                 headers={**self.headers, "Content-Type": "application/octet-stream"})
        self.assertEqual(piece.status_code, 200, piece.json)
        return self.post(f"/api/upload-chunks/{start['upload_id']}/finish", {})

    def test_large_upload_becomes_parquet_chat_source_answered_on_full_data(self):
        response = self.upload_large_csv()
        self.assertEqual(response.status_code, 201, response.json)
        self.assertLess(response.json["parquet"]["parquet_bytes"], 4000)
        source = response.json["sources"][0]
        self.assertEqual(source["label"], "subscribers / data (Parquet)")
        stored = list((self.app.extensions["parquet"].folder).rglob("*.parquet"))
        self.assertEqual(sum(pq.ParquetFile(path).metadata.num_rows for path in stored), 60)
        self.assertEqual(self.post("/api/new", {"source": source["id"]}).status_code, 200)
        summary = self.client.get("/api/workspace", headers=self.headers).json["workbook"]
        self.assertEqual((summary["rows"], summary["columns"], summary["format"]), (60, 2, "parquet"))
        plans = iter([{"sql": "SELECT `circle`, COUNT(*) AS n FROM `excel`.`records` GROUP BY `circle` ORDER BY `circle`"},
                      {"title": "Counts", "summary": "North 30, South 30.", "findings": [], "actions": [], "limitations": []}])
        with patch("app.Settings.from_env", return_value=SETTINGS), \
                patch.object(ParquetAssistant, "complete", side_effect=lambda messages: next(plans)):
            denied = self.post("/api/chat", {"question": "Count by circle"})
            self.assertEqual(denied.status_code, 422)
            answer = self.post("/api/chat", {"question": "Count by circle", "allow_external_ai": True})
        self.assertEqual(answer.status_code, 200, answer.json)
        report = self.client.get(f"/api/reports/{answer.json['message']['report_id']}", headers=self.headers).json["document"]
        self.assertEqual(report["sources"], ["subscribers · data (Parquet)"])
        self.assertEqual(report["validation"]["label"], "High")

    def test_dataset_opens_in_data_story_without_reupload_and_can_be_deleted(self):
        source = self.upload_large_csv().json["sources"][0]["id"]
        with patch("data_story.MAX_ROWS", 10):
            self.assertEqual(self.post("/api/datasets/story", {"source": source}).status_code, 422)
        opened = self.post("/api/datasets/story", {"source": source})
        self.assertEqual(opened.status_code, 201, opened.json)
        self.assertEqual((opened.json["rows"], opened.json["columns"]), (60, 2))
        again = self.post("/api/datasets/story", {"source": source})
        self.assertEqual((again.status_code, again.json["id"]), (200, opened.json["id"]))
        self.assertEqual(self.post("/api/new", {"source": source}).status_code, 200)
        folder = self.app.extensions["parquet"].folder / source.split(":")[1]
        self.assertTrue(folder.is_dir())
        self.assertEqual(self.post("/api/uploads/delete", {"source": source, "confirm": True}).status_code, 200)
        self.assertFalse(folder.exists())
        self.assertEqual(self.post("/api/new", {"source": source}).status_code, 422)

    def test_browser_compressed_upload_is_unpacked_and_bounded(self):
        import gzip
        content = b"circle,price\n" + b"".join(b"North,%d\n" % i for i in range(80))
        packed = gzip.compress(content)

        def send(data, **extra):
            start = self.post("/api/upload-chunks", {"name": "s.csv", "size": len(data), **extra}).json
            self.client.post(f"/api/upload-chunks/{start['upload_id']}/0", data=data,
                             headers={**self.headers, "Content-Type": "application/octet-stream"})
            return self.post(f"/api/upload-chunks/{start['upload_id']}/finish", {})

        response = send(packed, encoding="gzip")
        self.assertEqual(response.status_code, 201, response.json)
        self.assertEqual(response.json["parquet"]["sheets"][0]["rows"], 80)
        with patch("app.MAX_EXPANDED_UPLOAD", 100):
            bomb = send(packed, encoding="gzip")
        self.assertEqual(bomb.status_code, 422)
        self.assertIn("decompressed", bomb.json["error"])
        self.assertEqual(send(b"not gzip", encoding="gzip").status_code, 422)
        self.assertEqual(self.post("/api/upload-chunks", {"name": "s.csv", "size": 5, "encoding": "br"}).status_code, 400)

    def test_jobs_report_progress_stages(self):
        jobs = story.UploadJobs()
        gate, seen = __import__("threading").Event(), []

        def work(report):
            report("Converting to Parquet")
            gate.wait(5)
            return {"ok": True}

        job = jobs.start("owner", work)
        for _ in range(50):
            state = jobs.wait("owner", job, 0.05)
            seen.append(state["stage"])
            if state["stage"] == "Converting to Parquet":
                break
        self.assertIn("Converting to Parquet", seen)
        gate.set()
        self.assertEqual(jobs.wait("owner", job, 5)["story"], {"ok": True})


if __name__ == "__main__":
    unittest.main()
