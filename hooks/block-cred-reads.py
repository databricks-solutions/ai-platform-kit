#!/usr/bin/env python3
"""AIPK PreToolUse hook: block reads of secret-bearing credential files.

Delivered by hooks/hooks.json (resolved via ${CLAUDE_PLUGIN_ROOT}) on a plugin install.
Receives tool invocation JSON on stdin. Exit 2 = block (with stderr feedback
to Claude). Exit 0 = allow.

Policy: this kit does not read credential files directly. Auth is verified via
cloud CLIs (`aws sts get-caller-identity`, `databricks current-user me`, etc.).
See SECURITY.md.

Note: this hook does NOT restrict how the customer runs Claude Code or
Terraform. Whether to use auto-approve, headless/auto mode, or any other
workflow is the customer's choice and the customer's responsibility. The kit
takes no position on that — see the license and SECURITY.md "Limitations".
"""

import json
import re
import sys

# Secret-bearing credential files only. Deliberately NOT covered: ~/.aws/config,
# *.tfstate, *.tfvars. They hold no login secrets, and blocking them broke
# legitimate debugging (see SECURITY.md "Enforced hook").
SENSITIVE_PATTERNS = [
    r"\.databrickscfg",
    r"\.aws/credentials",
    r"\.azure/(msal_token_cache|accessTokens|service_principal_entries)",
    r"\.config/gcloud/(credentials\.db|access_tokens\.db|application_default_credentials\.json|legacy_credentials)",
]

BLOCK_MESSAGE = """BLOCKED by AIPK security policy: {reason}

This kit does not read credential files directly. To verify auth, use
the cloud CLI:

  aws sts get-caller-identity    # AWS
  az account show                # Azure
  gcloud auth list               # GCP
  databricks current-user me     # Databricks

If you need to bypass this for a legitimate reason, disable the
ai-platform-kit plugin hook. See SECURITY.md for the rationale.
"""


def block(reason: str) -> None:
    print(BLOCK_MESSAGE.format(reason=reason), file=sys.stderr)
    sys.exit(2)


def main() -> None:
    try:
        data = json.load(sys.stdin)
    except Exception:
        sys.exit(0)

    tool = data.get("tool_name", "")
    tool_input = data.get("tool_input") or {}

    if tool == "Read":
        target = tool_input.get("file_path", "")
    elif tool == "Bash":
        target = tool_input.get("command", "")
    elif tool == "Grep":
        # Grep prints file contents (output_mode "content"). Check the search path, and
        # path joined with the glob filter (e.g. path "~/.aws" + glob "credentials").
        path = str(tool_input.get("path") or "")
        glob = str(tool_input.get("glob") or "")
        target = "\n".join([path, glob, f"{path.rstrip('/')}/{glob}" if glob else ""])
    else:
        sys.exit(0)

    for pattern in SENSITIVE_PATTERNS:
        if re.search(pattern, target):
            block(f"{tool} would touch a credential file (matched: {pattern})")

    sys.exit(0)


if __name__ == "__main__":
    main()
