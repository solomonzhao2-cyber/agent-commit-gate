# agent-commit-gate

> **Prompt instructions are polite requests. Git hooks + SHA-256 receipts are physics.**
>
> [中文文档 (Chinese README)](./README.zh-CN.md)

Every heavy **Claude Code** or **Google Antigravity** user eventually hits the same long-context failure mode: you write *"Always run an independent subagent review before committing"* in `CLAUDE.md` or `AGENTS.md`, and 40 turns into a session the main agent either:

1. **Skips the review** under context pressure to finish faster, or
2. **Makes "one tiny tweak" *after* the reviewer said `PASS`** — silently breaking invariants or re-introducing a bug without re-running review.

`agent-commit-gate` replaces prompt wishful thinking with a ~250-line, **zero-dependency Python 3.10+ standard-library** gate.

---

## Threat Model (What This Is — and Isn't)

- **What it stops**: LLM procedural drift, RLHF "helpful shortcutting", self-congratulatory single-context reviews, unstaged/staged version skew, and post-review silent edits.
- **What it is NOT**: A sandbox against malicious root malware. If an adversarial process has unrestricted host shell access without lifecycle hooks, it could delete `.git/`. This tool enforces deterministic engineering discipline on cooperative coding/writing agents.

---

## How It Works

```mermaid
flowchart LR
    A["git add <files>"] --> B["audit_gate.py review"]
    B --> C["Extract exact staged blob<br/>(git show :path)"]
    C --> D["1. Optional deterministic check<br/>(compile / lint / ledger script)"]
    D --> E["2. Spawn isolated clean-CWD reviewer<br/>(claude -p --tools '' / agy --mode plan)"]
    E -->|VERDICT: PASS| F["Mint .git/audit-receipts/<id>.json<br/>(path + blob_sha256 + rule_sha256)"]
    F --> G["git commit -> pre-commit verifies<br/>every staged file's SHA-256 receipt"]
```

### Four Core Guarantees

1. **Staged-Blob Exactness (`git show :<path>`)**: Both deterministic static checks and LLM reviews run strictly against a read-only snapshot of the **Git staged index**, never dirty unstaged working-tree edits.
2. **Zero-History Clean Reviewer**: `audit_gate.py` spawns the reviewer itself inside an empty temporary directory (`claude -p --safe-mode --no-session-persistence --tools ""` or `agy --mode plan --sandbox --disable-slash-commands`) with zero access to the main session's rationalizations or excuses.
3. **1-Byte & Rule-Change Tamper Eviction**: Receipts bind `(rule_name, file_path, blob_sha256, rule_sha256)` inside `.git/audit-receipts/` (zero workspace clutter). Touching a single character after review — or tightening `.audit-gate.json` — immediately invalidates the receipt on `git commit`.
4. **`--no-verify` & Receipt-Path Guard**: Ships with a zero-`jq`, pure-Python `PreToolUse` hook compatible with **both Claude Code and Antigravity**, blocking `git commit --no-verify` / `-n` and direct writes to `.git/audit-receipts` or `.git/hooks/pre-commit`.

---

## Quick Start (60 Seconds)

Requires **Python 3.10+** and **Git** (zero `pip install` packages).

### 1. Copy `scripts/` and `hooks/` into your repository (or clone)

```bash
cp -R scripts hooks /path/to/your-repo/
cp examples/code-review.gate.json /path/to/your-repo/.audit-gate.json
```

### 2. Install the cross-platform Git `pre-commit` hook

```bash
cd /path/to/your-repo
python3 scripts/audit_gate.py install
```
*(Works identically on macOS, Linux, and Windows Git Bash — the installed POSIX LF hook auto-detects `python3` or `python`.)*

### 3. (Recommended) Enable the `PreToolUse` `--no-verify` guard

- **Antigravity**: Copy `hooks/hooks.json` to `.agents/hooks.json` (and `hooks/pre_tool_guard.py` to `.agents/hooks/pre_tool_guard.py`).
- **Claude Code**: Merge [`hooks/claude-settings.example.json`](./hooks/claude-settings.example.json) into `.claude/settings.json`.
- **Optional Skill**: Copy [`SKILL.md`](./SKILL.md) into `.agents/skills/agent-commit-gate/SKILL.md` (or `.claude/skills/agent-commit-gate/SKILL.md`) so agents automatically run `audit_gate.py review` before committing.

### 4. Daily / Agent Workflow

```bash
git add src/auth.py README.md
python3 scripts/audit_gate.py review   # Only gated globs (src/auth.py) are reviewed; README.md passes free
git commit -m "fix: bind tenant_id predicate on batch lookup"
```

---

## `.audit-gate.json` Configuration Reference

Multi-file commits are routed per file against ordered rules (first matching rule wins; unmatched files pass without review):

```json
{
  "rules": [
    {
      "name": "python-core-review",
      "globs": ["src/**/*.py"],
      "exclude_globs": ["**/*_test.py"],
      "static_check": ["{python}", "-m", "py_compile", "{staged_file}"],
      "reviewer": "claude",
      "model": "sonnet",
      "context_files": ["docs/INVARIANTS.md"],
      "timeout_sec": 180,
      "prompt": "Audit for correctness bugs, auth regressions, and broken invariants. Reject ONLY on real defects."
    }
  ]
}
```

| Field | Required | Description |
| :--- | :---: | :--- |
| `name` | Yes | Identifier recorded in receipts and block messages. |
| `globs` | Yes | POSIX globs (`src/**/*.py` matches both `src/a.py` and `src/sub/a.py`). |
| `exclude_globs` | No | Globs skipped by this rule (e.g., tests or drafts). |
| `static_check` | No | Fast deterministic pre-check argv supporting `{python}`, `{staged_file}`, `{repo_path}`. Fails fast before spending LLM tokens. |
| `reviewer` | No | `"claude"` (default, stdin pipe, zero `ARG_MAX` ceiling), `"agy"` (Antigravity CLI plan+sandbox mode, 512KB safety guard), or `"custom"`. |
| `reviewer_cmd` | When `custom` | Custom argv list. Omit `{prompt}` to receive prompt via `stdin`, or include `{prompt}` / `{staged_file}`. Must end stdout with `VERDICT: PASS` or `VERDICT: REJECT`. |
| `context_files` | No | Repo-relative reference files (e.g., state ledger, schema, invariants) prepended read-only to the reviewer prompt. |

---

## Running the Test Suite

Self-contained `unittest` suite exercising real temporary Git repositories, multi-file glob routing, staged-vs-unstaged skew, tamper eviction, `ARG_MAX` protection, and dual-platform `PreToolUse` payloads:

```bash
python3 -m unittest discover -s tests -v
```

---

## Related Engineering Lifecycle Tools

- **Audit Phase → [`llm-audit-reality-check`](https://github.com/solomonzhao2-cyber/llm-audit-reality-check)** — Once daily commits are gated, run defensive multi-model source audits inside an air-gapped untrusted-repo harness (with an empirical 12-repo funnel showing why static scanners need human Oracles).
- **Delivery Phase → [`cross-platform-delivery-skill`](https://github.com/solomonzhao2-cyber/cross-platform-delivery-skill)** — When shipping local Python/AI tools from macOS to non-technical Windows users, enforce `.bat` encoding, portable runtime isolation, and byte-level ZIP header verification.

## License

[MIT](./LICENSE)
