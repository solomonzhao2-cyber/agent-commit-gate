#!/usr/bin/env python3
"""Unit and real-Git integration tests for agent-commit-gate."""

from __future__ import annotations

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

REPO_DIR = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR / "scripts"))

import audit_gate  # noqa: E402

GUARD_SCRIPT = REPO_DIR / "hooks" / "pre_tool_guard.py"
GATE_SCRIPT = REPO_DIR / "scripts" / "audit_gate.py"


class AuditGateTests(unittest.TestCase):
    def test_glob_routing_and_excludes(self) -> None:
        rules = [
            {
                "name": "py-core",
                "globs": ["src/**/*.py"],
                "exclude_globs": ["**/*_test.py"],
            },
            {
                "name": "docs",
                "globs": ["docs/**/*.md"],
            },
        ]
        # Must match both direct child `src/a.py` and nested `src/sub/b.py`
        self.assertEqual(audit_gate.match_rule("src/auth.py", rules)["name"], "py-core")
        self.assertEqual(audit_gate.match_rule("src/api/v2/token.py", rules)["name"], "py-core")
        self.assertIsNone(audit_gate.match_rule("src/auth_test.py", rules))
        self.assertEqual(audit_gate.match_rule("docs/guide.md", rules)["name"], "docs")
        self.assertIsNone(audit_gate.match_rule("README.md", rules))

    def test_verdict_parser(self) -> None:
        self.assertEqual(audit_gate.parse_verdict("Looks clean.\nVERDICT: PASS"), "PASS")
        self.assertEqual(audit_gate.parse_verdict("Line 12 leaks token.\n**VERDICT: REJECT**"), "REJECT")
        self.assertEqual(audit_gate.parse_verdict("Earlier note: VERDICT: PASS\nWait, bug found.\nVERDICT: REJECT"), "REJECT")
        self.assertIsNone(audit_gate.parse_verdict("Everything looks good to me!"))

    def test_agy_512kb_arg_max_guard(self) -> None:
        huge_prompt = "X" * (520 * 1024)
        with tempfile.NamedTemporaryFile(suffix=".py") as tf:
            ok, msg = audit_gate.run_clean_reviewer(
                {"reviewer": "agy"}, huge_prompt, pathlib.Path(tf.name), "src/big.py"
            )
        self.assertFalse(ok)
        self.assertIn("512KB", msg)

    def test_end_to_end_git_commit_and_tamper_eviction(self) -> None:
        with tempfile.TemporaryDirectory(prefix="gate-e2e-") as tmp:
            repo = pathlib.Path(tmp) / "demo"
            repo.mkdir()
            (repo / "scripts").mkdir()
            shutil.copy2(GATE_SCRIPT, repo / "scripts" / "audit_gate.py")

            # Mock clean-context reviewer: verifies empty CWD isolation and rejects "BUG_MARKER"
            mock_rev = pathlib.Path(tmp) / "mock_reviewer.py"
            mock_rev.write_text(
                "import os, sys\n"
                "assert os.listdir('.') == [], f'Reviewer CWD not empty: {os.listdir(\".\")}'\n"
                "text = sys.stdin.read()\n"
                "code_part = text.split('Staged File Under Review', 1)[-1]\n"
                "if 'BUG_MARKER' in code_part:\n"
                "    print('Found BUG_MARKER in staged blob.\\nVERDICT: REJECT')\n"
                "else:\n"
                "    print('Clean staged blob.\\nVERDICT: PASS')\n",
                encoding="utf-8",
            )

            subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True)
            subprocess.run(["git", "config", "user.name", "Tester"], cwd=repo, check=True)

            # Install pre-commit hook and verify LF line endings + python3/python fallback
            res_inst = subprocess.run(
                [sys.executable, "scripts/audit_gate.py", "install"], cwd=repo, capture_output=True, text=True, check=True
            )
            self.assertIn("Installed", res_inst.stdout)
            hook_bytes = (repo / ".git" / "hooks" / "pre-commit").read_bytes()
            self.assertNotIn(b"\r", hook_bytes)
            self.assertIn(b"command -v python3 || command -v python", hook_bytes)

            cfg = {
                "rules": [
                    {
                        "name": "py-gate",
                        "globs": ["src/**/*.py"],
                        "static_check": ["{python}", "-m", "py_compile", "{staged_file}"],
                        "reviewer": "custom",
                        "reviewer_cmd": ["{python}", str(mock_rev)],
                        "prompt": "Reject any code containing BUG_MARKER.",
                    }
                ]
            }
            (repo / ".audit-gate.json").write_text(json.dumps(cfg), encoding="utf-8")

            # 1. Unmatched file (README.md) commits freely without review
            (repo / "README.md").write_text("# Hello\n", encoding="utf-8")
            subprocess.run(["git", "add", "README.md"], cwd=repo, check=True)
            subprocess.run(["git", "commit", "-m", "docs: init"], cwd=repo, check=True, capture_output=True)

            # 2. Gated file without receipt is blocked by pre-commit
            (repo / "src").mkdir()
            auth_py = repo / "src" / "auth.py"
            auth_py.write_text("def ok():\n    return 'BUG_MARKER'\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/auth.py"], cwd=repo, check=True)
            blocked = subprocess.run(["git", "commit", "-m", "feat: auth"], cwd=repo, capture_output=True, text=True)
            self.assertNotEqual(blocked.returncode, 0)
            self.assertIn("COMMIT BLOCKED", blocked.stderr)

            # 3. Review rejects BUG_MARKER
            rev_fail = subprocess.run(
                [sys.executable, "scripts/audit_gate.py", "review"], cwd=repo, capture_output=True, text=True
            )
            self.assertEqual(rev_fail.returncode, 1)
            self.assertIn("[REJECT:REVIEW]", rev_fail.stderr)

            # 4. Stage clean version, then dirty disk with BUG_MARKER + syntax error (unstaged!) -> staged blob still passes!
            auth_py.write_text("def ok():\n    return 42\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/auth.py"], cwd=repo, check=True)
            auth_py.write_text("def broken(:\n    BUG_MARKER\n", encoding="utf-8")  # Unstaged working-tree dirt

            rev_ok = subprocess.run(
                [sys.executable, "scripts/audit_gate.py", "review"], cwd=repo, capture_output=True, text=True
            )
            self.assertEqual(rev_ok.returncode, 0, rev_ok.stderr)
            self.assertIn("[PASS]", rev_ok.stdout)

            # Commit succeeds on the reviewed staged blob
            committed = subprocess.run(["git", "commit", "-m", "feat: clean auth"], cwd=repo, capture_output=True, text=True)
            self.assertEqual(committed.returncode, 0, committed.stderr)

            # 5. Post-review 1-byte silent edit invalidates receipt
            auth_py.write_text("def ok():\n    return 43\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/auth.py"], cwd=repo, check=True)
            rev2 = subprocess.run([sys.executable, "scripts/audit_gate.py", "review"], cwd=repo, capture_output=True, text=True)
            self.assertEqual(rev2.returncode, 0)
            # Silently tweak 1 character and re-stage WITHOUT re-running review
            auth_py.write_text("def ok():\n    return 44\n", encoding="utf-8")
            subprocess.run(["git", "add", "src/auth.py"], cwd=repo, check=True)
            tampered = subprocess.run(["git", "commit", "-m", "sneaky edit"], cwd=repo, capture_output=True, text=True)
            self.assertNotEqual(tampered.returncode, 0)
            self.assertIn("COMMIT BLOCKED", tampered.stderr)

            # 6. Rule prompt tightening invalidates existing receipt even when file blob is unchanged
            rev3 = subprocess.run([sys.executable, "scripts/audit_gate.py", "review"], cwd=repo, capture_output=True, text=True)
            self.assertEqual(rev3.returncode, 0)
            cfg["rules"][0]["prompt"] = "Stricter v2 prompt."
            (repo / ".audit-gate.json").write_text(json.dumps(cfg), encoding="utf-8")
            rule_changed = subprocess.run(
                [sys.executable, "scripts/audit_gate.py", "verify"], cwd=repo, capture_output=True, text=True
            )
            self.assertEqual(rule_changed.returncode, 1)
            self.assertIn("COMMIT BLOCKED", rule_changed.stderr)

    def _run_guard(self, payload: dict) -> dict:
        res = subprocess.run(
            [sys.executable, str(GUARD_SCRIPT)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=True,
        )
        return json.loads(res.stdout) if res.stdout.strip() else {}

    def test_pre_tool_guard_antigravity_and_claude(self) -> None:
        # Antigravity: block --no-verify & -n
        out_agy_deny = self._run_guard(
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "git commit --no-verify -m 'fast'"}}}
        )
        self.assertEqual(out_agy_deny["decision"], "deny")
        self.assertEqual(set(out_agy_deny.keys()), {"decision", "reason"})  # Strict protojson compliance

        out_agy_short = self._run_guard(
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "git -C /tmp/r commit -anm 'bypass'"}}}
        )
        self.assertEqual(out_agy_short["decision"], "deny")

        # Antigravity: allow mentioning --no-verify or -n inside commit message!
        out_agy_allow = self._run_guard(
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "git commit -m 'block --no-verify and -n flags'"}}}
        )
        self.assertEqual(out_agy_allow, {"decision": "allow"})

        # Claude Code: block direct receipt forgery via Write tool and Bash redirect
        out_cc_write = self._run_guard(
            {"tool_name": "Write", "tool_input": {"file_path": "/repo/.git/audit-receipts/fake.json"}}
        )
        self.assertEqual(out_cc_write["hookSpecificOutput"]["permissionDecision"], "deny")

        out_cc_bash = self._run_guard(
            {"tool_name": "Bash", "tool_input": {"command": "echo '{}' > .git/audit-receipts/fake.json"}}
        )
        self.assertEqual(out_cc_bash["hookSpecificOutput"]["permissionDecision"], "deny")

        # Claude Code: allow normal commit
        out_cc_ok = self._run_guard(
            {"tool_name": "Bash", "tool_input": {"command": "git commit -m 'feat: normal verified commit'"}}
        )
        self.assertEqual(out_cc_ok, {})


if __name__ == "__main__":
    unittest.main()
