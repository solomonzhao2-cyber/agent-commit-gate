#!/usr/bin/env python3
"""agent-commit-gate: Staged-blob SHA-256 clean-context review gate for Git commits."""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any

AGY_MAX_PROMPT_BYTES = 512 * 1024  # Leave ~500KB env headroom under macOS 1MB ARG_MAX
VERDICT_RE = re.compile(r"^\s*VERDICT:\s*(PASS|REJECT)\s*$", re.IGNORECASE)
STRIPPED_ENV_KEYS = {"GITHUB_TOKEN", "GH_TOKEN", "GITLAB_TOKEN"}

VERDICT_FOOTER = (
    "\n\n---\n"
    "Review ONLY the staged file content above against the criteria.\n"
    "Be concise and cite exact line numbers for any blocking defect.\n"
    "Your final non-empty line MUST be exactly one of:\n"
    "VERDICT: PASS\n"
    "VERDICT: REJECT\n"
)

PRE_COMMIT_SH = """#!/bin/sh
# Auto-installed by agent-commit-gate (POSIX LF, cross-platform python3/python lookup)
set -e
REPO_ROOT="$(git rev-parse --show-toplevel)"
PY="$(command -v python3 || command -v python || true)"
if [ -z "$PY" ]; then
  echo "[agent-commit-gate] ERROR: Neither python3 nor python found on PATH." >&2
  exit 1
fi
exec "$PY" "$REPO_ROOT/scripts/audit_gate.py" verify
"""


def git_bytes(repo_root: pathlib.Path, args: list[str]) -> bytes:
    res = subprocess.run(
        ["git", "-c", "core.quotePath=false", *args],
        cwd=repo_root,
        capture_output=True,
        check=True,
    )
    return res.stdout


def find_repo_root(start: pathlib.Path | None = None) -> pathlib.Path:
    out = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        cwd=start or pathlib.Path.cwd(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    return pathlib.Path(out)


def find_git_dir(repo_root: pathlib.Path) -> pathlib.Path:
    out = subprocess.run(
        ["git", "rev-parse", "--git-dir"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    p = pathlib.Path(out)
    return p if p.is_absolute() else (repo_root / p).resolve()


def staged_paths(repo_root: pathlib.Path) -> list[str]:
    raw = git_bytes(repo_root, ["diff", "--cached", "--name-only", "--diff-filter=ACM"])
    return [line.strip() for line in raw.decode("utf-8", errors="surrogateescape").splitlines() if line.strip()]


def staged_blob(repo_root: pathlib.Path, rel_path: str) -> bytes:
    return git_bytes(repo_root, ["show", f":{rel_path}"])


def glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile POSIX glob (supporting **/, **, *, ?) consistently across Python 3.10+."""
    pat = pattern.replace("\\", "/").lstrip("/")
    i, n = 0, len(pat)
    out = ["^"]
    while i < n:
        if pat[i : i + 3] == "**/":
            out.append("(?:.+/|)")
            i += 3
        elif pat[i : i + 2] == "**":
            out.append(".*")
            i += 2
        elif pat[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pat[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pat[i]))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def match_rule(rel_path: str, rules: list[dict[str, Any]]) -> dict[str, Any] | None:
    norm = rel_path.replace("\\", "/")
    for rule in rules:
        excludes = [glob_to_regex(g) for g in rule.get("exclude_globs", [])]
        if any(rx.match(norm) for rx in excludes):
            continue
        includes = [glob_to_regex(g) for g in rule.get("globs", [])]
        if any(rx.match(norm) for rx in includes):
            return rule
    return None


def rule_fingerprint(rule: dict[str, Any]) -> str:
    relevant = {
        "name": rule.get("name", ""),
        "static_check": rule.get("static_check"),
        "reviewer": rule.get("reviewer", "claude"),
        "reviewer_cmd": rule.get("reviewer_cmd"),
        "model": rule.get("model"),
        "prompt": rule.get("prompt", ""),
        "context_files": rule.get("context_files", []),
    }
    encoded = json.dumps(relevant, sort_keys=True, ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def compute_receipt_id(rule_name: str, rel_path: str, blob_sha256: str, rule_sha256: str) -> str:
    raw = f"{rule_name}\0{rel_path}\0{blob_sha256}\0{rule_sha256}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def receipts_dir(repo_root: pathlib.Path) -> pathlib.Path:
    return find_git_dir(repo_root) / "audit-receipts"


def has_valid_receipt(repo_root: pathlib.Path, rule: dict[str, Any], rel_path: str, blob_bytes: bytes) -> tuple[bool, str, str]:
    b_sha = hashlib.sha256(blob_bytes).hexdigest()
    r_sha = rule_fingerprint(rule)
    r_name = rule.get("name", "default")
    rid = compute_receipt_id(r_name, rel_path, b_sha, r_sha)
    rpath = receipts_dir(repo_root) / f"{rid}.json"
    if not rpath.is_file():
        return False, rid, b_sha
    try:
        data = json.loads(rpath.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False, rid, b_sha
    ok = (
        data.get("verdict") == "PASS"
        and data.get("path") == rel_path
        and data.get("blob_sha256") == b_sha
        and data.get("rule_sha256") == r_sha
    )
    return ok, rid, b_sha


def parse_verdict(output: str) -> str | None:
    lines = [ln.strip() for ln in output.splitlines() if ln.strip()]
    if not lines:
        return None
    # Check final non-empty line first (strict contract); also scan trailing 5 lines for safety if trailing fence exists
    for candidate in reversed(lines[-5:]):
        cleaned = candidate.strip("`* ")
        m = VERDICT_RE.match(cleaned)
        if m:
            return m.group(1).upper()
    return None


def build_prompt(repo_root: pathlib.Path, rule: dict[str, Any], rel_path: str, blob_bytes: bytes) -> str:
    criteria = rule.get("prompt") or "Check for correctness bugs, security flaws, broken invariants, and regressions."
    parts = [
        "You are an independent, zero-context read-only auditor.",
        f"Rule: {rule.get('name', 'default')}",
        f"Review Criteria:\n{criteria}",
    ]
    for ctx_rel in rule.get("context_files", []):
        ctx_path = (repo_root / ctx_rel).resolve()
        if repo_root.resolve() in ctx_path.parents and ctx_path.is_file():
            ctx_text = ctx_path.read_text(encoding="utf-8", errors="replace")[:32768]
            parts.append(f"Reference Context ({ctx_rel}):\n```\n{ctx_text}\n```")

    numbered = "\n".join(
        f"{idx:4d} | {line}"
        for idx, line in enumerate(blob_bytes.decode("utf-8", errors="replace").splitlines(), 1)
    )
    parts.append(f"Staged File Under Review ({rel_path}):\n```\n{numbered}\n```{VERDICT_FOOTER}")
    return "\n\n".join(parts)


def clean_child_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in STRIPPED_ENV_KEYS}


def run_static_check(
    repo_root: pathlib.Path, cmd_template: list[str], staged_temp_file: pathlib.Path, rel_path: str
) -> tuple[bool, str]:
    cmd = [
        token.replace("{python}", sys.executable)
        .replace("{staged_file}", str(staged_temp_file))
        .replace("{repo_path}", rel_path)
        for token in cmd_template
    ]
    res = subprocess.run(cmd, cwd=repo_root, capture_output=True, text=True, env=clean_child_env())
    combined = (res.stdout + ("\n" + res.stderr if res.stderr else "")).strip()
    return res.returncode == 0, combined


def run_clean_reviewer(
    rule: dict[str, Any], prompt: str, staged_temp_file: pathlib.Path, rel_path: str
) -> tuple[bool, str]:
    preset = rule.get("reviewer", "claude")
    timeout_sec = int(rule.get("timeout_sec", 180))
    model = rule.get("model")

    with tempfile.TemporaryDirectory(prefix="commit-gate-clean-cwd-") as empty_cwd:
        stdin_text: str | None = None
        if preset == "claude":
            cmd = ["claude", "-p", "--safe-mode", "--no-session-persistence", "--tools", ""]
            if model:
                cmd.extend(["--model", str(model)])
            stdin_text = prompt
        elif preset == "agy":
            if len(prompt.encode("utf-8")) > AGY_MAX_PROMPT_BYTES:
                return (
                    False,
                    f"Staged file prompt ({len(prompt.encode('utf-8'))} bytes) exceeds 512KB agy argv safety limit. "
                    "Split large changes into smaller commits or use the 'claude' stdin preset.",
                )
            cmd = ["agy", "--mode", "plan", "--sandbox", "--disable-slash-commands", "--output-format", "text"]
            if model:
                cmd.extend(["--model", str(model)])
            cmd.append(f"--print={prompt}")
        elif preset == "custom":
            raw_cmd = rule.get("reviewer_cmd")
            if not isinstance(raw_cmd, list) or not raw_cmd:
                return False, "Rule uses reviewer='custom' but 'reviewer_cmd' (non-empty list) is missing."
            uses_inline_prompt = any("{prompt}" in tok for tok in raw_cmd)
            if uses_inline_prompt and len(prompt.encode("utf-8")) > AGY_MAX_PROMPT_BYTES:
                return False, "Inline {prompt} exceeds 512KB argv safety limit; omit {prompt} to read prompt via stdin."
            cmd = [
                tok.replace("{python}", sys.executable)
                .replace("{staged_file}", str(staged_temp_file))
                .replace("{repo_path}", rel_path)
                .replace("{prompt}", prompt)
                for tok in raw_cmd
            ]
            if not uses_inline_prompt:
                stdin_text = prompt
        else:
            return False, f"Unknown reviewer preset '{preset}' (expected 'claude', 'agy', or 'custom')."

        try:
            res = subprocess.run(
                cmd,
                input=stdin_text,
                cwd=empty_cwd,
                capture_output=True,
                text=True,
                timeout=timeout_sec,
                env=clean_child_env(),
            )
        except FileNotFoundError:
            return False, f"Reviewer binary not found on PATH: {cmd[0]}"
        except subprocess.TimeoutExpired:
            return False, f"Reviewer timed out after {timeout_sec}s"

        output = res.stdout.strip()
        if res.returncode != 0:
            err_tail = (res.stderr or res.stdout).strip()[-400:]
            return False, f"Reviewer exited with code {res.returncode}: {err_tail}"

        verdict = parse_verdict(output)
        if verdict == "PASS":
            return True, output
        if verdict == "REJECT":
            return False, output
        return False, f"Reviewer output missing trailing 'VERDICT: PASS' or 'VERDICT: REJECT':\n{output[-500:]}"


def load_config(repo_root: pathlib.Path, config_arg: str | None) -> dict[str, Any]:
    cfg_path = pathlib.Path(config_arg) if config_arg else (repo_root / ".audit-gate.json")
    if not cfg_path.is_file():
        raise SystemExit(f"[agent-commit-gate] Config not found: {cfg_path}")
    data = json.loads(cfg_path.read_text(encoding="utf-8"))
    if not isinstance(data.get("rules"), list) or not data["rules"]:
        raise SystemExit(f"[agent-commit-gate] '{cfg_path}' must define a non-empty 'rules' list.")
    return data


def cmd_review(repo_root: pathlib.Path, cfg: dict[str, Any], targets: list[str], force: bool) -> int:
    all_staged = staged_paths(repo_root)
    if not all_staged:
        print("[agent-commit-gate] No staged files found (run 'git add <files>' first).")
        return 0

    staged_set = set(all_staged)
    if targets:
        norm_targets = [t.replace("\\", "/").lstrip("./") for t in targets]
        unstaged = [t for t in norm_targets if t not in staged_set]
        if unstaged:
            print(f"[agent-commit-gate] ERROR: Requested path(s) are not staged: {', '.join(unstaged)}", file=sys.stderr)
            return 1
        selected = norm_targets
    else:
        selected = all_staged

    rules = cfg["rules"]
    rdir = receipts_dir(repo_root)
    rdir.mkdir(parents=True, exist_ok=True)

    reviewed_count = 0
    for rel_path in selected:
        rule = match_rule(rel_path, rules)
        if rule is None:
            continue
        reviewed_count += 1
        blob = staged_blob(repo_root, rel_path)
        valid, rid, b_sha = has_valid_receipt(repo_root, rule, rel_path, blob)
        if valid and not force:
            print(f"[SKIP] {rel_path} (already has valid PASS receipt {b_sha[:12]})")
            continue

        r_name = rule.get("name", "default")
        print(f"[REVIEW] {rel_path} -> rule '{r_name}' (blob {b_sha[:12]})")
        suffix = pathlib.Path(rel_path).suffix or ".tmp"
        with tempfile.TemporaryDirectory(prefix="commit-gate-blob-") as blob_dir:
            staged_file = pathlib.Path(blob_dir) / f"staged{suffix}"
            staged_file.write_bytes(blob)
            os.chmod(staged_file, 0o444)

            static_cmd = rule.get("static_check")
            if static_cmd:
                ok_static, static_out = run_static_check(repo_root, static_cmd, staged_file, rel_path)
                if not ok_static:
                    print(f"[REJECT:STATIC] {rel_path} failed static_check:\n{static_out}", file=sys.stderr)
                    return 1

            prompt = build_prompt(repo_root, rule, rel_path, blob)
            ok_rev, rev_out = run_clean_reviewer(rule, prompt, staged_file, rel_path)
            if not ok_rev:
                print(f"[REJECT:REVIEW] {rel_path} rejected by clean-context auditor:\n{rev_out}", file=sys.stderr)
                return 1

        receipt = {
            "verdict": "PASS",
            "path": rel_path,
            "rule": r_name,
            "blob_sha256": b_sha,
            "rule_sha256": rule_fingerprint(rule),
            "reviewer": rule.get("reviewer", "claude"),
            "timestamp": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        tmp_receipt = rdir / f".{rid}.tmp"
        tmp_receipt.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8", newline="\n")
        os.replace(tmp_receipt, rdir / f"{rid}.json")
        print(f"[PASS] {rel_path} -> minted receipt .git/audit-receipts/{rid[:16]}...json")

    if reviewed_count == 0:
        print("[agent-commit-gate] No staged files matched any rule in .audit-gate.json.")
    return 0


def cmd_verify(repo_root: pathlib.Path, cfg: dict[str, Any]) -> int:
    all_staged = staged_paths(repo_root)
    if not all_staged:
        return 0

    rules = cfg["rules"]
    missing: list[tuple[str, str, str]] = []
    checked = 0
    for rel_path in all_staged:
        rule = match_rule(rel_path, rules)
        if rule is None:
            continue
        checked += 1
        blob = staged_blob(repo_root, rel_path)
        valid, _, b_sha = has_valid_receipt(repo_root, rule, rel_path, blob)
        if not valid:
            missing.append((rel_path, rule.get("name", "default"), b_sha[:12]))

    if missing:
        print("[agent-commit-gate] COMMIT BLOCKED: Missing or invalidated SHA-256 review receipt(s):", file=sys.stderr)
        for path, r_name, short_sha in missing:
            print(f"  - {path} (rule: {r_name}, staged sha256: {short_sha}...)", file=sys.stderr)
        print(
            "\nRun clean-context review on staged files before committing:\n"
            "  python3 scripts/audit_gate.py review",
            file=sys.stderr,
        )
        return 1

    if checked > 0:
        print(f"[agent-commit-gate] Verified SHA-256 PASS receipt(s) for {checked} gated file(s).")
    return 0


def cmd_install(repo_root: pathlib.Path) -> int:
    hooks_dir = find_git_dir(repo_root) / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "pre-commit"
    if hook_path.exists() and "agent-commit-gate" not in hook_path.read_text(encoding="utf-8", errors="ignore"):
        backup = hooks_dir / "pre-commit.bak"
        shutil.copy2(hook_path, backup)
        print(f"[agent-commit-gate] Backed up existing pre-commit hook to {backup}")
    hook_path.write_text(PRE_COMMIT_SH, encoding="utf-8", newline="\n")
    os.chmod(hook_path, 0o755)
    print(f"[agent-commit-gate] Installed cross-platform Git pre-commit hook at {hook_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Staged-blob SHA-256 clean-context commit gate for AI agents.")
    parser.add_argument("--config", help="Path to .audit-gate.json (defaults to <repo>/.audit-gate.json)")
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_rev = sub.add_parser("review", help="Run static check + clean-context review on staged files and mint receipts")
    p_rev.add_argument("paths", nargs="*", help="Optional specific staged file paths to review")
    p_rev.add_argument("--force", action="store_true", help="Re-run review even if a valid receipt already exists")

    sub.add_parser("verify", help="Verify staged files have matching SHA-256 PASS receipts (used by Git pre-commit)")
    sub.add_parser("install", help="Install POSIX LF pre-commit wrapper into .git/hooks/pre-commit")

    args = parser.parse_args(argv)
    repo_root = find_repo_root()

    if args.subcommand == "install":
        return cmd_install(repo_root)

    cfg = load_config(repo_root, args.config)
    if args.subcommand == "review":
        return cmd_review(repo_root, cfg, args.paths, args.force)
    if args.subcommand == "verify":
        return cmd_verify(repo_root, cfg)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
