#!/usr/bin/env python3
"""Zero-dependency PreToolUse guard for Antigravity and Claude Code.

Blocks agents from:
1. Bypassing Git commit hooks (`git commit --no-verify` or `git commit -n`).
2. Forging or deleting `.git/audit-receipts` or tampering with `.git/hooks/pre-commit`.
"""

from __future__ import annotations

import json
import re
import shlex
import sys
from typing import Any

PROTECTED_PATH_RE = re.compile(
    r"(?:^|[\s'\"=><;|&]|[/\\])\.git[/\\](?:audit-receipts|hooks[/\\]pre-commit)(?:$|[/\\]|[\s'\"|;&])"
)
SHELL_SPLIT_RE = re.compile(r"(?:&&|\|\||;|\||\n)")
# Git commit options that consume the next token as their argument (so `-m "fix -n"` is never misflagged)
COMMIT_ARG_FLAGS = {"-m", "--message", "-F", "--file", "-c", "-C", "--reuse-message", "--reedit-message", "--author", "--date", "--cleanup", "-u", "--untracked-files", "-S", "--gpg-sign", "--trailer"}


def has_git_commit_no_verify(cmd: str) -> bool:
    for segment in SHELL_SPLIT_RE.split(cmd):
        seg = segment.strip()
        if not seg or "git" not in seg or "commit" not in seg:
            continue
        try:
            tokens = shlex.split(seg, posix=True)
        except ValueError:
            tokens = seg.split()
        # Locate 'git' followed by 'commit' (allowing global git flags like `git -C dir commit`)
        git_idx = next((idx for idx, t in enumerate(tokens) if t == "git" or t.endswith("/git")), None)
        if git_idx is None:
            continue
        commit_idx = next((idx for idx in range(git_idx + 1, len(tokens)) if tokens[idx] == "commit"), None)
        if commit_idx is None:
            continue

        i = commit_idx + 1
        while i < len(tokens):
            tok = tokens[i]
            if tok == "--":
                break
            if tok == "--no-verify":
                return True
            if tok.startswith("-") and not tok.startswith("--") and len(tok) > 1:
                # Short flag cluster: e.g. `-n` or `-am` vs `-nm`
                short_chars = tok[1:]
                for pos, ch in enumerate(short_chars):
                    flag = f"-{ch}"
                    if flag == "-n":
                        return True
                    if flag in COMMIT_ARG_FLAGS:
                        # Rest of cluster (or next token if at end) is the flag's value
                        if pos == len(short_chars) - 1:
                            i += 1
                        break
            elif tok in COMMIT_ARG_FLAGS:
                i += 1  # Skip argument value
            i += 1
    return False


def inspect_violation(tool_name: str, args: dict[str, Any]) -> str | None:
    lower_tool = tool_name.lower()
    # 1. File write/edit tools targeting protected .git paths
    for key in ("Path", "path", "file_path", "TargetFile", "target_file"):
        val = args.get(key)
        if isinstance(val, str) and PROTECTED_PATH_RE.search(val):
            return f"Direct modification of protected gate path '{val}' is blocked."

    # 2. Shell command execution tools
    cmd = args.get("CommandLine") or args.get("command") or args.get("cmd")
    if isinstance(cmd, str) and ("run_command" in lower_tool or "bash" in lower_tool or lower_tool == "sh"):
        if has_git_commit_no_verify(cmd):
            return "Bypassing commit hooks with 'git commit --no-verify' / '-n' is blocked by agent-commit-gate."
        if PROTECTED_PATH_RE.search(cmd):
            return "Shell access to '.git/audit-receipts' or '.git/hooks/pre-commit' is blocked by agent-commit-gate."

    return None


def main() -> int:
    raw = sys.stdin.read().strip()
    if not raw:
        return 0
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return 0

    is_antigravity = "toolCall" in payload
    if is_antigravity:
        tc = payload.get("toolCall") or {}
        tool_name = str(tc.get("name") or "")
        tool_args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
    else:
        tool_name = str(payload.get("tool_name") or "")
        tool_args = payload.get("tool_input") if isinstance(payload.get("tool_input"), dict) else {}

    reason = inspect_violation(tool_name, tool_args)
    if reason is None:
        if is_antigravity:
            sys.stdout.write(json.dumps({"decision": "allow"}) + "\n")
        return 0

    if is_antigravity:
        # Strict protojson PreToolUseHookResult schema for Antigravity
        sys.stdout.write(json.dumps({"decision": "deny", "reason": reason}) + "\n")
        return 0

    # Claude Code PreToolUse schema + exit code 0 structured deny
    sys.stdout.write(
        json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                }
            }
        )
        + "\n"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
