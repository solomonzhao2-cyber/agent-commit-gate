---
name: agent-commit-gate
description: Use when committing staged files in a repository guarded by .audit-gate.json or agent-commit-gate, when a git commit fails due to missing or invalidated SHA-256 review receipts, or when setting up clean-context pre-commit verification gates for Claude Code or Antigravity.
---

# Agent Commit Gate Workflow

When `.audit-gate.json` is present in the repository root, Git commits touching matched paths require a clean-context `PASS` receipt matching the **exact `SHA-256` of the staged index blob**.

## Mandatory Commit Sequence

1. **Stage specific files first** (the gate inspects `git show :<path>`, never unstaged working-tree edits):
   ```bash
   git add <file1> <file2>
   ```
2. **Run the clean-context review gate** (runs optional deterministic `static_check`, then spawns an isolated zero-history reviewer and mints `.git/audit-receipts/<id>.json` on `PASS`):
   ```bash
   python3 scripts/audit_gate.py review
   ```
   *(On Windows where only `python` is on `PATH`, run `python scripts/audit_gate.py review`.)*
3. **If `[REJECT:STATIC]` or `[REJECT:REVIEW]` is returned**:
   - Fix only the reported defect(s).
   - Re-stage with `git add <file>` (modifying even 1 byte invalidates any prior receipt).
   - Re-run `scripts/audit_gate.py review` until `[PASS]`.
4. **Commit normally** (never pass `--no-verify` / `-n`, and never write to `.git/audit-receipts/` directly):
   ```bash
   git commit -m "<type>: <summary>"
   ```
