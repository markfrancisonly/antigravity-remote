#!/usr/bin/env python3
"""Offline service fixture: no network, account, or provider binary access."""
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

work = Path(os.environ["TEST_ANTIGRAVITY_WORK"])
mode = os.environ["TEST_ANTIGRAVITY_MODE"]


def park():
    while True:
        time.sleep(0.05)


if len(sys.argv) > 1 and sys.argv[1] == "grandchild":
    number = sys.argv[2]
    (work / f"grandchild-{number}.pid").write_text(str(os.getpid()))
    if mode in ("orphan", "stubborn"):
        signal.signal(signal.SIGTERM, signal.SIG_IGN)
    else:
        def child_term(*_):
            (work / "grandchild-term").touch()
            sys.exit(0)
        signal.signal(signal.SIGTERM, child_term)
    (work / f"grandchild-{number}.ready").touch()
    park()

assert sys.argv[1:] == ["remote-control", "serve"], sys.argv
launches = work / "launches"
number = int(launches.read_text()) + 1 if launches.exists() else 1
launches.write_text(str(number))
(work / f"leader-{number}.pid").write_text(str(os.getpid()))

if mode == "auth-race" and number == 1:
    token = Path.home() / ".gemini/antigravity-cli/antigravity-oauth-token"
    token.parent.mkdir(parents=True, exist_ok=True)
    token.write_text("fixture credential saved during the rejected launch")
if mode == "auth-always" or (mode in ("auth-once", "auth-race") and number == 1):
    print("Sign-in required", flush=True)
    sys.exit(3)
if mode == "policy":
    os.write(1, b"remote control is not enabled for your account")
    sys.exit(3)
if mode == "crash":
    sys.exit(17)

if mode in ("tree", "orphan", "stubborn"):
    subprocess.Popen([sys.executable, __file__, "grandchild", str(number)])
    while not (work / f"grandchild-{number}.ready").exists():
        time.sleep(0.01)
    if mode == "orphan":
        sys.exit(17)


def leader_term(*_):
    (work / "leader-term").touch()
    sys.exit(0)


signal.signal(signal.SIGTERM, leader_term)
(work / "ready").touch()
park()
