#!/usr/bin/env python3
"""Supervise Google's foreground remote service, keeping provider state separate."""
import json
import os
from pathlib import Path
import re
import selectors
import signal
import stat
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

STATE_DIR = Path(os.environ.get("ANTIGRAVITY_STATE_DIR", "/run/antigravity"))
AUTH_ERRORS = ("not signed in", "sign-in required", "invalid_grant", "token has been revoked")
POLICY_ERRORS = ("remote control is not enabled for your account",)
RELEASES_URL = "https://api.github.com/repos/google-antigravity/antigravity-cli/releases/latest"
VERSION_RE = re.compile(r"(?<![\d.])v?(\d+\.\d+\.\d+)\b")
ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07]*\x07|\x1b[()][0-9A-Za-z]|\x1b[=>]|[\r\x00-\x08\x0b-\x1f]")
LOG_LEVELS = ("info", "debug")
LEVEL_COLORS = {"DEBUG": "\x1b[2m", "INFO": "", "WARN": "\x1b[33m", "ERROR": "\x1b[31m"}


def parse_log_level(value=None):
    raw = (os.environ.get("ANTIGRAVITY_LOG_LEVEL", "info") if value is None else value).strip().lower()
    if not raw:
        return "info"
    if raw not in LOG_LEVELS:
        raise ValueError("log level must be info or debug")
    return raw


def emit_log(level, component, message, *, stream=None):
    if level == "DEBUG":
        try:
            if parse_log_level() != "debug":
                return
        except ValueError:
            return
    target = sys.stdout if stream is None else stream
    color = LEVEL_COLORS.get(level, "") if hasattr(target, "isatty") and target.isatty() else ""
    reset = "\x1b[0m" if color else ""
    timestamp = time.strftime("%Y-%m-%dT%H:%M:%S%z")
    print(f"{timestamp} {color}{level:<5}{reset} [{component}] {message}", file=target, flush=True)


def emit_child_line(raw_message):
    clean = ANSI_RE.sub("", raw_message).strip()
    if not clean:
        return
    lower = clean.lower()
    if output_reason(clean) or clean.startswith("Error") or " error:" in lower:
        level = "ERROR"
    elif clean.startswith("WARN") or " warning:" in lower:
        level = "WARN"
    else:
        level = "INFO"
    emit_log(level, "agy", clean)


def write_state(state):
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    state_file = STATE_DIR / "state"
    try:
        previous = state_file.read_text().strip()
    except OSError:
        previous = None
    # Polling refreshes the status file, but must not renew transition grace.
    # Write the entry record first: an interrupted transition then fails closed
    # because health requires this record to agree with the published state.
    if previous != state:
        entry = STATE_DIR / "state-entry.tmp"
        entry.write_text(json.dumps({"state": state, "since": time.time()}) + "\n")
        entry.replace(STATE_DIR / "state-entry")
    temp = STATE_DIR / "state.tmp"
    temp.write_text(state + "\n")
    temp.replace(state_file)
    if previous != state:
        try:
            with (STATE_DIR / "state-history").open("a") as history:
                history.write(f"{time.strftime('%Y-%m-%dT%H:%M:%S%z')} {state}\n")
        except OSError:
            pass
        emit_log("DEBUG", "supervisor", f"state transition: {previous or 'none'} -> {state}")


def trim_state_history(limit=500):
    history = STATE_DIR / "state-history"
    try:
        lines = history.read_text().splitlines()
    except OSError:
        return
    if len(lines) > limit:
        temp = STATE_DIR / "state-history.tmp"
        temp.write_text("\n".join(lines[-limit:]) + "\n")
        temp.replace(history)


def notify(event, message, *, url=None, fmt=None, opener=urllib.request.urlopen):
    """Best-effort webhook alert; an unreachable notifier must never disrupt supervision."""
    target = os.environ.get("ANTIGRAVITY_NOTIFY_URL", "") if url is None else url
    if not target:
        return False
    mode = (os.environ.get("ANTIGRAVITY_NOTIFY_FORMAT", "text") if fmt is None else fmt).lower()
    if mode == "json":
        data = json.dumps({"source": "antigravity-remote", "event": event, "message": message}).encode()
        headers = {"Content-Type": "application/json"}
    else:
        data = f"[antigravity-remote] {message}".encode()
        headers = {"Content-Type": "text/plain; charset=utf-8"}
    try:
        req = urllib.request.Request(target, data=data, headers=headers, method="POST")
        with opener(req, timeout=10):
            return True
    except (OSError, ValueError):
        return False


def probe_url(url, opener=urllib.request.urlopen):
    """Any HTTP response (including 4xx/5xx) counts as network reachable."""
    try:
        req = urllib.request.Request(url, method="HEAD")
        with opener(req, timeout=8):
            return True
    except urllib.error.HTTPError:
        return True
    except (OSError, ValueError):
        return False


def parse_version(text):
    match = VERSION_RE.search(text or "")
    return tuple(int(part) for part in match.group(1).split(".")) if match else None


def check_for_update(installed_version=None, *, opener=urllib.request.urlopen):
    """Non-mutating check against GitHub Releases; returns newer version string or None."""
    if installed_version is None:
        try:
            proc = subprocess.run(["agy", "--version"], capture_output=True, text=True, timeout=10)
            installed_version = proc.stdout + " " + proc.stderr
        except (OSError, subprocess.SubprocessError):
            return None
    installed = parse_version(installed_version)
    if installed is None:
        return None
    try:
        req = urllib.request.Request(RELEASES_URL, headers={"User-Agent": "antigravity-remote"})
        with opener(req, timeout=15) as response:
            payload = json.loads(response.read(262144).decode(errors="replace"))
    except (OSError, ValueError):
        return None
    tag = str(payload.get("tag_name", ""))
    latest = parse_version(tag)
    if latest and latest > installed:
        return ".".join(str(part) for part in latest)
    return None


def alive(pid):
    try:
        os.kill(pid, 0)
        # Zombies still respond to kill(0).
        return Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[0] != "Z"
    except (OSError, ValueError, IndexError):
        return False


def group_alive(pgid):
    """Ignore zombies while waiting for all members of our process group."""
    for entry in Path("/proc").glob("[0-9]*/stat"):
        try:
            fields = entry.read_text().rsplit(")", 1)[1].split()
            if int(fields[2]) == pgid and fields[0] != "Z":
                return True
        except (OSError, ValueError, IndexError):
            continue
    return False


def output_reason(message):
    message = ANSI_RE.sub("", message).lower()
    if any(term in message for term in POLICY_ERRORS):
        return "policy-blocked"
    if any(term in message for term in AUTH_ERRORS):
        return "login-required"
    return None


def credential_signature():
    """Detect saved OAuth changes without reading or copying the credential."""
    path = Path.home() / ".gemini/antigravity-cli/antigravity-oauth-token"
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
        return None
    return info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def health():
    try:
        state = (STATE_DIR / "state").read_text().strip()
        failures = int((STATE_DIR / "fail-streak").read_text())
        if state == "running":
            pid = int((STATE_DIR / "agy.pid").read_text())
            if alive(pid):
                print(f"running (pid {pid}); remote reachability not probed")
                return 0
        elif state in ("starting", "backoff", "network-wait") and failures < 5:
            entry = json.loads((STATE_DIR / "state-entry").read_text())
            age = time.time() - float(entry["since"])
            if entry["state"] == state and 0 <= age < 300:
                print(state)
                return 0
        print(f"{state}; fast exits={failures}")
    except (OSError, ValueError, TypeError, KeyError):
        print("missing or invalid supervisor state")
    return 1


def seed_config():
    home = Path.home() / ".gemini"
    home.mkdir(parents=True, exist_ok=True)
    path = home / "config/config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    config = json.loads(path.read_text()) if path.exists() else {}
    if not isinstance(config, dict):
        raise ValueError("config.json must be a JSON object")
    # Never change a persisted remote identity/name on ordinary restarts.
    if "cliRemoteControlHostname" not in config:
        config["cliRemoteControlHostname"] = os.environ.get("ANTIGRAVITY_DEVICE_NAME", "antigravity-docker")
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(config, indent=2) + "\n")
        temp.replace(path)
    for key, env in (("user.name", "ANTIGRAVITY_GIT_USER_NAME"), ("user.email", "ANTIGRAVITY_GIT_USER_EMAIL")):
        if os.environ.get(env):
            subprocess.run(["git", "config", "--global", key, os.environ[env]], check=True)


class Supervisor:
    def __init__(self):
        self.stopping = False
        self.child = None
        self.stop_timeout = int(os.environ.get("ANTIGRAVITY_STOP_TIMEOUT", "45"))
        self.minimum = int(os.environ.get("ANTIGRAVITY_RECONNECT_BACKOFF_MIN", "5"))
        self.maximum = int(os.environ.get("ANTIGRAVITY_RECONNECT_BACKOFF_MAX", "180"))
        self.network_probe_url = os.environ.get("ANTIGRAVITY_NETWORK_PROBE_URL", "https://antigravity.google").strip()
        self.update_interval_hours = int(os.environ.get("ANTIGRAVITY_UPDATE_INTERVAL_HOURS", "12"))
        self.log_level = parse_log_level()
        if not (1 <= self.minimum <= self.maximum <= 240 and 1 <= self.stop_timeout <= 50 and self.update_interval_hours >= 0):
            raise ValueError("backoff must be 1..240 seconds; stop timeout 1..50 seconds; update interval >= 0")

    def notify_throttled(self, event, message, stamp_name, cooldown=3600):
        stamp = STATE_DIR / stamp_name
        now = int(time.time())
        try:
            last = int(stamp.read_text().strip())
        except (OSError, ValueError):
            last = 0
        if now - last >= cooldown:
            notify(event, message)
            try:
                stamp.write_text(str(now))
            except OSError:
                pass

    def wait_for_network(self, *, probe=probe_url, interval=15):
        if not self.network_probe_url:
            return
        waited = 0
        while not self.stopping and not probe(self.network_probe_url):
            write_state("network-wait")
            if waited % 60 == 0:
                emit_log("WARN", "supervisor", f"Network unreachable ({self.network_probe_url}); waiting...")
            else:
                emit_log("DEBUG", "supervisor", f"network probe unreachable ({self.network_probe_url}); waited {waited}s")
            self.pause(interval)
            waited += interval
        if not self.stopping:
            if waited > 0:
                emit_log("INFO", "supervisor", f"Network is back after ~{waited}s.")
            else:
                emit_log("DEBUG", "supervisor", f"network probe ok ({self.network_probe_url})")

    def _update_loop(self):
        interval = self.update_interval_hours * 3600
        if interval <= 0:
            return
        announced = None
        while not self.stopping:
            self.pause(interval)
            if self.stopping:
                break
            newer = check_for_update()
            if newer and newer != announced:
                announced = newer
                emit_log("INFO", "supervisor", f"Antigravity CLI {newer} is available; rebuild the antigravity-remote image to upgrade.")
                notify("update-available", f"Antigravity CLI {newer} is available; rebuild the antigravity-remote image to upgrade.")
            else:
                emit_log("DEBUG", "supervisor", "checked upstream Antigravity CLI releases; no new version announced")

    def signal(self, *_):
        self.stopping = True

    def pause(self, seconds):
        end = time.monotonic() + seconds
        while not self.stopping and time.monotonic() < end:
            time.sleep(min(0.2, max(0, end - time.monotonic())))

    def stop_child(self):
        if self.child is None:
            return
        # The leader may already have exited while descendants still hold
        # stdout open. Terminate the entire group, preserving its grace period.
        try:
            os.killpg(self.child.pid, signal.SIGTERM)
        except ProcessLookupError:
            self.child.wait()
            return
        deadline = time.monotonic() + self.stop_timeout
        while group_alive(self.child.pid) and time.monotonic() < deadline:
            self.child.poll()
            time.sleep(0.05)
        if group_alive(self.child.pid):
            try:
                os.killpg(self.child.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.child.wait()

    def run_child(self):
        # `serve` is the service's foreground command (verified at image build).
        self.child = subprocess.Popen(
            ["agy", "remote-control", "serve"],
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        (STATE_DIR / "agy.pid").write_text(str(self.child.pid))
        emit_log("DEBUG", "supervisor", f"launched agy remote-control serve (pid {self.child.pid})")
        write_state("running")
        selector = selectors.DefaultSelector()
        selector.register(self.child.stdout, selectors.EVENT_READ)
        reason = None
        pending = b""
        try:
            while not self.stopping:
                for key, _ in selector.select(timeout=0.2):
                    data = os.read(key.fileobj.fileno(), 8192)
                    if not data:
                        selector.unregister(key.fileobj)
                        continue
                    pending += data
                    lines = pending.split(b"\n")
                    pending = lines.pop()
                    # Bound a malformed child's unterminated output too.
                    if len(pending) > 65536:
                        lines.append(pending)
                        pending = b""
                    for line in lines:
                        message = line.decode(errors="replace")
                        reason = output_reason(message) or reason
                        emit_child_line(message)
                if reason:
                    break
                if self.child.poll() is not None:
                    self.stop_child()
                    if not selector.get_map():
                        break
        finally:
            selector.close()
            self.stop_child()
            if pending:
                message = pending.decode(errors="replace")
                reason = output_reason(message) or reason
                emit_child_line(message)
            self.child.stdout.close()
            (STATE_DIR / "agy.pid").unlink(missing_ok=True)
        return reason, self.child.returncode

    def run(self):
        STATE_DIR.mkdir(parents=True, exist_ok=True)
        trim_state_history()
        failures, backoff = 0, self.minimum
        marker = STATE_DIR / "login-complete"
        (STATE_DIR / "fail-streak").write_text("0")
        write_state("starting")
        seed_config()
        if self.update_interval_hours > 0:
            threading.Thread(target=self._update_loop, daemon=True).start()
        while not self.stopping:
            self.wait_for_network()
            if self.stopping:
                break
            marker.unlink(missing_ok=True)
            # Capture before launch: sign-in can finish while the rejected
            # service is still exiting, before we enter the parked state.
            credentials = credential_signature()
            start = time.monotonic()
            reason, code = self.run_child()
            if self.stopping:
                break
            if reason:
                write_state(reason)
                if reason == "login-required":
                    emit_log("WARN", "supervisor",
                             "login-required: run docker exec -it antigravity antigravity-login; "
                             "saved sign-in will be detected automatically")
                    self.notify_throttled(
                        "login-required",
                        "Antigravity login required. Run: docker exec -it antigravity antigravity-login",
                        "notify-login-stamp",
                    )
                else:
                    emit_log("ERROR", "supervisor",
                             "policy-blocked: remote control is not enabled for this account; "
                             "after resolving access, run antigravity-login and /exit to retry")
                    self.notify_throttled(
                        "policy-blocked",
                        "Antigravity remote control is blocked by account policy.",
                        "notify-policy-stamp",
                    )
                while not self.stopping and not marker.exists():
                    if reason == "login-required":
                        current = credential_signature()
                        if current is not None and current != credentials:
                            emit_log("DEBUG", "supervisor", "detected updated saved OAuth credential; resuming")
                            break
                    self.pause(1)
                if marker.exists():
                    emit_log("DEBUG", "supervisor", "detected antigravity-login completion marker; resuming")
                failures, backoff = 0, self.minimum
                (STATE_DIR / "fail-streak").write_text("0")
                continue
            duration = time.monotonic() - start
            failures = failures + 1 if duration < 60 else 0
            (STATE_DIR / "fail-streak").write_text(str(failures))
            if duration >= 300:
                backoff = self.minimum
            write_state("backoff")
            emit_log("WARN", "supervisor", f"remote service exited ({code}); retrying in {backoff}s")
            self.pause(backoff)
            backoff = min(backoff * 2, self.maximum)
        write_state("stopped")


def main():
    if sys.argv[1:] == ["--health"]:
        return health()
    os.umask(0o077)
    supervisor = None
    os.chdir(os.environ.get("WORKSPACE_DIR", "/docker"))
    try:
        supervisor = Supervisor()
        signal.signal(signal.SIGTERM, supervisor.signal)
        signal.signal(signal.SIGINT, supervisor.signal)
        supervisor.run()
    except Exception as error:
        if supervisor is not None:
            supervisor.stop_child()
        write_state("fatal")
        emit_log("ERROR", "supervisor", f"fatal: {error}", stream=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
