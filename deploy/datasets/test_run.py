import importlib.util
import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError


spec = importlib.util.spec_from_file_location("dataset_runner", Path(__file__).with_name("run.py"))
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)


class DatasetRunnerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.secrets = root / "secrets"
        self.secrets.mkdir()
        (self.secrets / "github-token").write_text("token")
        (self.secrets / "pgpass").write_text("host:5432:database:user:password")
        self.state = root / "state"
        self.state.mkdir()
        self.client = Mock()
        self.patches = [
            patch.object(runner, "SECRETS", self.secrets),
            patch.object(runner, "STATE", self.state),
            patch.object(runner, "spaces", return_value=(self.client, "bucket")),
            patch.dict(os.environ, {"DATASETS_PUBLISH": "1"}, clear=False),
        ]
        for item in self.patches:
            item.start()
            self.addCleanup(item.stop)

    @staticmethod
    def generate(command, check):
        output = Path(command[command.index("--output-dir") + 1])
        (output / "site").mkdir()
        (output / "site" / "index.html").write_text("site")
        (output / "players.parquet").write_bytes(b"parquet")

    def test_manifest_contains_generated_parquet_hashes(self):
        output = Path(self.temp.name) / "output"
        site = output / "site"
        site.mkdir(parents=True)
        (output / "subdir").mkdir()
        (output / "subdir" / "players.parquet").write_bytes(b"data")
        runner.write_freshness_manifest(output, site)
        self.assertEqual(json.loads((site / runner.FRESHNESS_MANIFEST).read_text()), {
            "version": 1, "files": {"players.parquet": hashlib.sha256(b"data").hexdigest()}
        })
        (output / "players.parquet").write_bytes(b"duplicate")
        with self.assertRaisesRegex(ValueError, "Duplicate dataset output"):
            runner.write_freshness_manifest(output, site)

    def test_success_waits_for_publication_and_cleans_up(self):
        manifest = {}

        def capture_archive(path, bucket, key):
            with tarfile.open(path, "r:gz") as archive:
                manifest.update(json.load(archive.extractfile("site/.dataset-freshness.json")))

        self.client.upload_file.side_effect = capture_archive
        with patch.object(runner.subprocess, "run", side_effect=self.generate), \
             patch.object(runner, "github_request", side_effect=[
                 {"workflow_run_id": 42, "html_url": "https://example.test/run"},
                 {"status": "in_progress"},
                 {"status": "completed", "conclusion": "success"},
             ]) as github, patch.object(runner.time, "sleep"):
            runner.run()
        self.assertEqual(github.call_count, 3)
        self.client.upload_file.assert_called_once()
        self.client.delete_object.assert_called_once()
        self.assertFalse((self.state / "pending.json").exists())
        self.assertEqual(manifest, {
            "version": 1, "files": {"players.parquet": hashlib.sha256(b"parquet").hexdigest()}
        })

    def test_failed_publication_blocks_next_run(self):
        with patch.object(runner.subprocess, "run", side_effect=self.generate), \
             patch.object(runner, "github_request", side_effect=[
                 {"workflow_run_id": 42, "html_url": "https://example.test/run"},
                 {"status": "completed", "conclusion": "failure"},
             ]):
            with self.assertRaisesRegex(RuntimeError, "Publication failed"):
                runner.run()
        pending = json.loads((self.state / "pending.json").read_text())
        self.assertEqual(pending["run_id"], 42)
        self.client.delete_object.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "Unresolved publication"):
            runner.run()

    def test_status_check_recovers_from_transient_errors(self):
        errors = [
            HTTPError("https://example.test", code, "test error", {}, None)
            for code in (404, 429, 500, 502, 503, 504)
        ] + [URLError("connection failed"), TimeoutError("timed out"),
             ConnectionResetError("connection reset")]
        for error in errors:
            with self.subTest(error=error):
                with patch.object(runner.subprocess, "run", side_effect=self.generate), \
                     patch.object(runner, "github_request", side_effect=[
                         {"workflow_run_id": 42, "html_url": "https://example.test/run"},
                         error,
                         {"status": "completed", "conclusion": "success"},
                     ]) as github, patch.object(runner.time, "sleep") as sleep:
                    runner.run()
                self.assertEqual(github.call_count, 3)
                for call in github.call_args_list[1:]:
                    self.assertEqual(call.args, ("token", "/actions/runs/42"))
                    self.assertEqual(call.kwargs, {"timeout": 30})
                sleep.assert_called_once_with(30)
                self.assertFalse((self.state / "pending.json").exists())

    def test_status_check_exhaustion_preserves_pending_marker(self):
        error = HTTPError("https://example.test", 404, "Not Found", {}, None)
        with patch.object(runner.subprocess, "run", side_effect=self.generate), \
             patch.object(runner, "github_request", side_effect=[
                 {"workflow_run_id": 42, "html_url": "https://example.test/run"},
                 *([error] * 5),
             ]) as github, patch.object(runner.time, "sleep") as sleep:
            with self.assertRaisesRegex(RuntimeError, "after 5 attempts"):
                runner.run()
        self.assertEqual(github.call_count, 6)
        self.assertEqual(sleep.call_count, 4)
        self.assertEqual(json.loads((self.state / "pending.json").read_text())["run_id"], 42)
        self.client.delete_object.assert_not_called()

    def test_status_check_does_not_retry_authentication_errors(self):
        for code in (401, 403):
            with self.subTest(code=code):
                error = HTTPError("https://example.test", code, "Forbidden", {}, None)
                with patch.object(runner, "github_request", side_effect=error) as github, \
                     patch.object(runner.time, "sleep") as sleep:
                    with self.assertRaises(HTTPError):
                        runner.github_run_status("token", 42, runner.time.monotonic() + 2700)
                github.assert_called_once()
                sleep.assert_not_called()

    def test_status_check_honors_retry_after(self):
        now = datetime(2026, 12, 9, tzinfo=timezone.utc)
        cases = [
            ("90", 90),
            ("0", 0),
            (format_datetime(datetime(2026, 12, 9, 0, 2, tzinfo=timezone.utc)), 120),
            (format_datetime(datetime(2026, 12, 8, tzinfo=timezone.utc)), 0),
            ("invalid", 30),
        ]
        for header, expected_delay in cases:
            with self.subTest(header=header):
                error = HTTPError("https://example.test", 429, "Too Many Requests",
                                  {"Retry-After": header}, None)
                status = {"status": "completed", "conclusion": "success"}
                with patch.object(runner, "github_request", side_effect=[error, status]), \
                     patch.object(runner.time, "monotonic", return_value=0), \
                     patch.object(runner.time, "sleep") as sleep, \
                     patch.object(runner, "datetime") as clock:
                    clock.now.return_value = now
                    self.assertEqual(runner.github_run_status("token", 42, 2700), status)
                sleep.assert_called_once_with(expected_delay)

    def test_publication_timeout_preserves_recovery_state(self):
        for response in (
            {"status": "in_progress"},
            HTTPError("https://example.test", 429, "Too Many Requests",
                      {"Retry-After": "7200"}, None),
        ):
            with self.subTest(response=response):
                with patch.object(runner.subprocess, "run", side_effect=self.generate), \
                     patch.object(runner, "github_request") as github, \
                     patch.object(runner.time, "monotonic", return_value=0) as clock, \
                     patch.object(runner.time, "sleep") as sleep:
                    def advance(seconds):
                        clock.return_value += seconds

                    sleep.side_effect = advance
                    github.side_effect = [
                        {"workflow_run_id": 42, "html_url": "https://example.test/run"},
                        *([response] * 90),
                    ]
                    with self.assertRaisesRegex(TimeoutError, "timed out after 45 minutes"):
                        runner.run()
                    self.assertEqual(clock.return_value, 2700)
                    self.assertEqual(sum(call.args[0] for call in sleep.call_args_list), 2700)
                self.assertEqual(json.loads((self.state / "pending.json").read_text())["run_id"], 42)
                self.client.delete_object.assert_not_called()
                (self.state / "pending.json").unlink()

    def test_status_request_timeout_is_limited_by_deadline(self):
        with patch.object(runner.time, "monotonic", return_value=2695), \
             patch.object(runner, "github_request", return_value={"status": "in_progress"}) as github:
            runner.github_run_status("token", 42, 2700)
        github.assert_called_once_with("token", "/actions/runs/42", timeout=5)

    def test_isolated_run_does_not_dispatch(self):
        with patch.dict(os.environ, {"DATASETS_PUBLISH": "0"}), \
             patch.object(runner.subprocess, "run", side_effect=self.generate), \
             patch.object(runner, "github_request") as github:
            runner.run()
        github.assert_not_called()
        self.client.upload_file.assert_not_called()

    def test_dispatch_error_preserves_pending_marker(self):
        with patch.object(runner.subprocess, "run", side_effect=self.generate), \
             patch.object(runner, "github_request", side_effect=OSError("network")):
            with self.assertRaisesRegex(OSError, "network"):
                runner.run()
        pending = json.loads((self.state / "pending.json").read_text())
        self.assertIn("key", pending)
        self.assertNotIn("run_id", pending)

    def test_generation_without_site_does_not_publish(self):
        with patch.object(runner.subprocess, "run"), \
             patch.object(runner, "github_request") as github:
            with self.assertRaisesRegex(RuntimeError, "did not produce"):
                runner.run()
        github.assert_not_called()
        self.client.upload_file.assert_not_called()

    def test_rejects_unsafe_archive_members(self):
        def download(bucket, key, destination):
            with tarfile.open(destination, "w:gz") as archive:
                member = tarfile.TarInfo("site/../../outside")
                data = b"bad"
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))

        self.client.download_file.side_effect = download
        key = f"{runner.STAGING_PREFIX}/{'a' * 32}.tar.gz"
        with self.assertRaisesRegex(ValueError, "Invalid archive member"):
            runner.download(key, "credentials", Path(self.temp.name) / "site")
        self.assertFalse((Path(self.temp.name) / "outside").exists())

    def test_downloads_generated_site(self):
        def download(bucket, key, destination):
            with tarfile.open(destination, "w:gz") as archive:
                data = b"site"
                member = tarfile.TarInfo("site/index.html")
                member.size = len(data)
                archive.addfile(member, io.BytesIO(data))

        self.client.download_file.side_effect = download
        key = f"{runner.STAGING_PREFIX}/{'a' * 32}.tar.gz"
        destination = Path(self.temp.name) / "site"
        runner.download(key, "credentials", destination)
        self.assertEqual((destination / "index.html").read_bytes(), b"site")

    def test_rejects_invalid_staging_keys(self):
        with self.assertRaisesRegex(ValueError, "Invalid site staging key"):
            runner.download("../other", "credentials", self.temp.name)
        self.client.download_file.assert_not_called()


if __name__ == "__main__":
    unittest.main()
