#!/usr/bin/env python3
"""Read Claude and Codex limits locally and print one JSON object.

Reuses the colleague's parsers (claude_usage_agent.parse_usage, codex_limits.parse_rate_limits).
Nothing is sent anywhere: both reads go through the official CLIs on this Mac and cost 0 tokens.
"""
from __future__ import annotations

import glob
import json
import os
import queue
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import claude_usage_agent as cua
import codex_limits

WORK_DIR = Path.home() / ".local/share/limits-menubar"
CODEX_BIN = os.path.expanduser("~/.local/bin/codex")


def claude_bin() -> str | None:
    """Newest Claude Code binary: PATH install first, else the one bundled with Claude.app."""
    for p in (os.path.expanduser("~/.local/bin/claude"), "/opt/homebrew/bin/claude", "/usr/local/bin/claude"):
        if os.access(p, os.X_OK):
            return p
    found = glob.glob(os.path.expanduser(
        "~/Library/Application Support/Claude/claude-code/*/*/claude.app/Contents/MacOS/claude"))

    def ver(p: str) -> tuple:
        try:
            return tuple(int(x) for x in p.split("/claude-code/")[1].split("/")[0].split("."))
        except ValueError:
            return (0,)
    return max(found, key=ver) if found else None


def clean_env() -> dict:
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("CLAUDE_CODE_", "CLAUDECODE")) and k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "CLAUDE_CONFIG_DIR")}
    return env


def read_claude() -> dict:
    b = claude_bin()
    if not b:
        return {"error": "Claude Code CLI not found"}
    env = clean_env()
    try:
        st = subprocess.run([b, "auth", "status", "--json"], cwd=WORK_DIR, env=env, capture_output=True,
                            text=True, timeout=30, stdin=subprocess.DEVNULL)
        status = json.loads(st.stdout)
        if not status.get("loggedIn"):
            return {"error": "signed out", "login_hint": f"\"{b}\" auth login"}
        proc = subprocess.run([b, "-p", "/usage", "--output-format", "json"], cwd=WORK_DIR, env=env,
                              capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
        parsed = cua.parse_usage(cua.result_text(proc.stdout), datetime.now(timezone.utc))
    except Exception as e:  # noqa: BLE001 - shown in the menu, never crash
        return {"error": f"{type(e).__name__}: {e}"[:200]}
    out = {"five_h": parsed["five_h"], "weekly": parsed["weekly"]}
    if parsed["third"]:
        out["third"] = parsed["third"]
    return out


def codex_rate_limits() -> dict:
    """Like codex_limits.read_from_app_server, but with a reader thread.

    The original uses select() on a buffered text pipe, which misses lines already in
    Python's buffer and times out on this Mac.
    """
    proc = subprocess.Popen([CODEX_BIN, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, cwd=WORK_DIR)
    lines: queue.Queue = queue.Queue()
    threading.Thread(target=lambda: [lines.put(l) for l in proc.stdout], daemon=True).start()
    deadline = time.monotonic() + 45

    def send(msg: dict) -> None:
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def reply(req_id: int) -> dict:
        while (left := deadline - time.monotonic()) > 0:
            try:
                msg = json.loads(lines.get(timeout=left))
            except queue.Empty:
                break
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise codex_limits.CodexLimitsError(msg["error"].get("message"))
                return msg.get("result") or {}
        raise codex_limits.CodexLimitsError("app-server did not answer in time")

    try:
        send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "limits-menubar", "version": "1.0"}}})
        reply(1)
        send({"method": "initialized"})
        send({"id": 2, "method": "account/rateLimits/read"})
        return reply(2)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()


def read_codex() -> dict:
    if not os.access(CODEX_BIN, os.X_OK):
        return {"error": "Codex CLI not found"}
    try:
        p = codex_limits.parse_rate_limits(codex_rate_limits())
    except Exception as e:  # noqa: BLE001
        return {"error": f"{type(e).__name__}: {e}"[:200]}
    out = {"weekly": p["weekly"], "plan": p["plan"]}
    if p["five_h"]:
        out["five_h"] = p["five_h"]
    return out


def main() -> None:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    result: dict = {}
    threads = [threading.Thread(target=lambda k=k, f=f: result.__setitem__(k, f()))
               for k, f in (("claude", read_claude), ("codex", read_codex))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    result["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    print(json.dumps(result))


if __name__ == "__main__":
    main()
