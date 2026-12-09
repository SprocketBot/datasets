import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[2]
WORKFLOW = ROOT / ".github/workflows/deploy-datasets.yml"
DEPLOY = ROOT / "deploy/datasets/deploy.sh"
REVISION = "a" * 40


class DeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        bin_dir = root / "bin"
        bin_dir.mkdir()
        self.calls = root / "docker-calls"
        self.context = root / "context"
        docker = bin_dir / "docker"
        docker.write_text(
            '#!/bin/sh\n'
            'printf "%s\\n" "$*" >> "$DOCKER_CALLS"\n'
            'case "$1" in\n'
            'build) cat > "$BUILD_CONTEXT"; exit "${BUILD_EXIT_CODE:-0}" ;;\n'
            'run) exit "${SMOKE_EXIT_CODE:-0}" ;;\n'
            'esac\n'
        )
        docker.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "DOCKER_CALLS": str(self.calls),
            "BUILD_CONTEXT": str(self.context),
            "SSH_ORIGINAL_COMMAND": REVISION,
        }

    def execute(self):
        return subprocess.run(
            ["bash", str(DEPLOY)], input="source archive", env=self.env,
            text=True, capture_output=True,
        )

    def test_promotes_only_after_build_and_startup_check(self):
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.context.read_text(), "source archive")
        calls = self.calls.read_text().splitlines()
        self.assertEqual(len(calls), 3)
        self.assertIn(f"--tag datasets-generator:{REVISION}", calls[0])
        self.assertIn(f"--network none --entrypoint python datasets-generator:{REVISION}",
                      calls[1])
        self.assertEqual(calls[2], f"tag datasets-generator:{REVISION} datasets-generator:latest")

    def test_failure_does_not_replace_current_image(self):
        for setting in ("BUILD_EXIT_CODE", "SMOKE_EXIT_CODE"):
            with self.subTest(setting=setting):
                self.env[setting] = "1"
                result = self.execute()
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(any(
                    call.startswith("tag ") for call in self.calls.read_text().splitlines()
                ))
                self.assertNotIn("Deployed dataset generator", result.stdout)
                self.env.pop(setting)
                self.calls.unlink()

    def test_rejects_invalid_remote_commands(self):
        for command in ("", "main", f"{REVISION}; touch /tmp/unwanted"):
            with self.subTest(command=command):
                self.env["SSH_ORIGINAL_COMMAND"] = command
                self.assertNotEqual(self.execute().returncode, 0)
                self.assertFalse(self.calls.exists())

    def test_workflow_streams_revision_with_strict_ssh_verification(self):
        ssh = Path(self.temp.name) / "bin/ssh"
        ssh.write_text(
            '#!/bin/sh\n'
            'printf "%s\\n" "$@" > "$SSH_ARGS"\n'
            'cat > "$BUILD_CONTEXT"\n'
            'exit "${SSH_EXIT_CODE:-0}"\n'
        )
        ssh.chmod(0o755)
        git = Path(self.temp.name) / "bin/git"
        git.write_text(
            '#!/bin/sh\n'
            'printf "%s\\n" "$@" > "$GIT_ARGS"\n'
            'printf "source archive"\n'
        )
        git.chmod(0o755)
        args = Path(self.temp.name) / "ssh-args"
        git_args = Path(self.temp.name) / "git-args"
        self.env.update({
            "SSH_ARGS": str(args),
            "GIT_ARGS": str(git_args),
            "GITHUB_SHA": REVISION,
            "DATASETS_DEPLOY_HOST": "example.test",
            "DATASETS_DEPLOY_USER": "root",
            "DATASETS_DEPLOY_KNOWN_HOSTS": "example.test ssh-ed25519 fake-host-key",
            "DATASETS_DEPLOY_SSH_KEY": "fake-private-key",
        })
        workflow = yaml.safe_load(WORKFLOW.read_text())
        script = workflow["jobs"]["deploy"]["steps"][1]["run"]
        result = subprocess.run(
            ["bash", "-c", script], env=self.env,
            text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        ssh_args = args.read_text().splitlines()
        self.assertEqual(ssh_args[-1], REVISION)
        self.assertEqual(git_args.read_text().splitlines(), [
            "archive", REVISION, "--", "Dockerfile.datasets", ".dockerignore",
            "sql2datasets", "queries", "deploy/datasets/run.py",
        ])
        self.assertIn("StrictHostKeyChecking=yes", ssh_args)
        self.assertIn("GlobalKnownHostsFile=/dev/null", ssh_args)
        self.assertEqual(self.context.read_text(), "source archive")
        self.assertNotIn("fake-private-key", result.stdout + result.stderr)
        for setting, value in (
            ("DATASETS_DEPLOY_SSH_KEY", ""),
            ("DATASETS_DEPLOY_KNOWN_HOSTS", ""),
            ("DATASETS_DEPLOY_HOST", "-oProxyCommand=bad"),
            ("SSH_EXIT_CODE", "1"),
        ):
            with self.subTest(setting=setting):
                env = {**self.env, setting: value}
                failed = subprocess.run(
                    ["bash", "-c", script], env=env,
                    text=True, capture_output=True,
                )
                self.assertNotEqual(failed.returncode, 0)


if __name__ == "__main__":
    unittest.main()
