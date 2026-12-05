import os
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


WORKFLOW = Path(__file__).resolve().parents[2] / ".github/workflows/bootstrap-dataset-credentials.yml"


class BootstrapTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.home = root / "home"
        self.home.mkdir()
        bin_dir = root / "bin"
        bin_dir.mkdir()
        ssh = bin_dir / "ssh"
        ssh.write_text(
            '#!/bin/sh\n'
            'printf "%s\\n" "$@" > "$SSH_ARGS"\n'
            'umask 077\n'
            'mkdir "$HOME/.datasets-bootstrap" || exit 1\n'
            'tar -xf - -C "$HOME/.datasets-bootstrap"\n'
        )
        ssh.chmod(0o755)
        self.args = root / "ssh-args"
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "HOME": str(self.home),
            "SSH_ARGS": str(self.args),
            "BOOTSTRAP_SSH_HOST": "example.test",
            "BOOTSTRAP_SSH_USER": "deployer",
            "BOOTSTRAP_KNOWN_HOSTS": "example.test ssh-ed25519 fake-host-key",
            "DO_SSH_KEY": "fake-private-key",
            "PGPASS_CONTENT": "fake-pgpass",
            "AWS_CREDS_CONTENT": "fake-spaces-credentials",
            "DATASETS_GITHUB_TOKEN": "fake-github-token",
        }
        workflow = yaml.safe_load(WORKFLOW.read_text())
        self.script = workflow["jobs"]["bootstrap"]["steps"][0]["run"]

    def execute(self):
        return subprocess.run(
            ["bash", "-c", self.script], env=self.env, text=True, capture_output=True
        )

    def test_stages_private_files_without_logging_secrets_and_refuses_overwrite(self):
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        stage = self.home / ".datasets-bootstrap"
        self.assertEqual(stat.S_IMODE(stage.stat().st_mode), 0o700)
        for filename, secret in (
            ("pgpass", "fake-pgpass"),
            ("aws-creds", "fake-spaces-credentials"),
            ("github-token", "fake-github-token"),
        ):
            file = stage / filename
            self.assertEqual(file.read_text(), secret + "\n")
            self.assertEqual(stat.S_IMODE(file.stat().st_mode), 0o600)
            self.assertNotIn(secret, result.stdout + result.stderr)
        args = self.args.read_text()
        self.assertIn("StrictHostKeyChecking=yes", args)
        self.assertIn("GlobalKnownHostsFile=/dev/null", args)
        self.assertIn("UserKnownHostsFile=", args)
        retry = self.execute()
        self.assertNotEqual(retry.returncode, 0)
        self.assertEqual((stage / "pgpass").read_text(), "fake-pgpass\n")

    def test_rejects_missing_secrets_and_invalid_host(self):
        self.env["DATASETS_GITHUB_TOKEN"] = ""
        self.assertNotEqual(self.execute().returncode, 0)
        self.env["DATASETS_GITHUB_TOKEN"] = "fake-github-token"
        self.env["BOOTSTRAP_SSH_HOST"] = "-oProxyCommand=bad"
        self.assertNotEqual(self.execute().returncode, 0)
        self.assertFalse(self.args.exists())


if __name__ == "__main__":
    unittest.main()
