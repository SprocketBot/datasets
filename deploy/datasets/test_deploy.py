import fcntl
import io
import os
import shlex
import shutil
import subprocess
import tarfile
import tempfile
import time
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
        self.lock = root / "datasets-execution.lock"
        self.clock = root / "clock"
        self.clock.write_text("1000")
        self.next_run = root / "next-run"
        self.next_run.write_text("5000")
        self.service_state = root / "service-state"
        self.service_state.write_text("inactive")
        self.deployment = root / "deployment"
        self.deployment.mkdir()
        self.units = root / "units"
        self.units.mkdir()
        (self.units / "datasets.service").write_text("old service")
        (self.units / "datasets.timer").write_text("old timer")
        self.bootstrap = root / "installed-bootstrap"
        self.bootstrap.write_text("old bootstrap")
        self.fail_once = root / "fail-once"
        self.restart_fail_once = root / "restart-fail-once"
        self.systemctl_calls = root / "systemctl-calls"
        self.script = root / "deploy.sh"
        self.script.write_text(
            DEPLOY.read_text()
            .replace("/run/lock/datasets-execution.lock", str(self.lock))
            .replace("/var/lib/datasets-deployment", str(self.deployment))
            .replace("/etc/systemd/system", str(self.units))
            .replace("/usr/local/sbin/deploy-datasets", str(self.bootstrap))
        )
        docker = bin_dir / "docker"
        docker.write_text(
            '#!/bin/sh\n'
            'printf "%s\\n" "$*" >> "$DOCKER_CALLS"\n'
            'case "$1" in\n'
            'build) printf "%s" "built" > "$BUILD_CONTEXT"; exit "${BUILD_EXIT_CODE:-0}" ;;\n'
            'run) exit "${SMOKE_EXIT_CODE:-0}" ;;\n'
            'image) printf "%s\\n" "old-image-id" ;;\n'
            'esac\n'
        )
        docker.chmod(0o755)
        systemctl = bin_dir / "systemctl"
        systemctl.write_text(
            '#!/bin/sh\n'
            'printf "%s\\n" "$*" >> "$SYSTEMCTL_CALLS"\n'
            'case "$1 $2" in\n'
            '  "is-active --quiet") exit "${TIMER_EXIT_CODE:-0}" ;;\n'
            '  "show datasets.timer") cat "$NEXT_RUN" ;;\n'
            '  "show datasets.service") cat "$SERVICE_STATE" ;;\n'
            '  "daemon-reload ") '
            'if [ -f "$FAIL_ONCE" ]; then rm "$FAIL_ONCE"; exit 1; fi ;;\n'
            '  "restart datasets.timer") '
            'if [ -f "$RESTART_FAIL_ONCE" ]; then rm "$RESTART_FAIL_ONCE"; exit 1; fi ;;\n'
            '  *) exit 2 ;;\n'
            'esac\n'
        )
        systemctl.chmod(0o755)
        date = bin_dir / "date"
        date.write_text(
            '#!/bin/sh\n'
            'if [ "$1" = "+%s" ]; then cat "$CLOCK"; '
            'elif [ "$1" = "-d" ]; then case "$2" in '
            '*[!0-9]*|"") exit 1 ;; *) printf "%s\\n" "$2" ;; esac; '
            'else exit 1; fi\n'
        )
        date.chmod(0o755)
        sleep = bin_dir / "sleep"
        sleep.write_text(
            '#!/bin/sh\n'
            'printf "inactive" > "$SERVICE_STATE"\n'
            'printf "5000" > "$NEXT_RUN"\n'
            'printf "1030" > "$CLOCK"\n'
            '/bin/sleep 0.05\n'
        )
        sleep.chmod(0o755)
        analyze = bin_dir / "systemd-analyze"
        analyze.write_text('#!/bin/sh\nexit "${VERIFY_EXIT_CODE:-0}"\n')
        analyze.chmod(0o755)
        self.env = {
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "DOCKER_CALLS": str(self.calls),
            "BUILD_CONTEXT": str(self.context),
            "CLOCK": str(self.clock),
            "NEXT_RUN": str(self.next_run),
            "SERVICE_STATE": str(self.service_state),
            "FAIL_ONCE": str(self.fail_once),
            "RESTART_FAIL_ONCE": str(self.restart_fail_once),
            "SYSTEMCTL_CALLS": str(self.systemctl_calls),
            "SSH_ORIGINAL_COMMAND": REVISION,
        }

    def create_stage(self):
        stage = Path(tempfile.mkdtemp(dir=self.temp.name))
        (stage / "deploy/datasets").mkdir(parents=True)
        for filename in ("deploy.sh", "deploy-bootstrap.sh", "datasets.service", "datasets.timer"):
            shutil.copy(ROOT / "deploy/datasets" / filename, stage / "deploy/datasets" / filename)
        (stage / "Dockerfile.datasets").write_text("test")
        (stage / "tracked-file").write_text("tracked content")
        return stage

    def execute(self):
        stage = self.create_stage()
        return subprocess.run(
            ["bash", str(self.script), self.env["SSH_ORIGINAL_COMMAND"], str(stage)], env=self.env,
            text=True, capture_output=True,
        )

    def test_waits_for_active_service_and_imminent_timer(self):
        for state, next_run in (("active", "5000"), ("inactive", "1600")):
            with self.subTest(state=state, next_run=next_run):
                self.service_state.write_text(state)
                self.next_run.write_text(next_run)
                result = self.execute()
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertIn("Waiting for dataset generation", result.stdout)
                self.assertEqual(self.clock.read_text(), "1030")
                self.clock.write_text("1000")

    def test_shared_lock_prevents_build_during_generation(self):
        with self.lock.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            process = subprocess.Popen(
                ["bash", str(self.script), REVISION, str(self.create_stage())],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE, env=self.env, text=True,
            )
            try:
                # The fake sleep signals that the deployment has tried the lock.
                for _ in range(100):
                    if self.clock.read_text() == "1030":
                        break
                    time.sleep(0.01)
                self.assertEqual(self.clock.read_text(), "1030")
                self.assertFalse(self.calls.exists())
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
                stdout, stderr = process.communicate("source archive", timeout=10)
            self.assertEqual(process.returncode, 0, stderr)
            self.assertIn("Waiting for dataset generation", stdout)

    def test_service_waits_for_deployment_lock(self):
        service = (ROOT / "deploy/datasets/datasets.service").read_text()
        command = next(line.removeprefix("ExecStart=") for line in service.splitlines()
                       if line.startswith("ExecStart="))
        command = command.replace("/run/lock/datasets-execution.lock", str(self.lock))
        command = command.replace("/usr/bin/docker", str(Path(self.temp.name) / "bin/docker"))
        with self.lock.open("w") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            process = subprocess.Popen(shlex.split(command), env=self.env)
            try:
                time.sleep(0.1)
                self.assertIsNone(process.poll())
                self.assertFalse(self.calls.exists())
            finally:
                fcntl.flock(lock, fcntl.LOCK_UN)
                process.wait(timeout=10)
            self.assertEqual(process.returncode, 0)
            self.assertTrue(self.calls.read_text().startswith("run "))

    def test_refuses_deployment_when_timer_state_is_unavailable(self):
        for setting in ("inactive", "invalid-next-run", "invalid-service-state"):
            with self.subTest(setting=setting):
                if setting == "inactive":
                    self.env["TIMER_EXIT_CODE"] = "1"
                elif setting == "invalid-next-run":
                    self.next_run.write_text("n/a")
                else:
                    self.service_state.write_text("unknown")
                result = self.execute()
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(self.calls.exists())
                self.env.pop("TIMER_EXIT_CODE", None)
                self.next_run.write_text("5000")
                self.service_state.write_text("inactive")

    def test_promotes_only_after_build_and_startup_check(self):
        result = self.execute()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.context.read_text(), "built")
        calls = self.calls.read_text().splitlines()
        self.assertEqual(len(calls), 4)
        self.assertIn(f"--tag datasets-generator:{REVISION}", calls[0])
        self.assertIn(f"--network none --entrypoint python datasets-generator:{REVISION}",
                      calls[1])
        self.assertEqual(calls[3], f"tag datasets-generator:{REVISION} datasets-generator:latest")
        self.assertEqual((self.deployment / "current/tracked-file").read_text(), "tracked content")
        self.assertEqual(self.bootstrap.read_text(),
                         (ROOT / "deploy/datasets/deploy-bootstrap.sh").read_text())
        self.assertEqual((self.units / "datasets.service").read_text(),
                         (ROOT / "deploy/datasets/datasets.service").read_text())
        self.assertEqual((self.units / "datasets.timer").read_text(),
                         (ROOT / "deploy/datasets/datasets.timer").read_text())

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

    def test_activation_failure_restores_previous_configuration(self):
        self.fail_once.touch()
        result = self.execute()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("restoring previous image, units, and bootstrap", result.stderr)
        self.assertEqual((self.units / "datasets.service").read_text(), "old service")
        self.assertEqual((self.units / "datasets.timer").read_text(), "old timer")
        self.assertEqual(self.bootstrap.read_text(), "old bootstrap")
        self.assertFalse((self.deployment / "current").exists())
        self.assertIn("tag old-image-id datasets-generator:latest", self.calls.read_text())

    def test_repeat_deployment_of_same_revision_succeeds(self):
        first = self.execute()
        second = self.execute()
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual((self.deployment / "current/tracked-file").read_text(), "tracked content")
        self.assertEqual(self.systemctl_calls.read_text().splitlines().count(
            "restart datasets.timer"
        ), 1)

    def test_timer_restart_failure_rolls_back(self):
        self.restart_fail_once.touch()
        result = self.execute()
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual((self.units / "datasets.timer").read_text(), "old timer")
        self.assertEqual(self.systemctl_calls.read_text().splitlines().count(
            "restart datasets.timer"
        ), 2)
        self.assertNotIn("Rollback incomplete", result.stderr)

    def test_bootstrap_extracts_archive_and_invokes_staged_deployer(self):
        bootstrap = Path(self.temp.name) / "bootstrap.sh"
        bootstrap.write_text(
            (ROOT / "deploy/datasets/deploy-bootstrap.sh").read_text().replace(
                "/var/lib/datasets-deployment", str(self.deployment)
            )
        )
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            data = b'#!/bin/bash\nprintf "%s " "$1" > "$BUILD_CONTEXT"\ncat "$2/tracked-file" >> "$BUILD_CONTEXT"\n'
            member = tarfile.TarInfo("deploy/datasets/deploy.sh")
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
            data = b"tracked content"
            member = tarfile.TarInfo("tracked-file")
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
        result = subprocess.run(
            ["bash", str(bootstrap)], input=archive.getvalue(), env=self.env, capture_output=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.context.read_text(), f"{REVISION} tracked content")
        self.assertEqual(list(self.deployment.iterdir()), [])

    def test_bootstrap_runs_complete_deployment(self):
        stage = self.create_stage()
        shutil.copy(self.script, stage / "deploy/datasets/deploy.sh")
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            for entry in stage.iterdir():
                tar.add(entry, arcname=entry.name)
        bootstrap = Path(self.temp.name) / "bootstrap.sh"
        bootstrap.write_text(
            (ROOT / "deploy/datasets/deploy-bootstrap.sh").read_text().replace(
                "/var/lib/datasets-deployment", str(self.deployment)
            )
        )
        result = subprocess.run(
            ["bash", str(bootstrap)], input=archive.getvalue(), env=self.env, capture_output=True
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual((self.deployment / "current/tracked-file").read_text(), "tracked content")
        self.assertIn(f"tag datasets-generator:{REVISION} datasets-generator:latest",
                      self.calls.read_text())
        self.assertFalse(list(self.deployment.glob(".incoming.*")))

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
            "archive", REVISION,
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
