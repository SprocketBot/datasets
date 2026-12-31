import importlib.util
import os
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import ANY, MagicMock, Mock, call, patch

import pandas as pd
from botocore.exceptions import ClientError


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sql2datasets/src"))
from sql2datasets import sql2csv


class SqlConnectionTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.query = Path(self.temp.name) / "query.sql"
        self.query.write_text("SELECT 1")
        self.credentials = {
            "host": "localhost", "port": "5432", "user": "test",
            "password": "test", "database": "test",
        }
        self.connection = Mock()
        self.connect = patch.object(sql2csv.psycopg2, "connect", return_value=self.connection)
        self.connect_mock = self.connect.start()
        self.addCleanup(self.connect.stop)
        self.reader = patch.object(sql2csv.pd, "read_sql_query")
        self.read_sql = self.reader.start()
        self.addCleanup(self.reader.stop)

    def test_connection_closed_on_success(self):
        result = self.run_query()
        self.assertIs(result, self.read_sql.return_value)
        self.connection.close.assert_called_once_with()

    def test_connection_closed_on_query_failure(self):
        error = pd.errors.DatabaseError("query failed")
        self.read_sql.side_effect = error
        with self.assertRaises(pd.errors.DatabaseError) as caught:
            self.run_query()
        self.assertIs(caught.exception, error)
        self.connection.close.assert_called_once_with()

    def test_connection_closed_on_file_failure(self):
        self.query.unlink()
        with self.assertRaises(FileNotFoundError):
            self.run_query()
        self.read_sql.assert_not_called()
        self.connection.close.assert_called_once_with()

    def test_connection_failure_propagates(self):
        error = sql2csv.psycopg2.OperationalError("connection failed")
        self.connect_mock.side_effect = error
        with self.assertRaises(sql2csv.psycopg2.OperationalError) as caught:
            self.run_query()
        self.assertIs(caught.exception, error)
        self.read_sql.assert_not_called()
        self.connection.close.assert_not_called()

    def run_query(self):
        return sql2csv.run_sql_script(str(self.query), self.credentials)


class PrefectConnectionTests(unittest.TestCase):
    def setUp(self):
        psycopg = types.ModuleType("psycopg")
        psycopg.connect = Mock()
        psycopg.conninfo = types.SimpleNamespace(make_conninfo=Mock(return_value="conninfo"))
        rows = types.ModuleType("psycopg.rows")
        rows.dict_row = object()
        system = types.ModuleType("prefect.blocks.system")
        system.Secret = Mock()
        modules = {
            "prefect": types.ModuleType("prefect"),
            "prefect.blocks": types.ModuleType("prefect.blocks"),
            "prefect.blocks.system": system,
            "psycopg": psycopg,
            "psycopg.rows": rows,
        }
        spec = importlib.util.spec_from_file_location("test_run_pg", ROOT / "src/utils/run_pg.py")
        self.module = importlib.util.module_from_spec(spec)
        with patch.dict(sys.modules, modules):
            spec.loader.exec_module(self.module)

        self.connection = MagicMock()
        self.cursor = MagicMock()
        psycopg.connect.return_value = self.connection
        self.connection.__enter__.return_value = self.connection
        self.connection.cursor.return_value = self.cursor
        self.cursor.__enter__.return_value = self.cursor
        self.cursor.fetchall.return_value = [{"value": 1}]

    def test_connection_and_cursor_exit_on_success(self):
        self.assertEqual(self.module.run_pg("SELECT 1"), [{"value": 1}])
        self.connection.__exit__.assert_called_once_with(None, None, None)
        self.cursor.__exit__.assert_called_once_with(None, None, None)

    def test_connection_and_cursor_exit_on_query_failure(self):
        for operation in ("execute", "fetchall"):
            with self.subTest(operation=operation):
                self.connection.reset_mock()
                self.cursor.reset_mock()
                error = RuntimeError(f"{operation} failed")
                getattr(self.cursor, operation).side_effect = error
                try:
                    with self.assertRaises(RuntimeError) as caught:
                        self.module.run_pg("SELECT 1")
                    self.assertIs(caught.exception, error)
                    self.connection.__exit__.assert_called_once_with(RuntimeError, error, ANY)
                    self.cursor.__exit__.assert_called_once_with(RuntimeError, error, ANY)
                finally:
                    getattr(self.cursor, operation).side_effect = None

    def test_connection_exits_on_cursor_failure(self):
        error = RuntimeError("cursor failed")
        self.connection.cursor.side_effect = error
        with self.assertRaises(RuntimeError) as caught:
            self.module.run_pg("SELECT 1")
        self.assertIs(caught.exception, error)
        self.connection.__exit__.assert_called_once_with(RuntimeError, error, ANY)
        self.cursor.__exit__.assert_not_called()

    def test_connection_failure_propagates(self):
        error = RuntimeError("connection failed")
        self.module.psycopg.connect.side_effect = error
        with self.assertRaises(RuntimeError) as caught:
            self.module.run_pg("SELECT 1")
        self.assertIs(caught.exception, error)
        self.connection.__enter__.assert_not_called()


class SpacesUploadTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.env = patch.dict(os.environ, {
            "S3_BUCKET_NAME": "test-bucket",
            "DO_REGION_NAME": "test-region",
            "DO_ENDPOINT_URL": "https://example.test",
            "DO_ACCESS_KEY_ID": "test-key",
            "DO_SECRET_ACCESS_KEY": "test-secret",
        })
        self.env.start()
        self.addCleanup(self.env.stop)
        self.factory = patch.object(sql2csv.boto3, "client", return_value=self.client)
        self.create_client = self.factory.start()
        self.addCleanup(self.factory.stop)

    def test_multiple_uploads_share_one_configured_client(self):
        uploader = sql2csv.SpacesUploader()
        self.create_client.assert_not_called()
        uploader.upload("one.csv", "/tmp/one.csv")
        uploader.upload("two.parquet", "/tmp/two.parquet")
        self.create_client.assert_called_once()
        self.client.head_bucket.assert_called_once_with(Bucket="test-bucket")
        self.client.put_public_access_block.assert_called_once_with(
            Bucket="test-bucket", PublicAccessBlockConfiguration={
                "BlockPublicAcls": False, "IgnorePublicAcls": False,
                "BlockPublicPolicy": False, "RestrictPublicBuckets": False,
            },
        )
        self.client.put_bucket_ownership_controls.assert_called_once_with(
            Bucket="test-bucket", OwnershipControls={"Rules": [{"ObjectOwnership": "ObjectWriter"}]}
        )
        self.client.put_bucket_acl.assert_called_once_with(Bucket="test-bucket", ACL="public-read")
        self.client.create_bucket.assert_not_called()
        self.assertEqual(self.client.upload_file.call_args_list, [
            call("/tmp/one.csv", "test-bucket", "one.csv", ExtraArgs={"ACL": "public-read"}),
            call("/tmp/two.parquet", "test-bucket", "two.parquet", ExtraArgs={"ACL": "public-read"}),
        ])

    def test_missing_bucket_created_once(self):
        self.client.head_bucket.side_effect = ClientError(
            {"Error": {"Code": "404", "Message": "Not found"}}, "HeadBucket"
        )
        uploader = sql2csv.SpacesUploader()
        uploader.upload("one.csv", "/tmp/one.csv")
        uploader.upload("two.csv", "/tmp/two.csv")
        self.client.create_bucket.assert_called_once_with(Bucket="test-bucket")
        self.client.head_bucket.assert_called_once()

    def test_setup_errors_propagate_and_do_not_cache_partial_initialization(self):
        for operation in ("head_bucket", "put_bucket_acl"):
            with self.subTest(operation=operation):
                self.client.reset_mock()
                self.create_client.reset_mock()
                method = getattr(self.client, operation)
                error = ClientError({"Error": {"Code": "403", "Message": "Denied"}}, operation)
                method.side_effect = [error, None]
                uploader = sql2csv.SpacesUploader()
                with self.assertRaises(ClientError):
                    uploader.upload("one.csv", "/tmp/one.csv")
                self.client.upload_file.assert_not_called()
                uploader.upload("two.csv", "/tmp/two.csv")
                self.assertEqual(self.create_client.call_count, 2)
                self.client.upload_file.assert_called_once()
                method.side_effect = None

    def test_upload_error_propagates(self):
        self.client.upload_file.side_effect = OSError("upload failed")
        with self.assertRaisesRegex(OSError, "upload failed"):
            sql2csv.SpacesUploader().upload("one.csv", "/tmp/one.csv")

    def test_generation_reuses_uploader_across_queries_and_index(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            sql = root / "queries"
            sql.mkdir()
            (sql / "one.sql").write_text("SELECT 1")
            (sql / "two.sql").write_text("SELECT 2")
            args = ["sql2csv", "--input-sql-dir", str(sql), "--output-dir", str(root / "output")]
            with patch.object(sys, "argv", args), \
                 patch.object(sql2csv, "run_sql_script", return_value=pd.DataFrame({"n": [1]})), \
                 patch.object(sql2csv, "generate_html_index", return_value="index"), \
                 patch.object(sql2csv, "generate_static_site"):
                sql2csv.main()
        self.create_client.assert_called_once()
        self.client.head_bucket.assert_called_once()
        self.assertEqual(self.client.upload_file.call_count, 7)
        names = {item.args[2] for item in self.client.upload_file.call_args_list}
        self.assertEqual(names, {
            "one.csv", "one.json", "one.parquet",
            "two.csv", "two.json", "two.parquet", "index.html",
        })


if __name__ == "__main__":
    unittest.main()
