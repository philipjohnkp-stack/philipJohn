import io
import json
import struct
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from xml.etree import ElementTree as ET
from zipfile import ZipFile

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from openpyxl import Workbook, load_workbook

from app import create_app
from private_workspace import GeneralAssistant
from sql_assistant import Settings
from workbook_builder import (
    build_workbook_bytes,
    is_vba_workbook_request,
    is_workbook_creation_request,
    ovba_compress,
    ovba_decompress,
    verify_generated_workbook,
)

TENANT = "11111111-1111-4111-8111-111111111111"
CLIENT = "22222222-2222-4222-8222-222222222222"
OWNER = "33333333-3333-4333-8333-333333333333"
AI_SETTINGS = Settings(
    "https://example.openai.azure.com", "key", "2024-02-01", "gpt-test",
    "127.0.0.1", 3306, "u", "p",
)


class WorkbookBuilderTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)

    def test_intent_detection_distinguishes_workbook_creation_from_queries_and_concepts(self):
        for prompt in (
            "Create an Excel workbook with 100 sales records and a summary chart.",
            "Project 7: Interactive Employee Management System Using VBA UserForms\nExpected Deliverable: An interactive Excel-based employee management application with working VBA forms and buttons.",
            "Explain this snip.\n\nText from snip:\nCreate an employee database in Excel. Design a custom VBA UserForm for employee data entry. Implement Add, Search, Update, and Delete functionality.",
            "Build a macro-enabled .xlsm spreadsheet for payroll calculations using custom VBA functions.",
        ):
            with self.subTest(prompt=prompt):
                self.assertTrue(is_workbook_creation_request(prompt))

        self.assertTrue(is_vba_workbook_request(
            "Use VBA to calculate total sales, highlight high-value transactions, and build a summary sheet."
        ))
        self.assertTrue(is_workbook_creation_request(
            "Also add an Audit_Log sheet and a Reset button to the workbook.",
            [{"role": "assistant", "content": "Created HR_System.xlsm. Select Download Excel below."}],
        ))

        for non_creation in (
            "Explain GMP",
            "Explain aggregates",
            "What is 2 + 2?",
            "How many records?",
            "Calculate total sales by region and save the results to Excel.",
            "Can you delete analysis history?",
            "Why does SELECT * FROM orders WHERE id = 1 fail?",
            "What is the difference between XLOOKUP and VLOOKUP?",
        ):
            with self.subTest(non_creation=non_creation):
                self.assertFalse(is_workbook_creation_request(non_creation))
                self.assertFalse(is_vba_workbook_request(non_creation))

    def test_ovba_roundtrip_handles_repetitive_and_large_vba_modules(self):
        sample = (
            'Attribute VB_Name = "EmployeeManager"\r\nOption Explicit\r\n'
            + "\r\n".join(
                f'Public Sub Action_{i}()\r\n    MsgBox "Record {i} processed"\r\nEnd Sub'
                for i in range(120)
            )
        ).encode("cp1252")
        compressed = ovba_compress(sample)
        self.assertEqual(ovba_decompress(compressed), sample)

    def test_xlsx_builder_creates_synthetic_rows_formulas_validations_highlights_and_blocks_dde(self):
        spec = {
            "filename": "Retail_Report.xlsx",
            "sheets": [
                {
                    "name": "Summary",
                    "columns": ["Region", "Revenue"],
                    "rows": [["North", 45000], ["South", 31000], ["West", 52000]],
                    "column_formats": {"Revenue": "$#,##0.00"},
                    "chart": {"type": "bar", "title": "Revenue by Region", "category_col": 1, "value_col": 2, "anchor": "D2"},
                },
                {
                    "name": "Orders",
                    "columns": [],
                    "rows": [["ORD-0000", "Initial", 100, "High", "=CMD|'/C calc'!A0"]],
                    "row_generator": {
                        "count": 105,
                        "seed": 42,
                        "schema": [
                            {"name": "Order_ID", "type": "id", "prefix": "ORD-", "start": 1001},
                            {"name": "Customer", "type": "person_name"},
                            {"name": "Amount", "type": "money", "min": 25, "max": 500},
                            {"name": "Flag", "type": "choice", "values": ["High", "Normal", "Low"]},
                            {"name": "Tax", "type": "formula", "template": "=ROUND(C{row}*0.13, 2)"},
                        ],
                    },
                    "validations": [{"column": "Flag", "values": ["High", "Normal", "Low"]}],
                    "highlight_rules": [{"column": "Flag", "equals": "High", "color": "C6EFCE"}],
                },
            ],
        }
        blob, filename, macro_enabled, preview = build_workbook_bytes(spec)
        self.assertEqual(filename, "Retail_Report.xlsx")
        self.assertFalse(macro_enabled)
        self.assertIsNotNone(preview)
        check = verify_generated_workbook(blob, False, 2)
        self.assertEqual(check["confidence"], 100)

        wb = load_workbook(io.BytesIO(blob), data_only=False)
        try:
            self.assertEqual(wb.sheetnames, ["Summary", "Orders"])
            self.assertEqual(len(wb["Summary"]._charts), 1)
            self.assertEqual(wb["Orders"].max_row, 107)  # 1 header + 1 explicit + 105 synthetic
            # DDE injection was neutralized into a literal string starting with apostrophe
            self.assertTrue(str(wb["Orders"]["E2"].value).startswith("'="))
            # Legitimate Excel formula was preserved
            self.assertEqual(wb["Orders"]["E3"].value, "=ROUND(C3*0.13, 2)")
        finally:
            wb.close()

    def test_xlsm_builder_embeds_valid_cfb_vba_project_and_clickable_buttons(self):
        spec = {
            "filename": "HR_Employee_System",
            "sheets": [
                {
                    "name": "HR_Dashboard",
                    "columns": ["Metric", "Value"],
                    "rows": [
                        ["Total Employees", "=COUNTA(Employee_Database!A2:A500)"],
                        ["Avg Salary", "=AVERAGE(Employee_Database!C2:C500)"],
                    ],
                    "buttons": [
                        {"caption": "Open Employee Form", "macro": "OpenEmployeeForm", "col": 4, "row": 1, "color": "1F3A5F"},
                    ],
                },
                {
                    "name": "Employee_Database",
                    "row_generator": {
                        "count": 100,
                        "seed": 7,
                        "schema": [
                            {"name": "Emp_ID", "type": "id", "prefix": "EMP-", "start": 2001},
                            {"name": "Full_Name", "type": "person_name"},
                            {"name": "Salary", "type": "money", "min": 50000, "max": 140000},
                        ],
                    },
                },
            ],
            "vba_modules": [
                {
                    "name": "EmployeeManager",
                    "code": "Public Sub OpenEmployeeForm()\n    MsgBox \"Employee Manager Ready\"\nEnd Sub",
                }
            ],
        }
        blob, filename, macro_enabled, _ = build_workbook_bytes(spec)
        self.assertEqual(filename, "HR_Employee_System.xlsm")
        self.assertTrue(macro_enabled)
        check = verify_generated_workbook(blob, True, 2)
        self.assertEqual(check["passed"], 3)

        with ZipFile(io.BytesIO(blob)) as zf:
            ct = zf.read("[Content_Types].xml").decode("utf-8")
            self.assertIn("application/vnd.ms-excel.sheet.macroEnabled.main+xml", ct)
            self.assertIn("application/vnd.ms-office.vbaProject", ct)
            dxml = zf.read("xl/drawings/drawing1.xml").decode("utf-8")
            ET.fromstring(dxml)
            self.assertIn('macro="[0]!OpenEmployeeForm"', dxml)
            vba = zf.read("xl/vbaProject.bin")

        # Verify MS-CFB signature and decompress embedded EmployeeManager module
        self.assertEqual(vba[:8], b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1")
        num_fat, first_dir, _, mini_cutoff, first_minifat, _ = struct.unpack_from("<6I", vba, 44)
        difat = struct.unpack_from("<109I", vba, 76)
        fat = []
        for sec in difat[:num_fat]:
            fat.extend(struct.unpack_from("<128I", vba, (sec + 1) * 512))

        def read_chain(start):
            out = bytearray()
            cur = start
            while cur not in (0xFFFFFFFE, 0xFFFFFFFF):
                out.extend(vba[(cur + 1) * 512:(cur + 2) * 512])
                cur = fat[cur]
            return bytes(out)

        dir_bytes = read_chain(first_dir)
        mf = list(struct.unpack(f"<{len(read_chain(first_minifat)) // 4}I", read_chain(first_minifat)))
        mini_stream = read_chain(struct.unpack_from("<I", dir_bytes, 116)[0])
        streams = {}
        for pos in range(0, len(dir_bytes), 128):
            ent = dir_bytes[pos:pos + 128]
            nl = struct.unpack_from("<H", ent, 64)[0]
            ot = ent[66]
            if ot == 2 and nl:
                nm = ent[:nl - 2].decode("utf-16le")
                st, sz = struct.unpack_from("<2I", ent, 116)
                if sz < mini_cutoff:
                    buf = bytearray()
                    c = st
                    while c not in (0xFFFFFFFE, 0xFFFFFFFF):
                        buf.extend(mini_stream[c * 64:(c + 1) * 64])
                        c = mf[c]
                    streams[nm] = bytes(buf[:sz])
                else:
                    streams[nm] = read_chain(st)[:sz]

        self.assertIn("EmployeeManager", streams)
        code = ovba_decompress(streams["EmployeeManager"]).decode("cp1252")
        self.assertIn('Attribute VB_Name = "EmployeeManager"', code)
        self.assertIn("Public Sub OpenEmployeeForm()", code)
        wb_code = ovba_decompress(streams["ThisWorkbook"]).decode("cp1252")
        self.assertIn("OpenEmployeeForm", wb_code)

    def test_chat_routes_generate_and_serve_xlsm_in_general_and_excel_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            key_patch = patch.object(
                jwt.PyJWKClient, "get_signing_key_from_jwt",
                return_value=SimpleNamespace(key=self.key.public_key()),
            )
            cfg_app = patch("app.read_config", return_value={})
            cfg_sql = patch("sql_assistant.read_config", return_value={})
            with key_patch, cfg_app, cfg_sql:
                app = create_app({
                    "TESTING": True,
                    "PRIVATE_APP": True,
                    "PRIVATE_TENANT_ID": TENANT,
                    "PRIVATE_CLIENT_ID": CLIENT,
                    "PRIVATE_OWNER_ID": OWNER,
                    "STORE_PATH": folder / "private.sqlite3",
                    "LOG_DIR": folder / "logs",
                })
                client = app.test_client()
                import time
                now = int(time.time())
                tok = jwt.encode({
                    "iss": f"https://login.microsoftonline.com/{TENANT}/v2.0",
                    "aud": CLIENT, "tid": TENANT, "oid": OWNER, "sub": "owner",
                    "iat": now, "nbf": now, "exp": now + 3600,
                }, self.key, algorithm="RS256")
                headers = {"X-MS-TOKEN-AAD-ID-TOKEN": tok}
                client.get("/", headers=headers)
                with client.session_transaction() as session:
                    headers["X-CSRF-Token"] = session["csrf"]

                mock_spec = {
                    "filename": "Employee_Manager_Project7.xlsm",
                    "title": "Employee Management System",
                    "summary": "Built the interactive HR employee management workbook with 100 records, dashboard button, and VBA form.",
                    "findings": ["Created HR_Dashboard and Employee_Database with 100 employee rows."],
                    "actions": ["Download Employee_Manager_Project7.xlsm and enable macros in Excel."],
                    "sheets": [
                        {
                            "name": "HR_Dashboard",
                            "columns": ["Department", "Headcount"],
                            "rows": [["Engineering", 40], ["Sales", 60]],
                            "buttons": [{"caption": "Open Form", "macro": "OpenEmployeeForm", "col": 3, "row": 1}],
                        },
                        {
                            "name": "Employee_Database",
                            "row_generator": {
                                "count": 100,
                                "seed": 11,
                                "schema": [
                                    {"name": "Emp_ID", "type": "id", "prefix": "EMP-", "start": 1001},
                                    {"name": "LastName", "type": "last_name"},
                                ],
                            },
                        },
                    ],
                    "vba_modules": [
                        {"name": "HRFormModule", "code": "Public Sub OpenEmployeeForm()\n    MsgBox \"Form\"\nEnd Sub"}
                    ],
                }

                with patch("app.Settings.from_env", return_value=AI_SETTINGS), \
                        patch.object(GeneralAssistant, "complete", return_value=mock_spec):
                    res = client.post(
                        "/api/chat",
                        json={
                            "question": "Create an interactive employee management system in Excel using VBA UserForms with Add, Search, Update, Delete and a dashboard button.",
                            "allow_external_ai": True,
                        },
                        headers=headers,
                    )
                self.assertEqual(res.status_code, 200, res.json)
                report_id = res.json["message"]["report_id"]
                meta = client.get(f"/api/reports/{report_id}", headers=headers).json["document"]
                self.assertTrue(meta["excel"])
                self.assertTrue(meta["excel_generated"])
                self.assertTrue(meta["excel_macro_enabled"])
                self.assertEqual(meta["excel_filename"], "Employee_Manager_Project7.xlsm")

                dl = client.get(f"/api/reports/{report_id}/xlsx", headers=headers)
                self.assertEqual(dl.status_code, 200)
                self.assertEqual(dl.mimetype, "application/vnd.ms-excel.sheet.macroEnabled.12")
                self.assertIn("Employee_Manager_Project7.xlsm", dl.headers.get("Content-Disposition", ""))
                loaded = load_workbook(io.BytesIO(dl.data), keep_vba=True)
                try:
                    self.assertEqual(loaded.sheetnames, ["HR_Dashboard", "Employee_Database"])
                    self.assertEqual(loaded["Employee_Database"].max_row, 101)
                    self.assertIsNotNone(loaded.vba_archive)
                finally:
                    if loaded.vba_archive is not None:
                        loaded.vba_archive.close()
                    loaded.close()

                # Uploaded Excel worksheet + VBA macro generation seeds user rows while redacting credentials
                src_wb = Workbook()
                ws = src_wb.active
                ws.title = "Sales"
                ws.append(["Region", "Amount", "api_key"])
                ws.append(["North", 120, "secret-token-value"])
                ws.append(["South", 80, "secret-token-value"])
                buf = io.BytesIO()
                src_wb.save(buf)
                src_wb.close()

                up = client.post(
                    "/api/uploads",
                    data={"file": (io.BytesIO(buf.getvalue()), "Sales.xlsx")},
                    headers=headers,
                )
                up.request.input_stream.close()
                self.assertEqual(up.status_code, 201, up.json)
                src_id = up.json["sources"][0]["id"]
                client.post("/api/new", json={"source": src_id}, headers=headers)

                seeded_spec = {
                    "filename": "Sales_VBA_Automation.xlsm",
                    "title": "Automated Sales Workbook",
                    "summary": "Created macro-enabled workbook from your Sales sheet.",
                    "findings": ["Embedded RunSalesMacro."],
                    "actions": ["Download Sales_VBA_Automation.xlsm."],
                    "sheets": [{"name": "Sales", "columns": [], "rows": []}],
                    "vba_modules": [{"name": "SalesMacro", "code": "Public Sub RunSalesMacro()\nEnd Sub"}],
                }
                with patch("app.Settings.from_env", return_value=AI_SETTINGS), \
                        patch("sql_assistant.SQLAssistant.complete", return_value=seeded_spec) as comp:
                    denied = client.post(
                        "/api/chat",
                        json={"question": "Use VBA to build a macro-enabled workbook highlighting top sales."},
                        headers=headers,
                    )
                    self.assertEqual(denied.status_code, 422)
                    comp.assert_not_called()

                    ok = client.post(
                        "/api/chat",
                        json={
                            "question": "Use VBA to build a macro-enabled workbook highlighting top sales.",
                            "allow_external_ai": True,
                        },
                        headers=headers,
                    )
                self.assertEqual(ok.status_code, 200, ok.json)
                sent_prompt = json.dumps(comp.call_args.args[0])
                self.assertNotIn("secret-token-value", sent_prompt)
                dl2 = client.get(f"/api/reports/{ok.json['message']['report_id']}/xlsx", headers=headers)
                self.assertEqual(dl2.status_code, 200)
                wb2 = load_workbook(io.BytesIO(dl2.data), keep_vba=True)
                try:
                    self.assertEqual(wb2["Sales"]["A2"].value, "North")
                    self.assertEqual(wb2["Sales"]["B2"].value, 120)
                    self.assertNotEqual(wb2["Sales"]["C2"].value, "secret-token-value")
                finally:
                    if wb2.vba_archive is not None:
                        wb2.vba_archive.close()
                    wb2.close()


if __name__ == "__main__":
    unittest.main()
