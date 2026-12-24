import fcntl
import io
import os
import shutil
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]
ROOTLESS = ROOT / "deploy/datasets/rootless"
REVISION = "a" * 40


class RootlessDeploymentTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.home = root / "home"
        self.home.mkdir()
        self.bin = root / "bin"
        self.bin.mkdir()
        self.state = self.home / ".local/state/datasets"
        self.state.mkdir(parents=True)
        self.deployment = self.home / ".local/state/datasets-deployment"
        self.units = self.home / ".config/systemd/user"
        self.units.mkdir(parents=True)
        self.bootstrap = self.home / ".local/bin/deploy-datasets"
        self.bootstrap.parent.mkdir(parents=True)
        for name in ("datasets.service", "datasets.timer"):
            (self.units / name).write_text(f"old {name}")
        self.bootstrap.write_text("old bootstrap")
        self.calls = root / "docker-calls"
        self.systemctl_calls = root / "systemctl-calls"
        self.failure = root / "fail-reload"
        self._command("docker", '''\
printf '%s|%s|%s\\n' "$DOCKER_HOST" "${DOCKER_CONTEXT-unset}" "$*" >> "$DOCKER_CALLS"
case "$1" in
    build) exit "${BUILD_EXIT_CODE:-0}" ;;
    run) exit "${SMOKE_EXIT_CODE:-0}" ;;
    image) printf '%s\\n' old-image ;;
esac
''')
        self._command("systemctl", '''\
printf '%s\\n' "$*" >> "$SYSTEMCTL_CALLS"
[ "$1" = "--user" ] || exit 2
shift
case "$1 $2" in
    "is-active --quiet") exit "${TIMER_EXIT_CODE:-0}" ;;
    "show datasets.timer") printf '%s\\n' "${NEXT_RUN:-5000}" ;;
    "show datasets.service") printf '%s\\n' "${SERVICE_STATE:-inactive}" ;;
    "daemon-reload ") if [ -f "$FAIL_RELOAD" ]; then rm "$FAIL_RELOAD"; exit 1; fi ;;
    "restart datasets.timer") ;;
    *) exit 2 ;;
esac
''')
        self._command("systemd-analyze", '[ "$1" = "--user" ]\n')
        self._command("date", '''\
case "$1" in
    +%s) echo 1000 ;;
    -d) echo "$2" ;;
    *) exit 1 ;;
esac
''')
        self._command("sleep", "/bin/sleep 0.05\n")
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "PATH": f"{self.bin}:{os.environ['PATH']}",
            "DOCKER_CALLS": str(self.calls),
            "SYSTEMCTL_CALLS": str(self.systemctl_calls),
            "FAIL_RELOAD": str(self.failure),
            "DOCKER_HOST": "unix:///var/run/docker.sock",
            "DOCKER_CONTEXT": "untrusted",
            "SSH_ORIGINAL_COMMAND": REVISION,
        }

    def _command(self, name, body):
        path = self.bin / name
        path.write_text("#!/bin/sh\n" + body)
        path.chmod(0o755)

    def _stage(self):
        stage = Path(tempfile.mkdtemp(dir=self.temp.name))
        target = stage / "deploy/datasets/rootless"
        shutil.copytree(ROOTLESS, target)
        (stage / "Dockerfile.datasets").write_text("test")
        return stage

    def _deploy(self, **env):
        return subprocess.run(
            ["bash", str(ROOTLESS / "deploy.sh"), REVISION, str(self._stage())],
            env={**self.env, **env}, text=True, capture_output=True,
        )

    def test_deploy_uses_user_manager_and_rootless_socket(self):
        result = self._deploy()
        self.assertEqual(result.returncode, 0, result.stderr)
        calls = self.calls.read_text().splitlines()
        self.assertTrue(all(
            line.startswith(f"unix:///run/user/{os.getuid()}/docker.sock|unset|")
            for line in calls
        ))
        self.assertIn("build --pull ", calls[0])
        self.assertTrue(all(line.startswith("--user ") for line in
                            self.systemctl_calls.read_text().splitlines()))
        self.assertEqual((self.units / "datasets.service").read_text(),
                         (ROOTLESS / "datasets.service").read_text())
        self.assertTrue((self.deployment / "current/Dockerfile.datasets").exists())

    def test_failures_do_not_promote_and_activation_rolls_back(self):
        for option in ("BUILD_EXIT_CODE", "SMOKE_EXIT_CODE", "TIMER_EXIT_CODE"):
            with self.subTest(option=option):
                result = self._deploy(**{option: "1"})
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((self.deployment / "current").exists())
        self.failure.touch()
        result = self._deploy()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.units / "datasets.service").read_text(), "old datasets.service")
        self.assertEqual(self.bootstrap.read_text(), "old bootstrap")
        self.assertIn("tag old-image datasets-generator:latest", self.calls.read_text())

    def test_service_uses_same_lock_and_user_owned_mounts(self):
        service = (ROOTLESS / "datasets.service").read_text()
        self.assertIn("Environment=DOCKER_HOST=unix://%t/docker.sock", service)
        self.assertIn("%h/.local/state/datasets/execution.lock", service)
        self.assertIn("src=%h/.config/datasets,dst=/run/secrets,readonly", service)
        self.assertIn("src=%h/.local/state/datasets,dst=/state", service)
        with (self.state / "execution.lock").open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            process = subprocess.Popen(
                ["bash", str(ROOTLESS / "deploy.sh"), REVISION, str(self._stage())],
                env=self.env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            )
            try:
                time.sleep(0.1)
                self.assertIsNone(process.poll())
                self.assertFalse(self.calls.exists())
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
                process.communicate(timeout=10)
            self.assertEqual(process.returncode, 0)

    def test_waits_within_safe_window_or_while_service_active(self):
        for option in ({"NEXT_RUN": "1600"}, {"SERVICE_STATE": "active"}):
            with self.subTest(option=option):
                process = subprocess.Popen(
                    ["bash", str(ROOTLESS / "deploy.sh"), REVISION, str(self._stage())],
                    env={**self.env, **option}, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                )
                try:
                    time.sleep(0.15)
                    self.assertIsNone(process.poll())
                    self.assertFalse(self.calls.exists())
                finally:
                    process.terminate()
                    process.communicate(timeout=10)

    def test_bootstrap_unpacks_rootless_deployer_and_rejects_root(self):
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            data = b'printf "%s" "$1" > "$HOME/result"\n'
            member = tarfile.TarInfo("deploy/datasets/rootless/deploy.sh")
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
        result = subprocess.run(
            ["bash", str(ROOTLESS / "deploy-bootstrap.sh")],
            input=archive.getvalue(), env=self.env, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.home / "result").read_text(), REVISION)
        self._command("id", 'echo 0\n')
        denied = subprocess.run(
            ["bash", str(ROOTLESS / "deploy-bootstrap.sh")],
            input=archive.getvalue(), env=self.env, capture_output=True,
        )
        self.assertNotEqual(denied.returncode, 0)
        self.assertIn(b"must not run as root", denied.stderr)
        denied_deploy = self._deploy()
        self.assertNotEqual(denied_deploy.returncode, 0)
        self.assertIn("must not run as root", denied_deploy.stderr)


if __name__ == "__main__":
    unittest.main()
