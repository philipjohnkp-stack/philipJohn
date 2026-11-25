import csv
import gzip
import io
import json
import math
import re
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import httpx
import pandas as pd
from openai import APIConnectionError
from openpyxl import Workbook, load_workbook

import data_story as story
from app import create_app
from sql_assistant import Settings


HEADER = ["Record ID", "patient_id", "Patient Name ", "GENDER", "Age(yrs)", "Bill Amt"]


class MessyAmountTests(unittest.TestCase):
    def test_currency_words_and_regional_separators_parse_without_guessing_text(self):
        values = ["127.894,65", "10.726,04 TL", "$ 921.52", "Rs. 1,23,456", "TRY 7028", "RM 1,234.50", "5,000/-", "(500)", "-250.5",
                  "55,000", "1,5", "ABC123", "Mon 12", "12 apples", "TBD", "", "2024-01-05"]
        expected = [127894.65, 10726.04, 921.52, 123456.0, 7028.0, 1234.5, 5000.0, -500.0, -250.5, 55000.0, 1.5]
        parsed = story.parse_numbers(pd.Series(values)).tolist()
        self.assertEqual(parsed[:len(expected)], expected)
        self.assertTrue(all(math.isnan(item) for item in parsed[len(expected):]))

    def test_hospital_columns_are_detected_as_healthcare_not_hr(self):
        columns = ["Record ID", "patient_id", "Patient Name", "GENDER", "Age(yrs)", "Hospital/Branch", "Dept", "Admission Type",
                   "Admit Date", "Discharge_dt", "Diagnosis / Complaint", "Insurance", "Bill Amt", "Payment status"]
        self.assertEqual(story.detect_domain(columns)[0], "healthcare")
        self.assertEqual(story.detect_domain(["emp_id", "name", "department", "salary", "join_date", "status", "rating"])[0], "hr")


class TitleRowTests(unittest.TestCase):
    def test_report_title_and_metadata_rows_above_the_header_are_skipped(self):
        rows = [
            ["IHH Healthcare Berhad "], ["Generated: 03/01/2025 ", "", "Source: HIS_PROD_v3.2", "", "User: rpt_batch"], [],
            HEADER, ["ADM1", "p1", "Ann Lee", "F", "32", "1089.30"], HEADER, ["ADM2", "p2", "Raj Kumar", "M", "40", "10.5"],
        ]
        frame = story.frame_from_rows(rows)
        self.assertEqual(list(frame.columns), ["Record ID", "patient_id", "Patient Name", "GENDER", "Age(yrs)", "Bill Amt"])
        self.assertEqual(frame["Record ID"].tolist(), ["ADM1", "ADM2"])  # the repeated header row is dropped too
        self.assertEqual(frame.attrs["skipped_title_rows"], 2)

    def test_ordinary_files_and_narrow_files_are_unchanged(self):
        plain = story.frame_from_rows([HEADER, ["ADM1", "p1", "Ann", "F", "32", "5"]])
        self.assertEqual((list(plain.columns), plain.attrs["skipped_title_rows"]), (HEADER[:2] + ["Patient Name", "GENDER", "Age(yrs)", "Bill Amt"], 0))
        narrow = story.frame_from_rows([["Title"], ["a", "b"], ["1", "2"]])  # too narrow to tell a title from a header
        self.assertEqual(list(narrow.columns), ["Title", "Column 2"])
        numeric_first = story.frame_from_rows([["Region", "Amount", "Qty", "Day"], ["N", "5", "2", "Mon"]])
        self.assertEqual(list(numeric_first.columns), ["Region", "Amount", "Qty", "Day"])
        with self.assertRaises(story.AssistantError):
            story.frame_from_rows([[], [""]])

    def test_xlsx_upload_with_title_rows_reads_real_column_names(self):
        book = Workbook()
        sheet = book.active
        sheet.title = "Admissions_Extract"
        for row in ([["IHH Healthcare Berhad"], ["Generated: 03/01/2025", None, "Source: HIS"], [None], HEADER]
                    + [[f"ADM{i}", f"p{i}", "Ann Lee", "F", 30 + i, 100.5 + i] for i in range(6)]):
            sheet.append(row)
        buffer = io.BytesIO()
        book.save(buffer)
        book.close()
        frame, meta = story.read_upload("ihh.xlsx", buffer.getvalue())
        self.assertEqual(list(frame.columns)[:3], ["Record ID", "patient_id", "Patient Name"])
        self.assertEqual((len(frame), meta["skipped_title_rows"], meta["sheet"]), (6, 2, "Admissions_Extract"))


def messy_csv() -> bytes:
    rows = [["emp_id", "name", "department", "salary", "join_date", "email", "status", "rating"]]
    departments = ["Finance", "finance", "Fin", "Sales", " sales ", "HR", "Support"]
    for index in range(120):
        year = 2021 + index % 4
        month = 1 + index % (6 if year == 2024 else 12)
        joined = f"{year}-{month:02d}-15" if index % 2 else f"15/{month:02d}/{year}"
        salary = "-1" if index == 3 else "$55,000" if index == 4 else str(40000 + index * 100)
        rating = "99" if index == 5 else str(1 + index % 5)
        rows.append([str(1000 + index), f"Person {index}", departments[index % len(departments)], salary,
                     joined, f"p{index}@example.com", ["Active", "A", "Probation"][index % 3], rating])
    rows.append(rows[1])
    rows.append(["2000", "=HYPERLINK(\"http://x\")", "Sales", "50000", "2024-01-15", "x@example.com", "Active", "3"])
    output = io.StringIO()
    csv.writer(output).writerows(rows)
    return output.getvalue().encode()


class DataStoryTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        root = Path(self.directory.name)
        self.app = create_app({"TESTING": True, "STORE_PATH": root / "test.sqlite3", "LOG_DIR": root / "logs"})
        self.client = self.app.test_client()
        self.csrf = self.token(self.client)

    def tearDown(self):
        self.directory.cleanup()

    @staticmethod
    def token(client):
        client.get("/")
        with client.session_transaction() as session:
            return session["csrf"]

    def upload(self, content=None, name="employees.csv", client=None, csrf=None):
        client = client or self.client
        return client.post(
            "/api/story/upload", data={"file": (io.BytesIO(content or messy_csv()), name)},
            headers={"X-CSRF-Token": csrf or self.csrf}, content_type="multipart/form-data",
        )

    def post(self, path, data=None):
        return self.client.post(path, json=data or {}, headers={"X-CSRF-Token": self.csrf})

    def test_upload_detects_domain_fields_and_issues(self):
        response = self.upload()
        self.assertEqual(response.status_code, 201)
        data = response.get_json()
        self.assertEqual(data["domain"], "hr")
        self.assertEqual(data["settings"]["date_column"], "join_date")
        self.assertEqual(data["settings"]["measure"], "salary")
        self.assertEqual(data["settings"]["dimension"], "department")
        keys = {(issue["key"], issue["column"]) for issue in data["issues"]}
        self.assertIn(("duplicate_rows", None), keys)
        self.assertIn(("label_case", "department"), keys)
        self.assertIn(("number_text", "salary"), keys)
        self.assertIn(("invalid_values", "salary"), keys)
        self.assertIn(("invalid_values", "rating"), keys)
        self.assertIn(("date_format", "join_date"), keys)
        self.assertTrue(any(warning["key"] == "label_abbreviations" for warning in data["warnings"]))

    def test_clean_preview_story_and_downloads(self):
        identity = self.upload().get_json()["id"]
        cleaned = self.post(f"/api/story/{identity}/clean", {"mode": "rules"}).get_json()
        self.assertTrue(cleaned["cleaned"])
        self.assertTrue(any("duplicate" in line for line in cleaned["clean_log"]))
        preview = self.client.get(f"/api/story/{identity}/preview").get_json()
        for column in ("Year(join_date)", "Semester(join_date)", "Quarter(join_date)", "Month(join_date)", "quality_flags"):
            self.assertIn(column, preview["columns"])
        self.assertEqual(preview["total"], 121)
        self.assertEqual(len(preview["rows"]), story.PREVIEW_PAGE)
        departments = {row[preview["columns"].index("department")] for row in preview["rows"]}
        self.assertNotIn("finance", departments)
        self.assertNotIn("sales", departments)
        dates = {row[preview["columns"].index("join_date")] for row in preview["rows"]}
        self.assertTrue(all(len(value) == 10 and value[4] == "-" for value in dates))

        view = self.post(f"/api/story/{identity}/view").get_json()
        self.assertEqual(view["year"], 2024)
        self.assertEqual(view["period"], "YTD")
        self.assertEqual({chart["type"] for chart in view["charts"]}, {"trend", "line", "bars"})
        self.assertFalse(view["positive_is_good"])
        self.assertTrue(view["summary"] and view["recommendations"] and view["thought_process"])
        self.assertTrue(any("caution" in tip for tip in view["recommendations"]))
        mtd = self.post(f"/api/story/{identity}/view", {"period": "MTD", "year": 2023, "month": 3})
        self.assertEqual(mtd.status_code, 200)
        self.assertEqual(self.post(f"/api/story/{identity}/view", {"year": 1990}).status_code, 422)

        csv_file = self.client.get(f"/api/story/{identity}/download?format=csv")
        self.assertEqual(csv_file.status_code, 200)
        self.assertIn("'=HYPERLINK", csv_file.data.decode("utf-8-sig"))
        xlsx_file = self.client.get(f"/api/story/{identity}/download?format=xlsx")
        book = load_workbook(io.BytesIO(xlsx_file.data))
        values = [cell.value for row in book.active.iter_rows() for cell in row]
        self.assertIn('=HYPERLINK("http://x")', values)
        self.assertFalse(any(cell.data_type == "f" for row in book.active.iter_rows() for cell in row))

    def test_invalid_values_are_flagged_and_excluded(self):
        rows = [["salary", "rating"], ["100", "4"], ["-5", "99"]] + [[str(200 + i), str(1 + i % 5)] for i in range(18)]
        frame = story.frame_from_rows(rows)
        profile = story.column_profile(frame)
        checks = story.quality_issues(frame, profile, None)
        cleaned, types, _ = story.apply_cleaning(frame, profile, checks["issues"])
        self.assertEqual(cleaned.loc[1, story.FLAG_COLUMN], "salary invalid; rating invalid")
        self.assertEqual(cleaned.loc[0, story.FLAG_COLUMN], "")
        typed = story.typed_frame(cleaned, types)
        self.assertEqual(typed["salary"].sum(), 100 + sum(200 + i for i in range(18)))
        self.assertEqual(typed["rating"].max(), 5)

    def test_files_are_private_to_the_session_and_deleted_with_history(self):
        identity = self.upload().get_json()["id"]
        other = self.app.test_client()
        other_csrf = self.token(other)
        self.assertEqual(other.get(f"/api/story/{identity}").status_code, 422)
        self.assertEqual(other.get("/api/story/files").get_json()["files"], [])
        self.assertEqual(other.post(f"/api/story/{identity}/delete", json={}, headers={"X-CSRF-Token": other_csrf}).status_code, 404)
        self.assertEqual(len(self.client.get("/api/story/files").get_json()["files"]), 1)
        self.assertEqual(self.post("/api/history/clear", {"confirm": True}).status_code, 200)
        self.assertEqual(self.client.get("/api/story/files").get_json()["files"], [])
        with self.app.extensions["store"].connect() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM stories").fetchone()[0], 0)

    def test_single_file_delete(self):
        identity = self.upload().get_json()["id"]
        self.assertEqual(self.post(f"/api/story/{identity}/delete").status_code, 200)
        self.assertEqual(self.client.get(f"/api/story/{identity}").status_code, 422)

    def slow_app(self):
        root = Path(self.directory.name)
        app = create_app({"TESTING": True, "STORY_UPLOAD_WAIT": 0, "STORE_PATH": root / "slow.sqlite3",
                          "LOG_DIR": root / "slow-logs"})
        client = app.test_client()
        return client, self.token(client)

    def test_slow_upload_finishes_in_background_after_request_returns(self):
        client, csrf = self.slow_app()
        gate = threading.Event()
        real = story.read_upload

        def slow(*args):
            gate.wait(10)
            return real(*args)

        with mock.patch.object(story, "read_upload", side_effect=slow):
            started = self.upload(client=client, csrf=csrf)
            self.assertEqual(started.status_code, 202)
            job = started.get_json()["job"]
            self.assertEqual(client.get("/api/story/files").get_json()["files"], [])
            other = client.application.test_client()
            self.token(other)
            self.assertEqual(other.get(f"/api/story/jobs/{job}").status_code, 422)
            gate.set()
            finished = client.get(f"/api/story/jobs/{job}")
        self.assertEqual(finished.status_code, 200, finished.get_json())
        data = finished.get_json()
        self.assertEqual(data["domain"], "hr")
        self.assertEqual(data["rows"], 122)
        self.assertEqual([item["id"] for item in client.get("/api/story/files").get_json()["files"]], [data["id"]])
        self.assertEqual(client.get(f"/api/story/{data['id']}").status_code, 200)

    def test_background_upload_failures_are_reported(self):
        client, csrf = self.slow_app()
        started = self.upload(b"a,b\n", name="empty.csv", client=client, csrf=csrf)
        if started.status_code == 202:
            started = client.get(f"/api/story/jobs/{started.get_json()['job']}")
        self.assertEqual(started.status_code, 422)
        self.assertIn("no data rows", started.get_json()["error"])
        with mock.patch.object(story, "read_upload", side_effect=RuntimeError("secret detail")):
            started = self.upload(client=client, csrf=csrf)
            if started.status_code == 202:
                started = client.get(f"/api/story/jobs/{started.get_json()['job']}")
        self.assertEqual(started.status_code, 422)
        self.assertNotIn("secret detail", started.get_json()["error"])
        self.assertEqual(client.get("/api/story/jobs/" + "f" * 32).status_code, 422)
        self.assertEqual(client.get("/api/story/jobs/not-a-job").status_code, 422)

    def test_background_upload_queue_is_bounded(self):
        jobs = story.UploadJobs()
        gate = threading.Event()
        started = [jobs.start("owner", lambda: gate.wait(10) and "x") for _ in range(story.UploadJobs.MAX_PENDING)]
        with self.assertRaisesRegex(Exception, "busy"):
            jobs.start("owner", lambda: "x")
        gate.set()
        for job in started:
            self.assertEqual(jobs.wait("owner", job, 10)["status"], "done")
        self.assertEqual(jobs.wait("owner", jobs.start("owner", lambda: "y"), 10)["story"], "y")

    def test_upload_validation(self):
        self.assertEqual(self.upload(b"a,b\n1,2\n", name="data.txt").status_code, 422)
        self.assertEqual(self.upload(b"a,b\n", name="empty.csv").status_code, 422)
        with mock.patch.object(story, "MAX_FILE_BYTES", 10):
            self.assertEqual(self.upload(b"a,b\n1,2\n3,4\n", name="big.csv").status_code, 422)
        response = self.client.post(
            "/api/story/upload", data={"file": (io.BytesIO(messy_csv()), "x.csv")}, content_type="multipart/form-data",
        )
        self.assertEqual(response.status_code, 403)
        for _ in range(story.MAX_FILES_PER_SESSION - 1):
            self.assertEqual(self.upload(b"a,b\n1,2\n").status_code, 201)
        self.assertEqual(self.upload(b"a,b\n1,2\n").status_code, 201)
        self.assertEqual(self.upload(b"a,b\n1,2\n").status_code, 422)

    def test_xlsx_upload_uses_first_visible_sheet(self):
        book = Workbook()
        hidden = book.active
        hidden.title = "Hidden"
        hidden.sheet_state = "hidden"
        sheet = book.create_sheet("Data")
        sheet.append(["Region", "Sales", "Order date"])
        sheet.append(["East", 10.5, "2024-01-02"])
        sheet.append(["West", 20, "2023-01-05"])
        output = io.BytesIO()
        book.save(output)
        data = self.upload(output.getvalue(), name="sales.xlsx").get_json()
        self.assertEqual(data["sheet"], "Data")
        self.assertEqual(data["rows"], 2)
        self.assertEqual(data["settings"]["measure"], "Sales")

    def test_xlsx_reader_matches_openpyxl_and_rejects_entities(self):
        import zipfile
        from datetime import datetime
        book = Workbook()
        sheet = book.active
        sheet.append(["Name", "Joined", "Salary", "Active"])
        sheet.append(["Ann", datetime(2023, 12, 31, 14, 30), 51868.5, True])
        sheet.append(["=SUM(1)", None, 10, False])
        sheet["A3"].data_type = "s"
        output = io.BytesIO()
        book.save(output)
        content = output.getvalue()
        fast = story.frame_from_rows(story.fast_xlsx_rows(content)[0])
        slow = story.frame_from_rows(story.read_xlsx_rows(content)[0])
        self.assertTrue(fast.equals(slow))
        self.assertEqual(fast.loc[0, "Joined"], "2023-12-31 14:30:00")
        source = zipfile.ZipFile(io.BytesIO(content))
        bad = io.BytesIO()
        with zipfile.ZipFile(bad, "w") as archive:
            for info in source.infolist():
                body = source.read(info)
                if info.filename == "xl/worksheets/sheet1.xml":
                    body = b"<!-- " + b"x" * 1_100_000 + b' -->\n<!DOCTYPE x [<!ENTITY a "a">]>' + body
                archive.writestr(info, body)
        self.assertEqual(self.upload(bad.getvalue(), name="bad.xlsx").status_code, 422)

    def test_review_regressions(self):
        import zipfile
        with mock.patch.object(story, "MAX_ROWS", 1000):
            with self.assertRaises(story.AssistantError):
                story.read_upload("x.csv", b"a,b\n1,2\n" + b"\n" * 5000)
        with self.assertRaises(story.AssistantError):
            story.read_upload("x.csv", b'a,b\n"x,1\n' + b"y,2\n" * 40000)
        frame = story.frame_from_rows([["Rating", "Manager Rating", story.FLAG_COLUMN], ["4", "3", "Manager Rating invalid"]])
        typed = story.typed_frame(frame, {"Rating": "number", "Manager Rating": "number", story.FLAG_COLUMN: "text"})
        self.assertEqual(typed.loc[0, "Rating"], 4)
        self.assertTrue(typed["Manager Rating"].isna().all())

        book = Workbook()
        book.active.append(["a", "b"])
        book.active.append(["x", 1])
        output = io.BytesIO()
        book.save(output)
        source = zipfile.ZipFile(io.BytesIO(output.getvalue()))
        utf16 = ('<?xml version="1.0" encoding="UTF-16"?><!DOCTYPE r [<!ENTITY a "aaaa">]>'
                 '<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><si><t>&a;</t></si></sst>').encode("utf-16")
        bad = io.BytesIO()
        with zipfile.ZipFile(bad, "w") as archive:
            for info in source.infolist():
                archive.writestr(info, source.read(info))
            archive.writestr("xl/sharedStrings.xml", utf16)
        with self.assertRaises(story.AssistantError):
            list(story.fast_xlsx_rows(bad.getvalue())[0])
        self.assertEqual(self.upload(bad.getvalue(), name="bad.xlsx").status_code, 422)

        wide = io.BytesIO()
        with zipfile.ZipFile(wide, "w") as archive:
            for info in source.infolist():
                body = source.read(info)
                if info.filename == "xl/worksheets/sheet1.xml":
                    cells = "<c><v>1</v></c>" * (story.MAX_COLUMNS + 5)
                    body = re.sub(rb"<sheetData>.*</sheetData>", f"<sheetData><row>{cells}</row></sheetData>".encode(), body, flags=re.S)
                archive.writestr(info, body)
        with self.assertRaises(story.AssistantError):
            list(story.fast_xlsx_rows(wide.getvalue())[0])

    def test_ai_label_mapping_sends_only_labels_and_validates_reply(self):
        frame = story.frame_from_rows([["name", "department"], ["Ann Lee", "Fin"], ["Bob Ray", "Finance"],
                                       ["Cy Do", "HR"], ["Di Ko", "Human Resources"]])
        profile = story.column_profile(frame)
        prompts = []

        def complete(prompt):
            prompts.append(prompt)
            return json.dumps({"department": {"Fin": "Finance", "HR": "Human Resources", "Unknown": "X"},
                               "name": {"Ann Lee": "Someone"}})

        mapping = story.ai_label_mappings(frame, profile, complete)
        self.assertEqual(mapping, {"department": {"Fin": "Finance", "HR": "Human Resources"}})
        self.assertNotIn("Ann Lee", prompts[0])
        with self.assertRaises(story.AssistantError):
            story.ai_label_mappings(frame, profile, lambda prompt: "not json")

    def test_ai_clean_route(self):
        identity = self.upload().get_json()["id"]
        with mock.patch.object(story, "ai_label_mappings", return_value={"department": {"Fin": "Finance"}}):
            data = self.post(f"/api/story/{identity}/clean", {"mode": "ai"}).get_json()
        self.assertTrue(data["ai_cleaned"])
        preview = self.client.get(f"/api/story/{identity}/preview?offset=0").get_json()
        departments = {row[preview["columns"].index("department")] for row in preview["rows"]}
        self.assertNotIn("Fin", departments)

    def test_ai_clean_uses_compatible_request_and_closes_client(self):
        identity = self.upload(b"Department,Sales\nFin,10\nFinance,20\n").get_json()["id"]
        settings = Settings("https://example.openai.azure.com", "test-key", "2024-12-01-preview",
                            "gpt-5-mini", "", 3306, "", "")

        def complete(*, model, messages, response_format):
            self.assertEqual(model, "gpt-5-mini")
            self.assertEqual(response_format, {"type": "json_object"})
            self.assertIn("Fin", messages[0]["content"])
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(
                content='{"Department": {"Fin": "Finance"}}',
            ))])

        with mock.patch("app.Settings.from_env", return_value=settings) as configure, \
                mock.patch("sql_assistant.AzureOpenAI") as azure:
            azure.return_value.chat.completions.create.side_effect = complete
            response = self.post(f"/api/story/{identity}/clean", {"mode": "ai"})
            self.assertEqual(response.status_code, 200, response.get_json())
            self.assertTrue(response.get_json()["ai_cleaned"])
            configure.assert_called_once_with(require_database=False)
            azure.return_value.chat.completions.create.assert_called_once()
            azure.return_value.close.assert_called_once()
        preview = self.client.get(f"/api/story/{identity}/preview").get_json()
        self.assertEqual([row[0] for row in preview["rows"]], ["Finance", "Finance"])

    def test_ai_clean_failure_is_visible_and_closes_client(self):
        identity = self.upload(b"Department,Sales\nFin,10\nFinance,20\n").get_json()["id"]
        settings = Settings("https://example.openai.azure.com", "test-key", "2024-12-01-preview",
                            "gpt-5-mini", "", 3306, "", "")
        with mock.patch("app.Settings.from_env", return_value=settings), \
                mock.patch("sql_assistant.AzureOpenAI") as azure:
            azure.return_value.chat.completions.create.side_effect = APIConnectionError(
                request=httpx.Request("POST", "https://example.openai.azure.com"),
            )
            response = self.post(f"/api/story/{identity}/clean", {"mode": "ai"})
            self.assertEqual(response.status_code, 422)
            self.assertIn("AI service", response.get_json()["error"])
            azure.return_value.close.assert_called_once()
        data = self.client.get(f"/api/story/{identity}").get_json()
        self.assertFalse(data["cleaned"])
        self.assertFalse(data["ai_cleaned"])

    def test_story_page_and_chat_controls_render(self):
        page = self.client.get("/story")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Data quality", page.data)
        index = self.client.get("/").data
        self.assertIn(b'id="attach-button"', index)
        self.assertIn(b'id="uploaded-files"', index)
        self.assertIn(b"uploaded files", index)
        self.assertIn(b'id="hands-free" type="checkbox" checked', page.data)
        self.assertIn(b'id="workflow-status"', page.data)
        for content in (page.data, index):
            self.assertIn(b"/static/progress.js", content)

    def test_automation_pauses_for_ambiguous_choices(self):
        fields = {
            "measures": ["Sales"], "date_columns": ["Order date"], "dimensions": ["Region"],
        }
        self.assertEqual(story.automation_review(fields, []), [])
        for key, values in (
            ("measures", []), ("measures", ["Sales", "Cost"]),
            ("date_columns", ["Order date", "Ship date"]), ("dimensions", ["Region", "Product"]),
        ):
            with self.subTest(key=key, values=values):
                self.assertTrue(story.automation_review({**fields, key: values}, []))
        self.assertTrue(story.automation_review(fields, ["Other worksheet"]))

    def test_unambiguous_upload_can_complete_automatic_analysis(self):
        response = self.upload(b"Region,Sales\nEast,10\nWest,20\nEast,30\nWest,40\n", name="sales.csv")
        self.assertEqual(response.status_code, 201)
        data = response.get_json()
        self.assertEqual(data["automation_review"], [])
        identity = data["id"]
        cleaned = self.post(f"/api/story/{identity}/clean", {"mode": "rules"})
        self.assertEqual(cleaned.status_code, 200)
        view = self.post(f"/api/story/{identity}/view").get_json()
        self.assertEqual(view["measure"], "Sales")
        self.assertEqual(view["charts"][0]["type"], "bars")
        self.assertTrue(view["summary"])
        self.assertEqual(self.client.get(f"/api/story/{identity}/download?format=xlsx").status_code, 200)

    def test_storage_is_compressed_parquet_on_disk(self):
        frame = story.frame_from_rows([["a", "b"]] + [[str(i), "x" * 20] for i in range(500)])
        blob = story.pack(frame)
        self.assertEqual((blob[:4], blob[-4:]), (b"PAR1", b"PAR1"))
        self.assertLess(len(blob), len(frame.to_csv(index=False).encode()))
        self.assertEqual(story.unpack(blob).shape, (500, 2))
        legacy = gzip.compress(frame.to_csv(index=False).encode())
        self.assertEqual(story.unpack(legacy).shape, (500, 2))
        identity = self.upload().get_json()["id"]
        stories = self.app.extensions["stories"]
        stored = stories.folder / identity / "raw.parquet"
        self.assertTrue(stored.is_file())
        with self.app.extensions["store"].connect() as db:
            self.assertEqual(db.execute("SELECT raw FROM stories WHERE id=?", (identity,)).fetchone()[0], story.FILE_MARKER)
        self.post(f"/api/story/{identity}/clean", {"mode": "rules"})
        self.assertTrue((stories.folder / identity / "cleaned.parquet").is_file())
        self.assertEqual(self.post(f"/api/story/{identity}/delete").status_code, 200)
        self.assertFalse((stories.folder / identity).exists())

    def test_scheduled_replace_uses_generation_markers_without_mixed_files(self):
        identity = self.upload().get_json()["id"]
        stories = self.app.extensions["stories"]
        with self.client.session_transaction() as session:
            owner = session["story_owner"]
        record = stories.get(owner, identity)
        refreshed = story.frame_from_rows([["a", "b"], ["refresh", "2"]])
        meta = {**record["meta"], "filename": "refreshed.csv", "rows": 1}
        self.assertTrue(stories.replace(owner, identity, meta, refreshed, story.pack(refreshed)))
        stored = stories.get(owner, identity)
        self.assertTrue(story.unpack(stored["raw"]).equals(refreshed))
        self.assertTrue(story.unpack(stored["cleaned"]).equals(refreshed))
        with self.app.extensions["store"].connect() as db:
            row = db.execute("SELECT raw, cleaned FROM stories WHERE id=?", (identity,)).fetchone()
        self.assertTrue(row["raw"].startswith(story.FILE_MARKER_PREFIX))
        self.assertTrue(row["cleaned"].startswith(story.FILE_MARKER_PREFIX))
        self.assertTrue((stories.folder / identity / "raw.parquet").exists())


if __name__ == "__main__":
    unittest.main()
