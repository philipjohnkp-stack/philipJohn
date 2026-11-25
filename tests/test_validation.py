import unittest

from sql_assistant import QueryResult
from analysis_reports import profile_data
from validation import not_applicable, untraceable_numbers, validate_result


def result(columns, rows, **extra):
    return QueryResult(columns, rows, extra.pop("truncated", False), **extra)


def check(question, query_result, summary, findings=()):
    profile = profile_data(query_result)
    report = validate_result(question, query_result, profile, {"summary": summary, "findings": list(findings)})
    return {test["key"]: test for test in report["tests"]}, report


class ValidationTests(unittest.TestCase):
    def test_clean_aggregate_passes_with_high_confidence(self):
        data = result(["region", "total"], [["North", 1250.5], ["South", 980]], sql="SELECT 1", elapsed_ms=12)
        tests, report = check("Total sales by region", data, "North leads with 1,250.5, ahead of South at 980.")
        self.assertTrue(all(test["status"] == "pass" for test in tests.values()), tests)
        self.assertEqual((report["confidence"], report["label"]), (100, "High"))
        self.assertEqual(report["passed"], report["total"])

    def test_untraceable_summary_numbers_are_flagged_and_lower_confidence(self):
        data = result(["region", "total"], [["North", 1250], ["South", 980]])
        tests, report = check("Total by region", data, "North has 1,250 and the company total is 99,999.")
        self.assertEqual(tests["summary"]["status"], "warn")
        self.assertIn("99,999", tests["summary"]["detail"])
        self.assertNotIn("1,250", tests["summary"]["detail"])
        self.assertLess(report["confidence"], 85)

    def test_rounded_scaled_and_statistic_values_are_traceable(self):
        data = result(["month", "revenue"], [["2024-01", 1_200_000], ["2024-02", 1_400_000], ["2024-03", 1_600_000]])
        missing = untraceable_numbers(
            ["Revenue grew from 1.2 million in 2024 to 1,600,000; the average was 1,400,000 (up 33%)."],
            data, profile_data(data), "Revenue trend",
        )
        self.assertEqual(missing, [])

    def test_nulls_duplicates_truncation_and_outliers_are_reported(self):
        rows = [["A", 10], ["A", 10], ["B", None]] + [[f"R{i}", 10 + i % 3] for i in range(10)] + [["Z", 900]]
        data = result(["name", "amount"], rows, truncated=True, redacted_cells=2, elapsed_ms=5000)
        tests, report = check("List amounts", data, "Amounts listed.")
        for key in ("completeness", "nulls", "duplicates", "outliers", "performance"):
            self.assertEqual(tests[key]["status"], "warn", key)
            self.assertTrue(tests[key]["recommendation"])
        self.assertIn("amount: 1", tests["nulls"]["detail"])
        self.assertIn("1 returned row", tests["duplicates"]["detail"])
        self.assertEqual(tests["privacy"]["status"], "info")
        self.assertEqual(report["label"], "Medium")

    def test_empty_result_and_broken_schema(self):
        tests, _ = check("Find orders", result(["id"], []), "No matching records were found.")
        self.assertEqual(tests["completeness"]["status"], "warn")
        tests, report = check("Bad", result(["a", "a"], [[1, 2]]), "Done.")
        self.assertEqual(tests["schema"]["status"], "fail")
        self.assertLessEqual(report["confidence"], 70)

    def test_worksheet_safety_wording_and_not_applicable(self):
        data = result(["Count"], [[4]])
        profile = profile_data(data)
        report = validate_result("How many", data, profile, {"summary": "Count: 4."}, source_kind="worksheet")
        self.assertIn("worksheet", report["tests"][0]["detail"])
        empty = not_applicable("General help.")
        self.assertIsNone(empty["confidence"])
        self.assertEqual(empty["tests"][0]["status"], "info")


if __name__ == "__main__":
    unittest.main()
