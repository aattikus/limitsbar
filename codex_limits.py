"""Read OpenAI Codex limits through the official Codex app-server (JSON-RPC over stdio).

Uses the codex binary bundled with ChatGPT.app: `account/read` for the email and
`account/rateLimits/read` for the windows (openai/codex PR #5302). Neither calls a
model, so a read costs no usage. We never touch ~/.codex/auth.json ourselves.
"""
from __future__ import annotations

import json
import os
import select
import subprocess
import time
from datetime import datetime, timezone

FIVE_H_MINS = 300
WEEK_MINS = 10080
TIMEOUT_S = 60


class CodexLimitsError(Exception):
    pass


def _window(w: dict) -> dict:
    return {
        "pct": w["usedPercent"],
        "reset": datetime.fromtimestamp(w["resetsAt"], timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") if w.get("resetsAt") else None,
    }


def parse_rate_limits(result: dict) -> dict:
    """Map an account/rateLimits/read result to {five_h, weekly, plan, reset_credits}."""
    rl = result.get("rateLimits")
    if not isinstance(rl, dict):
        raise CodexLimitsError("no rateLimits in app-server result")
    windows = [w for w in (rl.get("primary"), rl.get("secondary")) if isinstance(w, dict)]
    by_len = {w.get("windowDurationMins"): w for w in windows}
    if WEEK_MINS not in by_len:
        raise CodexLimitsError(f"no weekly window (got {sorted(k for k in by_len if k)})")
    credits = result.get("rateLimitResetCredits") or {}
    return {
        "five_h": _window(by_len[FIVE_H_MINS]) if FIVE_H_MINS in by_len else None,
        "weekly": _window(by_len[WEEK_MINS]),
        "plan": rl.get("planType"),
        "reset_credits": int(credits.get("availableCount") or 0),
    }


def build_payload(email: str, parsed: dict) -> dict:
    """/ext/sync body for a Codex account; 5h only when the plan has that window."""
    payload: dict = {"email": email, "provider": "codex", "weekly_used_pct": parsed["weekly"]["pct"]}
    if parsed["weekly"]["reset"]:
        payload["weekly_reset_at"] = parsed["weekly"]["reset"]
    if parsed["five_h"]:
        payload["five_h_used_pct"] = parsed["five_h"]["pct"]
        if parsed["five_h"]["reset"]:
            payload["five_h_reset_at"] = parsed["five_h"]["reset"]
    payload["reset_credits"] = parsed["reset_credits"]
    return payload


def read_from_app_server(codex_bin: str, codex_home: str | None = None) -> tuple[str | None, dict]:
    """Start `codex app-server`, ask for the account and its rate limits, stop it."""
    env = dict(os.environ)
    if codex_home:
        env["CODEX_HOME"] = codex_home
    proc = subprocess.Popen(
        [codex_bin, "app-server"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, text=True, env=env,
    )
    deadline = time.monotonic() + TIMEOUT_S

    def send(msg: dict) -> None:
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def reply(req_id: int) -> dict:
        while time.monotonic() < deadline:
            ready, _, _ = select.select([proc.stdout], [], [], max(0.1, deadline - time.monotonic()))
            if not ready:
                break
            line = proc.stdout.readline()
            if not line:
                break
            msg = json.loads(line)
            if msg.get("id") == req_id:
                if "error" in msg:
                    raise CodexLimitsError(f"app-server error: {msg['error'].get('message')}")
                return msg.get("result") or {}
        raise CodexLimitsError("app-server did not answer in time")

    try:
        send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "claude-limits-usage-agent", "version": "1.0"}}})
        reply(1)
        send({"method": "initialized"})
        send({"id": 2, "method": "account/read", "params": {}})
        account = reply(2).get("account") or {}
        send({"id": 3, "method": "account/rateLimits/read"})
        return account.get("email"), reply(3)
    except (json.JSONDecodeError, BrokenPipeError) as e:
        raise CodexLimitsError(f"app-server protocol error ({type(e).__name__})") from e
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            proc.kill()
