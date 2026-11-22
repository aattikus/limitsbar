# LimitsBar

A tiny macOS menu bar app that shows your **Claude** and **Codex** usage limits.

```
✳ 27%  ◎ 25%
```

Click it for the details: 5-hour window, weekly window, the model-scoped weekly limit (e.g. Fable), and countdowns to each reset. Numbers turn orange at 75 % and red at 90 %.

## How it reads limits

Everything stays on your Mac. No server, no tokens spent.

- **Claude**: runs the official Claude Code CLI as `claude -p "/usage" --output-format json` and parses the text. It finds the CLI on PATH, otherwise the copy bundled with Claude.app (`~/Library/Application Support/Claude/claude-code/<newest>/…`).
- **Codex**: asks the official `codex app-server` over JSON-RPC (`account/rateLimits/read`).

It refreshes every 5 minutes and on wake. The menu also has *Refresh now* (⌘R) and *Open at login*.

## Build

Needs Xcode Command Line Tools (for `swiftc` and `/usr/bin/python3`).

```bash
./build.sh                       # builds ~/Applications/LimitsBar.app
open ~/Applications/LimitsBar.app
```

After a rebuild, quit the running copy from its menu and open it again.

## First run

- **Claude** shows "signed out" until the CLI is logged in once. Click *Sign in to Claude Code CLI…* in the menu, or run `claude auth login`.
- **Codex** needs `codex login` (ChatGPT sign-in), done once.

## Files

| File | What |
|---|---|
| `main.swift` | AppKit menu bar app (`NSStatusItem`) |
| `limits_reader.py` | Reads both providers and prints one JSON object |
| `claude_usage_agent.py`, `codex_limits.py` | Parsers from a colleague's [claude-limits-tracker](#credits) Mac agent, used unchanged |
| `build.sh` | Compiles and bundles the `.app`, ad-hoc signed |

## Credits

The `/usage` parser and the Codex rate-limit parser come from a colleague's *claude-limits-tracker* project. `limits_reader.py` swaps its Codex app-server reader for a thread-based one: the original `select()` on a buffered text pipe times out.
