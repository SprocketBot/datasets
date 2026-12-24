import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, call, patch

import pandas as pd
from botocore.exceptions import ClientError


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sql2datasets/src"))
from sql2datasets import sql2csv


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
