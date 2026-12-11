#!/usr/bin/env python3
"""Mac agent: official `claude -p "/usage"` per account -> tracker /ext/sync.

Why this path: it is Anthropic's own documented way to read limits from a script
("send /usage as a prompt", Agent SDK docs). The unmodified Claude Code binary runs
under each person's own login; it makes no model request (0 tokens) and opens no
5-hour window. We never touch OAuth tokens, Keychain items or Anthropic endpoints
ourselves. Only the resulting percentages leave the Mac.

Config: ~/.local/share/claude-usage-agent/config.json (chmod 600, outside the vault):
  {"base_url": "https://limits.example.com", "claude_bin": "/Users/.../.local/bin/claude",
   "accounts": [{"email": "...", "config_dir": "/Users/.../.claude-bob", "device_token": "..."}]}
Log: ~/Library/Logs/claude-usage-agent.log. Scheduled by com.claude-limits.usage-agent.plist.

Broken sync: a logged-out folder answers /usage with "Total cost: $0.0000" and exit 0
(2026-11-06, five silent days). So every run asks `claude auth status` first (local,
~0.2 s): logged out or another account in the folder is reported to /ext/sync-broken
at once; any other failure after FAILING_AFTER runs in a row (state.json). The server
makes sure the admins hear it once per incident. A run that cannot reach our own
/health is skipped like a run on a sleeping Mac: offline is not a broken sync.
"""
from __future__ import annotations

import getpass
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import codex_limits

HOME_DIR = Path.home() / ".local/share/claude-usage-agent"
CONFIG_PATH = HOME_DIR / "config.json"
STATE_PATH = HOME_DIR / "state.json"
LOG_PATH = Path.home() / "Library/Logs/claude-usage-agent.log"
LOG_MAX_BYTES = 512 * 1024
USER_AGENT = "claude-limits-usage-agent/1.0"
CLI_TIMEOUT_S = 120
AUTH_TIMEOUT_S = 30
HEALTH_TIMEOUT_S = 10
# Consecutive failed runs before an unexplained failure is news: 15 min at one run per 5 min.
FAILING_AFTER = 3
DETAIL_MAX = 300

MONTHS = {m: i for i, m in enumerate(("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"), 1)}
RESET_RE = re.compile(
    r"^(?:(?P<mon>[A-Z][a-z]{2}) (?P<day>\d{1,2}) at )?(?P<h>\d{1,2})(?::(?P<m>\d{2}))?(?P<ampm>am|pm) \((?P<tz>[^)]+)\)$"
)
# Since CLI 2.1.34x /usage puts extra segments between "used" and "resets"
# ("· 4h 20m of 5h ·", "· day 6 of 7 ·"), so skip any segments before "resets".
LINE_RE = re.compile(r"^Current (?P<kind>session|week \((?P<scope>[^)]+)\)): (?P<pct>\d+(?:\.\d+)?)% used(?:.*? · resets (?P<reset>.+)|.*)$")


class UsageParseError(Exception):
    pass


def log(line: str) -> None:
    ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
    try:
        if LOG_PATH.exists() and LOG_PATH.stat().st_size > LOG_MAX_BYTES:
            LOG_PATH.write_text("")
        with LOG_PATH.open("a") as f:
            f.write(f"{ts} {line}\n")
    except OSError:
        pass
    print(line)


def _iso_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_reset(text: str, now: datetime) -> str | None:
    """'Nov 2 at 4:59pm (Europe/Kiev)' -> ISO UTC; None if the format is unknown."""
    m = RESET_RE.match(text.strip())
    if not m:
        return None
    try:
        tz = ZoneInfo(m["tz"])
    except Exception:
        return None
    hour = int(m["h"]) % 12 + (12 if m["ampm"] == "pm" else 0)
    minute = int(m["m"] or 0)
    local_now = now.astimezone(tz)
    if m["mon"]:
        month, day = MONTHS.get(m["mon"]), int(m["day"])
        if month is None:
            return None
        # No year in the text: pick the one that puts the reset nearest to now.
        candidates = [datetime(local_now.year + dy, month, day, hour, minute, tzinfo=tz) for dy in (-1, 0, 1)]
        dt = min(candidates, key=lambda c: abs((c - local_now).total_seconds()))
    else:
        dt = local_now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if dt < local_now:
            dt += timedelta(days=1)
    # /usage floors the display: resets land at hh:mm:59.x (printed hh:mm) or exactly on the hour.
    if minute != 0:
        dt += timedelta(minutes=1)
    return _iso_utc(dt)


def parse_usage(text: str, now: datetime) -> dict:
    """Pull 5h, weekly and the first model-scoped weekly limit out of /usage text."""
    five_h = weekly = third = None
    for raw in text.splitlines():
        m = LINE_RE.match(raw.strip())
        if not m:
            continue
        pct = float(m["pct"])
        pct = int(pct) if pct.is_integer() else pct
        entry = {"pct": pct, "reset": parse_reset(m["reset"], now) if m["reset"] else None}
        if m["kind"] == "session":
            five_h = entry
        elif m["scope"] == "all models":
            weekly = entry
        elif third is None:
            third = {**entry, "label": m["scope"]}
    if five_h is None or weekly is None:
        raise UsageParseError("no 'Current session' / 'Current week (all models)' lines")
    return {"five_h": five_h, "weekly": weekly, "third": third}


def build_payload(email: str, parsed: dict) -> dict:
    payload: dict = {
        "email": email,
        "five_h_used_pct": parsed["five_h"]["pct"],
        "weekly_used_pct": parsed["weekly"]["pct"],
    }
    if parsed["five_h"]["reset"]:
        payload["five_h_reset_at"] = parsed["five_h"]["reset"]
    if parsed["weekly"]["reset"]:
        payload["weekly_reset_at"] = parsed["weekly"]["reset"]
    third = parsed["third"]
    if third:
        payload["claude_design_used_pct"] = third["pct"]
        if third["reset"]:
            payload["claude_design_reset_at"] = third["reset"]
        payload["third_limit_label"] = third["label"][:64]
    return payload


def result_text(raw: str) -> str:
    try:
        data = json.loads(raw)
        return data["result"]
    except (json.JSONDecodeError, KeyError, TypeError) as e:
        raise UsageParseError(f"CLI output is not a result JSON ({type(e).__name__})") from e


def child_env(config_dir: str, base: dict) -> dict:
    """Run the CLI on the account's own login: drop env tokens that would override it."""
    env = {k: v for k, v in base.items() if k not in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    env["CLAUDE_CONFIG_DIR"] = config_dir
    return env


def run_usage(claude_bin: str, config_dir: str) -> str:
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    proc = subprocess.run(
        [claude_bin, "-p", "/usage", "--output-format", "json"],
        cwd=HOME_DIR,  # neutral folder: no project hooks or MCP servers
        env=child_env(config_dir, dict(os.environ)),
        capture_output=True,
        text=True,
        timeout=CLI_TIMEOUT_S,
        stdin=subprocess.DEVNULL,
    )
    return proc.stdout


def auth_status(claude_bin: str, config_dir: str) -> dict | None:
    """`claude auth status --json` for the folder; None if it cannot be read.

    Logged out prints {"loggedIn": false, ...} with exit 1, so stdout is read whatever the code.
    """
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    try:
        proc = subprocess.run(
            [claude_bin, "auth", "status", "--json"],
            cwd=HOME_DIR,
            env=child_env(config_dir, dict(os.environ)),
            capture_output=True,
            text=True,
            timeout=AUTH_TIMEOUT_S,
            stdin=subprocess.DEVNULL,
        )
        data = json.loads(proc.stdout)
    except (subprocess.TimeoutExpired, OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def post_json(url: str, body: dict, bearer: str | None = None) -> tuple[int, dict]:
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as res:
            return res.status, json.loads(res.read().decode() or "{}")
    except urllib.error.HTTPError as e:
        return e.code, {}
    except (urllib.error.URLError, TimeoutError) as e:
        log(f"http: {type(e).__name__}")
        return 0, {}


def server_reachable(base_url: str) -> bool:
    """Our own server answers /health. If not, the Mac is offline (or the server is down)
    and nothing this run finds could reach the admins anyway."""
    req = urllib.request.Request(f"{base_url}/health", headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=HEALTH_TIMEOUT_S) as res:
            return 200 <= res.status < 300
    except OSError:  # URLError, HTTPError, timeouts and TLS errors are all OSError
        return False


def read_config() -> dict:
    return json.loads(CONFIG_PATH.read_text())


def write_config(cfg: dict) -> None:
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    os.chmod(HOME_DIR, 0o700)
    tmp = CONFIG_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(CONFIG_PATH)


def load_state() -> dict:
    """Consecutive failed runs per account; a missing or broken file starts clean."""
    try:
        data = json.loads(STATE_PATH.read_text())
    except (OSError, json.JSONDecodeError):
        return {"failures": {}}
    if not isinstance(data, dict) or not isinstance(data.get("failures"), dict):
        return {"failures": {}}
    return data


def save_state(state: dict) -> None:
    HOME_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    os.chmod(tmp, 0o600)
    tmp.replace(STATE_PATH)


def broken_signal(reason: str | None, failures: int) -> str | None:
    """Logged out / another account are certain at once; anything else only as a streak."""
    if reason in ("logged_out", "wrong_account"):
        return reason
    return "failing" if failures >= FAILING_AFTER else None


def report_broken(cfg: dict, acc: dict, reason: str, detail: str | None, dry_run: bool) -> None:
    """Tell the server; it decides whether the admins hear it. Never fails the run."""
    email = acc["email"]
    body: dict = {"email": email, "reason": reason}
    if detail:
        body["detail"] = detail[:DETAIL_MAX]
    if acc.get("kind") == "codex":
        body["provider"] = "codex"
    elif acc.get("config_dir"):
        body["config_dir"] = acc["config_dir"]
    if dry_run:
        log(f"{email}: dry-run would report sync-broken {reason}")
        return
    try:
        status, res = post_json(f"{cfg['base_url']}/ext/sync-broken", body, acc["device_token"])
    except Exception as e:  # a failed report must not stop the other accounts
        log(f"{email}: sync-broken {reason} report FAILED ({type(e).__name__})")
        return
    if 200 <= status < 300:
        log(f"{email}: sync-broken {reason} reported, notified={res.get('notified')}")
    else:
        log(f"{email}: sync-broken {reason} report FAILED http-{status}")


def note_failure(cfg: dict, acc: dict, state: dict, dry_run: bool, reason: str | None, detail: str | None) -> bool:
    """Count a failed read and report it when it is news. Returns False for the run result."""
    key = acc["email"].lower()
    failures = state.setdefault("failures", {})
    failures[key] = failures.get(key, 0) + 1
    signal = broken_signal(reason, failures[key])
    if signal:
        report_broken(cfg, acc, signal, detail, dry_run)
    return False


def post_sync(cfg: dict, acc: dict, state: dict, dry_run: bool, payload: dict, summary: str) -> bool:
    email = acc["email"]
    if dry_run:
        log(f"{email}: dry-run {summary}")
        return True
    status, _ = post_json(f"{cfg['base_url']}/ext/sync", payload, acc["device_token"])
    ok = 200 <= status < 300
    if ok:
        # Only a sync that landed ends a failure streak; a server error says nothing about the folder.
        state.setdefault("failures", {}).pop(email.lower(), None)
    log(f"{email}: {'synced' if ok else f'sync FAILED http-{status}'} {summary}")
    return ok


def sync_account(cfg: dict, acc: dict, dry_run: bool, state: dict) -> bool:
    email = acc["email"]
    status = auth_status(cfg["claude_bin"], acc["config_dir"])
    if status is None:
        log(f"{email}: claude auth status unreadable, trying /usage anyway")
    elif status.get("loggedIn") is False:
        log(f"{email}: folder {acc['config_dir']} is logged out")
        return note_failure(cfg, acc, state, dry_run, "logged_out", None)
    elif status.get("email") and status["email"].lower() != email.lower():
        # Another account in the folder: its numbers must never land on this card.
        log(f"{email}: folder is signed in as {status['email']}, not posting its numbers")
        return note_failure(cfg, acc, state, dry_run, "wrong_account", status["email"])
    try:
        parsed = parse_usage(result_text(run_usage(cfg["claude_bin"], acc["config_dir"])), datetime.now(timezone.utc))
    except subprocess.TimeoutExpired:
        log(f"{email}: claude /usage timed out")
        return note_failure(cfg, acc, state, dry_run, None, "claude /usage timed out")
    except UsageParseError as e:
        log(f"{email}: no limits in /usage ({e})")
        return note_failure(cfg, acc, state, dry_run, None, f"no limits in /usage: {e}")
    payload = build_payload(email, parsed)
    summary = f"h5={payload['five_h_used_pct']} wk={payload['weekly_used_pct']} third={payload.get('claude_design_used_pct', '-')}"
    return post_sync(cfg, acc, state, dry_run, payload, summary)


def sync_codex_account(cfg: dict, acc: dict, dry_run: bool, state: dict) -> bool:
    email = acc["email"]
    try:
        seen_email, result = codex_limits.read_from_app_server(acc["codex_bin"], acc.get("codex_home"))
    except codex_limits.CodexLimitsError as e:
        log(f"{email}: codex limits unavailable ({e})")
        return note_failure(cfg, acc, state, dry_run, None, f"codex limits unavailable: {e}")
    if seen_email and seen_email.lower() != email.lower():
        # Checked before parsing: another account's plan may lack the windows we parse.
        log(f"{email}: codex is signed in as another account, skipping")
        return note_failure(cfg, acc, state, dry_run, "wrong_account", seen_email)
    try:
        parsed = codex_limits.parse_rate_limits(result)
    except codex_limits.CodexLimitsError as e:
        log(f"{email}: codex limits unavailable ({e})")
        return note_failure(cfg, acc, state, dry_run, None, f"codex limits unavailable: {e}")
    payload = codex_limits.build_payload(email, parsed)
    summary = f"codex h5={payload.get('five_h_used_pct', '-')} wk={payload['weekly_used_pct']} resets={payload['reset_credits']}"
    return post_sync(cfg, acc, state, dry_run, payload, summary)


def run_account(cfg: dict, acc: dict, dry_run: bool, state: dict) -> bool:
    """One account's crash (e.g. no `claude` binary mid-update) is a failure like any other."""
    sync = sync_codex_account if acc.get("kind") == "codex" else sync_account
    try:
        return sync(cfg, acc, dry_run, state)
    except Exception as e:  # never stop the other accounts or lose the streaks in state.json
        log(f"{acc['email']}: agent error {type(e).__name__}: {e}")
        return note_failure(cfg, acc, state, dry_run, None, f"agent error {type(e).__name__}: {e}")


def enroll(email: str, config_dir: str, codex_bin: str | None = None) -> int:
    """Swap a one-time /enroll JWT (pasted on stdin, never echoed) for a device token."""
    cfg = read_config() if CONFIG_PATH.exists() else {"base_url": "https://limits.example.com", "accounts": []}
    cfg.setdefault("claude_bin", str(Path.home() / ".local/bin/claude"))
    jwt = getpass.getpass(f"Enrollment token for {email} (from /enroll in the bot): ").strip()
    status, body = post_json(f"{cfg['base_url']}/ext/enroll", {"enrollment_token": jwt})
    if status != 200 or not body.get("device_token"):
        print(f"enroll failed: HTTP {status}")
        return 1
    if body.get("email") and body["email"].lower() != email.lower():
        print(f"enroll refused: token is for {body['email']}, not {email}")
        return 1
    accounts = [a for a in cfg["accounts"] if a["email"].lower() != email.lower()]
    entry = {"email": email, "device_token": body["device_token"]}
    entry.update({"kind": "codex", "codex_bin": codex_bin} if codex_bin else {"config_dir": config_dir})
    accounts.append(entry)
    cfg["accounts"] = accounts
    write_config(cfg)
    print(f"enrolled {email} (account {body.get('account_id')}), config saved")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) >= 4 and argv[1] == "--enroll":
        return enroll(argv[2], argv[3])
    if len(argv) >= 4 and argv[1] == "--enroll-codex":
        return enroll(argv[2], "", codex_bin=argv[3])
    try:
        cfg = read_config()
    except (OSError, json.JSONDecodeError) as e:
        log(f"config: missing/invalid ({type(e).__name__}) — see scripts/usage-agent/README.md")
        return 1
    dry_run = "--dry-run" in argv
    # Offline counts like asleep: no reads, no counters, no messages (2026-11-12, Wi-Fi off
    # for 17 min turned Codex app-server timeouts into a DM about nothing to fix).
    if not dry_run and not server_reachable(cfg["base_url"]):
        log(f"offline: {cfg['base_url']}/health unreachable, run skipped")
        return 2
    state = load_state()
    results = [run_account(cfg, acc, dry_run, state) for acc in cfg.get("accounts", [])]
    if not dry_run:
        save_state(state)
    return 0 if all(results) else 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
