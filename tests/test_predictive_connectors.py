import json
import sqlite3
import unittest
from unittest.mock import patch

import pandas as pd

from predictive_connectors import (
    DataSourceError,
    DataSourceRegistry,
    DataSourceSpec,
    DatabaseAdapter,
    OptionalDependencyError,
    QueryConfigError,
    QuerySpec,
    _local_sql_frame,
    load_dataset,
    validate_select_query,
)


class SQLiteAdapter(DatabaseAdapter):
    dialect = "mysql"

    def connection(self, source, environ):
        connection = sqlite3.connect(":memory:")
        connection.execute("CREATE TABLE records (id INTEGER, amount REAL, api_key TEXT, note TEXT)")
        connection.executemany(
            "INSERT INTO records VALUES (?, ?, ?, ?)",
            [
                (1, 10.5, "secret-value", "short"),
                (2, 20.5, "another-secret", "x" * 10),
                (3, 30.5, "third-secret", "last"),
            ],
        )
        return connection


class ConnectorTests(unittest.TestCase):
    def make_registry(self, **limits):
        registry = DataSourceRegistry()
        registry.register_adapter("sqlite", SQLiteAdapter)
        registry.add_source(
            DataSourceSpec(
                name="sales",
                adapter="sqlite",
                options={"allowed_tables": ["records"]},
                max_rows=limits.get("max_rows", 20_000),
                max_cells=limits.get("max_cells", 1_000_000),
                max_cell_chars=limits.get("max_cell_chars", 2_000),
            )
        )
        return registry

    def test_registry_is_json_configurable_without_secret_values(self):
        raw = json.dumps(
            {
                "sources": {
                    "warehouse": {
                        "adapter": "postgresql",
                        "options": {"host": "db.example", "database": "analytics"},
                        "credential_env": {
                            "username": "WAREHOUSE_USER",
                            "password": "WAREHOUSE_PASSWORD",
                        },
                    }
                }
            }
        )
        registry = DataSourceRegistry.from_json(raw)
        source = registry.get_source("warehouse")
        self.assertEqual(registry.source_names(), ("warehouse",))
        self.assertEqual(source.environment_value("username", {"WAREHOUSE_USER": "analyst"}), "analyst")
        self.assertNotIn("analyst", repr(source))
        with self.assertRaisesRegex(DataSourceError, "WAREHOUSE_PASSWORD"):
            source.environment_value("password", {"WAREHOUSE_USER": "analyst"})

        with self.assertRaisesRegex(DataSourceError, "Do not persist secrets"):
            DataSourceSpec.from_mapping(
                "unsafe", {"adapter": "mysql", "options": {"host": "db", "password": "literal"}}
            )

    def test_select_only_validation_is_single_statement_and_bounded(self):
        sql = validate_select_query(
            "/* ignored */ SELECT id, amount FROM records ORDER BY id LIMIT 900",
            max_rows=25,
        )
        self.assertNotIn("/*", sql)
        self.assertIn("LIMIT 25", sql)
        rejected = (
            "DELETE FROM records",
            "SELECT * FROM records; SELECT 2",
            "WITH changed AS (DELETE FROM records RETURNING id) SELECT * FROM changed",
            "SELECT SLEEP(2)",
            "SELECT * FROM records FOR UPDATE",
            "SELECT * FROM records WHERE id = %s",
        )
        for query in rejected:
            with self.subTest(query=query):
                with self.assertRaises(QueryConfigError):
                    validate_select_query(query)

    def test_load_returns_dataframe_respects_all_bounds_and_masks_secrets(self):
        result = load_dataset(
            self.make_registry(max_rows=2, max_cells=8, max_cell_chars=4),
            {
                "datasource": "sales",
                "sql": "SELECT id, amount, api_key, note FROM records ORDER BY id",
                "max_rows": 20_000,
            },
        )
        self.assertEqual(type(result.frame).__module__.split(".")[0], "pandas")
        self.assertEqual(result.frame.columns.tolist(), ["id", "amount", "api_key", "note"])
        self.assertEqual(result.rows, 2)
        self.assertEqual(result.cells, 8)
        self.assertTrue(result.truncated)
        self.assertEqual(result.redacted_columns, ("api_key",))
        self.assertGreaterEqual(result.redacted_cells, 2)
        self.assertTrue(result.frame["api_key"].eq("[private]").all())
        self.assertEqual(result.frame.loc[1, "note"], "xxxx")

    def test_query_limits_cannot_weaken_source_limits_and_tables_are_scoped(self):
        registry = self.make_registry(max_rows=1)
        result = registry.load(
            {"datasource": "sales", "sql": "SELECT * FROM records", "max_rows": 10}
        )
        self.assertEqual(result.rows, 1)
        self.assertTrue(result.truncated)
        with self.assertRaisesRegex(QueryConfigError, "not allowed"):
            registry.load({"datasource": "sales", "sql": "SELECT * FROM other_table"})

    def test_extensions_register_factories_and_optional_dependencies_are_clear(self):
        registry = DataSourceRegistry()

        class MemoryAdapter(SQLiteAdapter):
            pass

        registry.register_adapter("memory", MemoryAdapter)
        registry.add_source(DataSourceSpec("data", "memory"))
        self.assertEqual(registry.load({"datasource": "data", "sql": "SELECT id FROM records"}).rows, 3)

        sql_server = DataSourceRegistry.from_config(
            {"missing": {"adapter": "sqlserver", "options": {"host": "db", "database": "analytics"},
                         "credential_env": {"username": "DB_USER", "password": "DB_PASSWORD"}}}
        )
        with patch.dict("sys.modules", {"pyodbc": None}):
            with self.assertRaises(OptionalDependencyError) as caught:
                sql_server.load(
                    {"datasource": "missing", "sql": "SELECT 1"},
                    environ={"DB_USER": "reader", "DB_PASSWORD": "value"},
                )
        self.assertIn("pyodbc", str(caught.exception))
        self.assertNotIn("DB_PASSWORD=value", str(caught.exception))

    def test_local_file_queries_run_before_output_row_limits(self):
        source = DataSourceSpec(
            "file", "sharepoint", options={"site_id": "site", "drive_id": "drive",
                                           "file_path": "data.csv", "table_name": "records"}
        )
        frame = pd.DataFrame({"id": range(1, 26), "amount": range(25)})
        result = _local_sql_frame(
            frame, "SELECT id, amount FROM records WHERE id=25",
            source, QuerySpec("file", "SELECT id, amount FROM records WHERE id=25", max_rows=5),
        )
        self.assertEqual(result.frame["id"].tolist(), [25])
        self.assertFalse(result.truncated)


if __name__ == "__main__":
    unittest.main()
