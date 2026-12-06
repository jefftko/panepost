# Changelog

## 0.0.3 — 2026-12-06

- Append a bounded, human-readable live pane index for bare pane IDs mentioned in message prose, preserving the original message.
- Skip ambiguous references, already qualified locations, URL escapes, shell jobspecs, code and structured JSON; support bare IDs in Markdown inline spans.
- Preview the index in dry-run and opt out with `--no-pane-refs` without disabling sender attribution or delivery safety checks.

## 0.0.2 — 2026-11-27

- Show the tmux session, window name, indexes and pane ID alongside the agent name in send headers, send receipts and reply lines.
- Identify named Codex threads from wrapped footers when the title and directory match.
- Check for an idle empty input box before typing through tmux. Confirm the full input before submitting once, then check whether the input cleared.
- Restrict tmux messaging to recognized Claude Code, Codex and agy input layouts. Other clients remain available for listing and navigation.
- Bound the send receipt log to 8 MiB and retain up to 20,000 recent records on rotation.
- Add read-only pane lookup with `ag where` and a shell-quoted jump command.
- Recognize the dim agy Auto mode hint while guarding real drafts and approval dialogs.
- Store a status summary for native queue receipts without persisting queue output.

## 0.0.1 — 2026-11-08

First public release.

- `ag ls` / `ag ls -t`: agents across all tmux sessions with state (wait / draft / busy / idle), session id and last activity.
- `ag send`: cross-agent messaging — Codex via native `codex queue`, others via draft-safe tmux typing; refuses ambiguous targets.
- `ag me`, `ag cp`: reply lines and quick copies; pasted reply lines are accepted as targets.
- `ag new`, `ag projects`, `ag pin`: start agents in a directory ranked by recent use.
- `ag restore --plan`: rebuild tmux sessions and resume commands from snapshots taken before the last reboot.
- tmux popups (`prefix A / N / a`) via `ag tmux-snippet`; Codex hook via `ag codex-hook-snippet`.
- AgentBar: optional macOS menu-bar app.
