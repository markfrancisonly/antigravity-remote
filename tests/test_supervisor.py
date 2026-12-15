"""Regression tests using temporary state and a fake agy service only."""
import contextlib
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("antigravity_supervisor", ROOT / "supervisor.py")
supervisor = importlib.util.module_from_spec(spec)
spec.loader.exec_module(supervisor)


class SupervisorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="antigravity-test-")
        self.base = Path(self.temp.name)
        self.state, self.home, self.work, self.bin = (
            self.base / name for name in ("state", "home", "work", "bin")
        )
        for path in (self.state, self.home, self.work, self.bin):
            path.mkdir()
        stub = self.bin / "agy"
        shutil.copyfile(ROOT / "tests/fixtures/agy.py", stub)
        stub.chmod(0o700)
        self.env = {
            key: value for key, value in os.environ.items()
            if not key.startswith("ANTIGRAVITY_") and key != "WORKSPACE_DIR"
        }
        self.env.update(
            HOME=str(self.home), PATH=str(self.bin) + os.pathsep + os.environ["PATH"],
            WORKSPACE_DIR=str(self.work), ANTIGRAVITY_STATE_DIR=str(self.state),
            ANTIGRAVITY_RECONNECT_BACKOFF_MIN="1", ANTIGRAVITY_RECONNECT_BACKOFF_MAX="1",
            ANTIGRAVITY_STOP_TIMEOUT="1", ANTIGRAVITY_DEVICE_NAME="test-device",
            ANTIGRAVITY_NETWORK_PROBE_URL="", ANTIGRAVITY_UPDATE_INTERVAL_HOURS="0",
            TEST_ANTIGRAVITY_WORK=str(self.work),
        )
        self.process = None
        self.log = (self.base / "supervisor.log").open("w+")

    def tearDown(self):
        if self.process is not None and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
        # Clean only fixture-created process groups, including on test failure.
        for path in self.work.glob("leader-*.pid"):
            try:
                os.killpg(int(path.read_text()), signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.log.close()
        self.temp.cleanup()

    def start(self, mode):
        env = dict(self.env, TEST_ANTIGRAVITY_MODE=mode)
        self.process = subprocess.Popen(
            [sys.executable, str(ROOT / "supervisor.py")], env=env,
            stdin=subprocess.DEVNULL, stdout=self.log, stderr=subprocess.STDOUT,
        )

    def await_condition(self, condition, timeout=8):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if condition():
                return
            if self.process is not None and self.process.poll() is not None:
                break
            time.sleep(0.03)
        self.log.flush()
        self.fail("condition timed out; supervisor output:\n" +
                  (self.base / "supervisor.log").read_text())

    def read(self, path):
        try:
            return path.read_text().strip()
        except FileNotFoundError:
            return ""

    def health(self):
        return subprocess.run(
            [sys.executable, str(ROOT / "supervisor.py"), "--health"],
            env=self.env, capture_output=True, text=True, timeout=3,
        )

    def stop(self):
        self.process.terminate()
        self.assertEqual(self.process.wait(timeout=5), 0)
        self.assertEqual(self.read(self.state / "state"), "stopped")
        self.assertFalse((self.state / "agy.pid").exists())

    def save_credential(self, value="fixture credential"):
        path = self.home / ".gemini/antigravity-cli/antigravity-oauth-token"
        path.parent.mkdir(parents=True, exist_ok=True)
        replacement = path.with_suffix(".tmp")
        replacement.write_text(value)
        replacement.replace(path)
        return path

    def test_auth_parks_until_login_then_resumes(self):
        self.start("auth-once")
        self.await_condition(lambda: self.read(self.state / "state") == "login-required")
        self.assertEqual(self.health().returncode, 1)
        time.sleep(0.3)
        self.assertEqual(self.read(self.work / "launches"), "1")
        (self.state / "login-complete").touch()
        self.await_condition(lambda: (self.work / "ready").exists())
        self.assertEqual(self.read(self.work / "launches"), "2")
        self.assertEqual(self.read(self.state / "fail-streak"), "0")
        self.assertEqual(self.health().returncode, 0)
        self.stop()

    def test_unterminated_policy_error_parks(self):
        self.start("policy")
        self.await_condition(lambda: self.read(self.state / "state") == "policy-blocked")
        self.save_credential()
        time.sleep(1.2)
        self.assertEqual(self.read(self.work / "launches"), "1")
        self.assertEqual(self.health().returncode, 1)
        self.stop()

    def test_saved_login_resumes_without_helper_completion(self):
        for existing in (False, True):
            with self.subTest(existing_credential=existing):
                if existing:
                    self.save_credential("rejected fixture credential")
                self.start("auth-always")
                self.await_condition(lambda: self.read(self.state / "state") == "login-required")
                # Credentials can be saved before the SSH session or helper
                # exits; no login-complete marker is required.
                self.save_credential("new fixture credential")
                self.await_condition(lambda: self.read(self.work / "launches") == "2")
                self.await_condition(lambda: self.read(self.state / "state") == "login-required")
                time.sleep(1.2)
                self.assertEqual(self.read(self.work / "launches"), "2")
                self.assertFalse((self.state / "login-complete").exists())
                self.stop()
                (self.work / "launches").unlink()

    def test_login_during_rejected_launch_is_not_missed(self):
        self.start("auth-race")
        self.await_condition(lambda: (self.work / "ready").exists())
        self.assertEqual(self.read(self.work / "launches"), "2")
        self.assertFalse((self.state / "login-complete").exists())
        self.stop()

    def test_empty_or_removed_credentials_do_not_retry(self):
        path = self.save_credential()
        self.start("auth-always")
        self.await_condition(lambda: self.read(self.state / "state") == "login-required")
        path.unlink()
        time.sleep(1.2)
        self.assertEqual(self.read(self.work / "launches"), "1")
        self.save_credential("")
        time.sleep(1.2)
        self.assertEqual(self.read(self.work / "launches"), "1")
        self.stop()

    def test_five_fast_exits_make_backoff_unhealthy(self):
        self.start("crash")
        self.await_condition(lambda: self.read(self.state / "fail-streak") == "5")
        result = self.health()
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("fast exits=5", result.stdout)
        self.stop()

    def test_sigterm_reaches_service_and_descendants(self):
        self.start("tree")
        self.await_condition(lambda: (self.work / "ready").exists())
        pids = [int(path.read_text()) for path in self.work.glob("*.pid")]
        self.stop()
        self.assertTrue((self.work / "leader-term").exists())
        self.assertTrue((self.work / "grandchild-term").exists())
        self.assertTrue(all(not supervisor.alive(pid) for pid in pids))

    def test_descendant_ignoring_sigterm_is_killed_after_grace(self):
        self.start("stubborn")
        self.await_condition(lambda: (self.work / "ready").exists())
        pid = int((self.work / "grandchild-1.pid").read_text())
        start = time.monotonic()
        self.stop()
        self.assertGreaterEqual(time.monotonic() - start, 0.9)
        self.assertFalse(supervisor.alive(pid))

    def test_exited_leader_with_open_stdout_does_not_hang(self):
        self.start("orphan")
        self.await_condition(lambda: (self.work / "leader-2.pid").exists())
        first_child = int((self.work / "grandchild-1.pid").read_text())
        self.assertFalse(supervisor.alive(first_child))
        self.stop()

    def test_config_preserves_existing_identity_and_unknown_fields(self):
        config = self.home / ".gemini/config/config.json"
        config.parent.mkdir(parents=True)
        original = b'{ "cliRemoteControlHostname": "paired-device", "extra": {"keep": true} }\n'
        config.write_bytes(original)
        with mock.patch.dict(os.environ, self.env, clear=True):
            supervisor.seed_config()
        self.assertEqual(config.read_bytes(), original)

    def test_config_seeds_only_missing_hostname(self):
        config = self.home / ".gemini/config/config.json"
        config.parent.mkdir(parents=True)
        config.write_text('{"extra": [1, 2]}')
        with mock.patch.dict(os.environ, self.env, clear=True):
            supervisor.seed_config()
        self.assertEqual(json.loads(config.read_text()), {
            "extra": [1, 2], "cliRemoteControlHostname": "test-device",
        })

    def test_malformed_config_fails_without_overwriting_or_launching(self):
        config = self.home / ".gemini/config/config.json"
        config.parent.mkdir(parents=True)
        for original in (b'{"broken":', b'["not an object"]'):
            with self.subTest(original=original):
                config.write_bytes(original)
                self.start("idle")
                self.assertEqual(self.process.wait(timeout=3), 1)
                self.assertEqual(self.read(self.state / "state"), "fatal")
                self.assertEqual(config.read_bytes(), original)
                self.assertFalse((self.work / "launches").exists())
                self.assertEqual(self.health().returncode, 1)

    def test_health_rejects_missing_state_dead_pid_and_stale_backoff(self):
        self.assertEqual(self.health().returncode, 1)
        (self.state / "fail-streak").write_text("0")
        (self.state / "state").write_text("running")
        (self.state / "agy.pid").write_text("2147483647")
        self.assertEqual(self.health().returncode, 1)
        with mock.patch.object(supervisor, "STATE_DIR", self.state):
            supervisor.write_state("backoff")
        self.assertEqual(self.health().returncode, 0)
        (self.state / "state-entry").write_text(json.dumps({
            "state": "backoff", "since": time.time() - 301,
        }))
        self.assertEqual(self.health().returncode, 1)

    def test_state_history_tracks_transitions_and_trims(self):
        with mock.patch.object(supervisor, "STATE_DIR", self.state):
            supervisor.write_state("starting")
            supervisor.write_state("starting")
            supervisor.write_state("running")
            lines = (self.state / "state-history").read_text().splitlines()
            self.assertEqual([line.split()[-1] for line in lines], ["starting", "running"])
            (self.state / "state-history").write_text("\n".join(f"ts s{i}" for i in range(600)) + "\n")
            supervisor.trim_state_history(limit=500)
            trimmed = (self.state / "state-history").read_text().splitlines()
            self.assertEqual(len(trimmed), 500)
            self.assertTrue(trimmed[-1].endswith(" s599"))

    def test_network_wait_is_healthy_and_gates_launch(self):
        (self.state / "fail-streak").write_text("0")
        with mock.patch.object(supervisor, "STATE_DIR", self.state):
            supervisor.write_state("network-wait")
        self.assertEqual(self.health().returncode, 0)
        attempts = []
        def fake_probe(_url):
            attempts.append(1)
            return len(attempts) >= 3
        with mock.patch.object(supervisor, "STATE_DIR", self.state), \
                mock.patch.dict(os.environ, {**self.env, "ANTIGRAVITY_NETWORK_PROBE_URL": "https://example.invalid"}, clear=True):
            sup = supervisor.Supervisor()
            sup.wait_for_network(probe=fake_probe, interval=0.01)
        self.assertEqual(len(attempts), 3)
        self.assertEqual(self.read(self.state / "state"), "network-wait")

    def test_network_outage_grace_does_not_restart_on_poll(self):
        (self.state / "fail-streak").write_text("0")
        now = [1000.0]
        health_results = []
        with mock.patch.object(supervisor, "STATE_DIR", self.state), \
                mock.patch.dict(os.environ, {**self.env, "ANTIGRAVITY_NETWORK_PROBE_URL": "https://example.invalid"}, clear=True), \
                mock.patch.object(supervisor.time, "time", side_effect=lambda: now[0]), \
                contextlib.redirect_stdout(io.StringIO()):
            sup = supervisor.Supervisor()
            def pause(seconds):
                health_results.append(supervisor.health())
                now[0] += seconds
                if now[0] > 1330:
                    sup.stopping = True
            with mock.patch.object(sup, "pause", side_effect=pause):
                sup.wait_for_network(probe=lambda _: False)
            self.assertEqual(health_results[:20], [0] * 20)
            self.assertEqual(health_results[20:], [1] * 3)
            self.assertEqual(json.loads((self.state / "state-entry").read_text()),
                             {"state": "network-wait", "since": 1000.0})
            # A real transition earns fresh grace for a later network outage.
            supervisor.write_state("running")
            supervisor.write_state("network-wait")
            self.assertEqual(supervisor.health(), 0)

    def test_health_rejects_missing_mismatched_or_invalid_entry(self):
        (self.state / "fail-streak").write_text("0")
        (self.state / "state").write_text("network-wait")
        self.assertEqual(self.health().returncode, 1)
        for entry in ({"state": "starting", "since": time.time()}, {},
                      {"state": "network-wait", "since": "NaN"},
                      {"state": "network-wait", "since": time.time() + 60}, []):
            with self.subTest(entry=entry):
                (self.state / "state-entry").write_text(json.dumps(entry))
                self.assertEqual(self.health().returncode, 1)

    def test_notify_formats_and_error_isolation(self):
        sent = []
        class FakeResp:
            def __enter__(self): return self
            def __exit__(self, *a): return False
        def fake_open(req, timeout=10):
            sent.append((req.full_url, req.headers.get("Content-type"), req.data))
            return FakeResp()
        self.assertTrue(supervisor.notify("login-required", "hello", url="https://hook.test", fmt="text", opener=fake_open))
        self.assertTrue(supervisor.notify("login-required", "hello", url="https://hook.test", fmt="json", opener=fake_open))
        self.assertEqual(sent[0][2], b"[antigravity-remote] hello")
        self.assertEqual(json.loads(sent[1][2]), {"source": "antigravity-remote", "event": "login-required", "message": "hello"})
        self.assertFalse(supervisor.notify("ev", "msg", url="https://hook.test", opener=mock.Mock(side_effect=OSError("down"))))

    def test_check_for_update_compares_versions(self):
        class FakeResp:
            def __init__(self, body): self._body = body
            def __enter__(self): return self
            def __exit__(self, *a): return False
            def read(self, _n=-1): return self._body
        newer = mock.Mock(return_value=FakeResp(b'{"tag_name": "v1.6.0"}'))
        same = mock.Mock(return_value=FakeResp(b'{"tag_name": "1.5.24"}'))
        self.assertEqual(supervisor.check_for_update("agy 1.5.24", opener=newer), "1.6.0")
        self.assertIsNone(supervisor.check_for_update("agy 1.5.24", opener=same))

    def test_log_format_and_log_level_controls_debug_and_rejects_invalid(self):
        line_re = supervisor.re.compile(
            r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4} (INFO |WARN |ERROR|DEBUG) \[(supervisor|agy)\] .+$"
        )
        self.start("auth-once")
        self.await_condition(lambda: self.read(self.state / "state") == "login-required")
        self.stop()
        info_lines = [line for line in (self.base / "supervisor.log").read_text().splitlines() if line]
        self.assertTrue(info_lines)
        for line in info_lines:
            self.assertRegex(line, line_re)
        self.assertTrue(any("ERROR [agy] Sign-in required" in line for line in info_lines))
        self.assertTrue(any("WARN  [supervisor] login-required:" in line for line in info_lines))
        self.assertFalse(any("DEBUG [supervisor]" in line for line in info_lines))

        # ANTIGRAVITY_LOG_LEVEL=debug surfaces supervisor state transitions and launch diagnostics.
        self.log.seek(0)
        self.log.truncate()
        (self.work / "launches").unlink(missing_ok=True)
        self.env["ANTIGRAVITY_LOG_LEVEL"] = "debug"
        self.start("auth-once")
        self.await_condition(lambda: self.read(self.state / "state") == "login-required")
        self.stop()
        debug_lines = [line for line in (self.base / "supervisor.log").read_text().splitlines() if line]
        for line in debug_lines:
            self.assertRegex(line, line_re)
        self.assertTrue(any("DEBUG [supervisor] state transition:" in line for line in debug_lines))
        self.assertTrue(any("DEBUG [supervisor] launched agy remote-control serve" in line for line in debug_lines))

        # Invalid ANTIGRAVITY_LOG_LEVEL fails fast into fatal state without launching agy.
        self.log.seek(0)
        self.log.truncate()
        (self.work / "launches").unlink(missing_ok=True)
        self.env["ANTIGRAVITY_LOG_LEVEL"] = "verbose"
        self.start("idle")
        self.assertEqual(self.process.wait(timeout=3), 1)
        self.assertEqual(self.read(self.state / "state"), "fatal")
        self.assertFalse((self.work / "launches").exists())
        err_lines = [line for line in (self.base / "supervisor.log").read_text().splitlines() if line]
        self.assertTrue(any("ERROR [supervisor] fatal: log level must be info or debug" in line for line in err_lines))


class HelperTests(unittest.TestCase):
    def test_github_trust_provisions_reviewed_pins_and_rejects_replacement(self):
        dockerfile = (ROOT / "Dockerfile").read_text()
        block = dockerfile.split("# GitHub SSH trust:", 1)[1].split("# End GitHub SSH trust.", 1)[0]
        command = block.split("RUN ", 1)[1].replace("\\\n", "")
        self.assertNotIn("ssh-keyscan", command)
        with tempfile.TemporaryDirectory(prefix="antigravity-ssh-test-") as directory:
            root = Path(directory)
            command = command.replace("/root/.ssh", str(root / "ssh"))
            command = command.replace("/etc/ssh/ssh_config.d", str(root / "config"))
            result = subprocess.run(["sh", "-c", command], capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            config = (root / "config/github.conf").read_text()
            self.assertIn("StrictHostKeyChecking yes", config)
            self.assertIn("UpdateHostKeys no", config)
            # A valid but different key must fail the build's fingerprint check.
            changed = command.replace("OMqqnkVzrm0SdG6UOoq", "PMqqnkVzrm0SdG6UOoq")
            result = subprocess.run(["sh", "-c", changed], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)

    def test_recreate_safety_without_real_docker(self):
        result = subprocess.run(
            ["bash", str(ROOT / "tests/test-recreate.sh")],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_login_requires_interactive_terminal_before_touching_state(self):
        result = subprocess.run(
            ["bash", str(ROOT / "antigravity-login.sh")],
            stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=3,
        )
        self.assertEqual(result.returncode, 2)
        self.assertIn("docker exec -it antigravity antigravity-login", result.stderr)


if __name__ == "__main__":
    unittest.main()
