#!/usr/bin/env python3
"""Fixture test for the credential-safety PreToolUse hook.

Proves that, in the installed layout (hook resolved next to this file, exactly
as `${CLAUDE_PLUGIN_ROOT}/hooks/block-cred-reads.py` resolves on a plugin
install), a credential-file access is blocked (exit 2) while benign access,
including Terraform state/vars and AWS config debugging, is allowed (exit 0).
All paths are synthetic fixtures; the hook only inspects the tool-call string
and never opens the target file. Stdlib only, no third-party deps.

Run: python3 hooks/test_block_cred_reads.py
"""

import json
import subprocess
import sys
import unittest
from pathlib import Path

HOOK = Path(__file__).resolve().parent / "block-cred-reads.py"


def run_hook(payload: dict) -> int:
    """Invoke the hook exactly as Claude Code would: JSON event on stdin."""
    proc = subprocess.run(
        [sys.executable, str(HOOK)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
    )
    return proc.returncode


class TestBlockCredReads(unittest.TestCase):
    def test_hook_file_exists(self):
        self.assertTrue(HOOK.is_file(), f"hook not found at {HOOK}")

    def test_read_databrickscfg_blocked(self):
        rc = run_hook({"tool_name": "Read", "tool_input": {"file_path": "/Users/x/.databrickscfg"}})
        self.assertEqual(rc, 2, "reading .databrickscfg must be blocked")

    def test_read_aws_credentials_blocked(self):
        rc = run_hook({"tool_name": "Read", "tool_input": {"file_path": "~/.aws/credentials"}})
        self.assertEqual(rc, 2, "reading .aws/credentials must be blocked")

    def test_bash_cat_aws_credentials_blocked(self):
        rc = run_hook({"tool_name": "Bash", "tool_input": {"command": "cat ~/.aws/credentials"}})
        self.assertEqual(rc, 2, "a Bash read of .aws/credentials must be blocked")

    def test_bash_grep_databrickscfg_blocked(self):
        rc = run_hook({"tool_name": "Bash", "tool_input": {"command": "grep token ~/.databrickscfg"}})
        self.assertEqual(rc, 2, "a Bash read of .databrickscfg must be blocked")

    def test_read_gcloud_adc_blocked(self):
        rc = run_hook({"tool_name": "Read", "tool_input": {
            "file_path": "/Users/x/.config/gcloud/application_default_credentials.json"}})
        self.assertEqual(rc, 2, "reading gcloud ADC must be blocked")

    def test_bash_gcloud_credentials_db_blocked(self):
        rc = run_hook({"tool_name": "Bash", "tool_input": {
            "command": "sqlite3 ~/.config/gcloud/credentials.db .dump"}})
        self.assertEqual(rc, 2, "reading gcloud credentials.db must be blocked")

    def test_read_azure_token_cache_blocked(self):
        rc = run_hook({"tool_name": "Read", "tool_input": {"file_path": "/Users/x/.azure/msal_token_cache.json"}})
        self.assertEqual(rc, 2, "reading the Azure MSAL token cache must be blocked")

    def test_grep_databrickscfg_blocked(self):
        rc = run_hook({"tool_name": "Grep", "tool_input": {
            "pattern": "token", "path": "/Users/x/.databrickscfg", "output_mode": "content"}})
        self.assertEqual(rc, 2, "Grep on .databrickscfg must be blocked")

    def test_grep_dir_plus_glob_blocked(self):
        rc = run_hook({"tool_name": "Grep", "tool_input": {
            "pattern": "aws_secret", "path": "/Users/x/.aws", "glob": "credentials", "output_mode": "content"}})
        self.assertEqual(rc, 2, "Grep reaching .aws/credentials via path + glob must be blocked")

    def test_grep_repo_allowed(self):
        rc = run_hook({"tool_name": "Grep", "tool_input": {"pattern": "databricks_mws", "path": "/repo/infra", "glob": "*.tf"}})
        self.assertEqual(rc, 0, "Grep over normal source files must be allowed")

    def test_grep_tfstate_allowed(self):
        rc = run_hook({"tool_name": "Grep", "tool_input": {"pattern": "workspace_id", "path": "/repo/infra/terraform.tfstate"}})
        self.assertEqual(rc, 0, "Grep on *.tfstate must be allowed")

    # Not covered on purpose (PR #12 false positives): no login secrets, needed for debugging.
    def test_bash_tfstate_allowed(self):
        rc = run_hook({"tool_name": "Bash", "tool_input": {"command": "jq '.resources | length' infra/terraform.tfstate"}})
        self.assertEqual(rc, 0, "inspecting *.tfstate must be allowed")

    def test_bash_tfvars_allowed(self):
        rc = run_hook({"tool_name": "Bash", "tool_input": {"command": "cat prod.tfvars"}})
        self.assertEqual(rc, 0, "reading *.tfvars must be allowed")

    def test_aws_configure_set_allowed(self):
        rc = run_hook({"tool_name": "Bash", "tool_input": {
            "command": "aws configure set region us-west-2 --profile sandbox"}})
        self.assertEqual(rc, 0, "aws configure set must be allowed")

    def test_read_aws_config_allowed(self):
        rc = run_hook({"tool_name": "Read", "tool_input": {"file_path": "/Users/x/.aws/config"}})
        self.assertEqual(rc, 0, "reading ~/.aws/config (no secrets) must be allowed")

    def test_azure_profile_allowed(self):
        rc = run_hook({"tool_name": "Read", "tool_input": {"file_path": "/Users/x/.azure/azureProfile.json"}})
        self.assertEqual(rc, 0, "reading azureProfile.json (no secrets) must be allowed")

    def test_benign_read_allowed(self):
        rc = run_hook({"tool_name": "Read", "tool_input": {"file_path": "/repo/README.md"}})
        self.assertEqual(rc, 0, "reading a normal file must be allowed")

    def test_benign_bash_allowed(self):
        rc = run_hook({"tool_name": "Bash", "tool_input": {"command": "terraform plan"}})
        self.assertEqual(rc, 0, "a normal Bash command must be allowed")

    def test_other_tool_allowed(self):
        rc = run_hook({"tool_name": "Glob", "tool_input": {"pattern": "**/*.tf"}})
        self.assertEqual(rc, 0, "non-Read/Bash tools must pass through")

    def test_malformed_input_allowed(self):
        proc = subprocess.run(
            [sys.executable, str(HOOK)], input="not json", text=True, capture_output=True
        )
        self.assertEqual(proc.returncode, 0, "malformed input must not block")


if __name__ == "__main__":
    unittest.main(verbosity=2)
