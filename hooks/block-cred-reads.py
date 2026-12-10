#!/usr/bin/env python3
"""AIPK PreToolUse hook: block reads of credential files and Terraform state/vars.

Delivered by hooks/hooks.json (resolved via ${CLAUDE_PLUGIN_ROOT}) on a plugin install.
Receives tool invocation JSON on stdin. Exit 2 = block (with stderr feedback
to Claude). Exit 0 = allow.

Two rules (see SECURITY.md "Enforced hook"):
  1. Credential files: any Bash/Read/Grep call that mentions one is blocked.
  2. Terraform state and variable files (*.tfstate, *.tfvars): raw reads are blocked
     (Read, Grep, and Bash commands such as cat/jq/grep/python that take the file as
     input). The terraform CLI (`-var-file=`, `terraform state ...`), listing/moving/
     removing files, and writing a file via redirect or heredoc stay allowed, so normal
     Terraform work is not broken.

Policy: this kit does not read credential files directly. Auth is verified via
cloud CLIs (`aws sts get-caller-identity`, `databricks current-user me`, etc.).

Note: this hook does NOT restrict how the customer runs Claude Code or
Terraform. Whether to use auto-approve, headless/auto mode, or any other
workflow is the customer's choice and the customer's responsibility. The kit
takes no position on that — see the license and SECURITY.md "Limitations".
"""

import json
import os
import re
import shlex
import sys

# Rule 1: secret-bearing credential files. Any mention blocks.
SENSITIVE_PATTERNS = [
    r"\.databrickscfg",
    r"\.aws/credentials",
    r"\.azure/(msal_token_cache|accessTokens|service_principal_entries)",
    r"\.config/gcloud/(credentials\.db|access_tokens\.db|application_default_credentials\.json|legacy_credentials)",
]

# Rule 2: Terraform state and variable files. They can contain secrets (passwords,
# keys, service principal secrets, sensitive outputs). Raw reads block.
# Real file names only: *.tfstate, *.tfstate.backup, *.tfstate.<n>.backup, *.tfvars,
# *.tfvars.json. Templates such as terraform.tfvars.example hold no secrets and stay readable.
STATE_PATTERNS = [
    r"\.tfstate(\.\d+)?(\.backup)?(?![\w.-])",
    r"\.tfvars(\.json)?(?![\w.-])",
]

# Programs that may name a state/vars file without dumping its contents to the agent.
STATE_SAFE_PROGRAMS = {
    "terraform", "tofu", "terragrunt",       # the CLI masks sensitive values in plan/state show
    "ls", "stat", "test", "[", "[[",         # metadata only
    "mkdir", "touch", "rm", "mv", "chmod",   # file management, no content output
    "echo", "printf",                        # literal arguments (e.g. writing .gitignore lines)
    "tee",                                   # writes stdin to the named file
}
WRAPPERS = {"env", "sudo", "command", "time", "nohup", "exec", "builtin"}
REDIRECT_OUT = re.compile(r"^\d*(>>?|>\||&>>?)$")
HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_][A-Za-z0-9_]*)\1")

BLOCK_MESSAGE = """BLOCKED by AIPK security policy: {reason}

This kit does not read credential files, or Terraform state/vars contents, directly.
To verify auth, use the cloud CLI:

  aws sts get-caller-identity    # AWS
  az account show                # Azure
  gcloud auth list               # GCP
  databricks current-user me     # Databricks

To inspect Terraform state, use the terraform CLI (it masks sensitive values):

  terraform state list
  terraform state show <address>

If you need to bypass this for a legitimate reason, disable the
ai-platform-kit plugin hook. See SECURITY.md for the rationale.
"""


def block(reason: str) -> None:
    print(BLOCK_MESSAGE.format(reason=reason), file=sys.stderr)
    sys.exit(2)


def _mentions_state(text: str) -> bool:
    return any(re.search(p, text) for p in STATE_PATTERNS)


def _strip_heredoc_bodies(command: str) -> str:
    """Drop heredoc bodies: they are data being written, not files being read."""
    out, lines, i = [], command.split("\n"), 0
    while i < len(lines):
        line = lines[i]
        out.append(line)
        delims = [m.group(2) for m in HEREDOC.finditer(line)]
        i += 1
        for d in delims:
            while i < len(lines) and lines[i].strip() != d:
                i += 1
            i += 1  # skip the delimiter line
    return "\n".join(out)


def _segments(command: str) -> list[str]:
    """Split a shell command into simple commands, including command substitutions."""
    text = _strip_heredoc_bodies(command)
    text = text.replace("$(", "\n").replace("`", "\n").replace(")", "\n")
    return [s for s in re.split(r"\n|;|&&|\|\||\||&(?!>)", text) if s.strip()]


def _segment_reads_state(segment: str) -> bool:
    """True if this simple command would read a state/vars file's contents."""
    if not _mentions_state(segment):
        return False
    try:
        tokens = shlex.split(segment, posix=True)
    except ValueError:
        return True  # unparseable: fail closed
    # Drop output-redirect targets (`> x.tfvars`, `>>x.tfvars`): writing is allowed.
    args, skip = [], False
    for t in tokens:
        if skip:
            skip = False
            continue
        if REDIRECT_OUT.match(t):
            skip = True
            continue
        m = re.match(r"^\d*(>>?|&>>?)(.+)$", t)
        if m:
            continue
        args.append(t)
    # Skip env assignments and wrappers to find the real program.
    while args and (re.match(r"^[A-Za-z_][A-Za-z0-9_]*=", args[0]) or os.path.basename(args[0]) in WRAPPERS):
        args.pop(0)
    if not args or not any(_mentions_state(a) for a in args):
        return False  # state path only appeared as a write target
    return os.path.basename(args[0]) not in STATE_SAFE_PROGRAMS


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

    if tool in ("Read", "Grep"):
        if _mentions_state(target):
            block(f"{tool} would read a Terraform state/vars file")
    elif tool == "Bash":
        for seg in _segments(target):
            if _segment_reads_state(seg):
                block("Bash would read a Terraform state/vars file "
                      f"(command: {seg.strip()[:80]})")

    sys.exit(0)


if __name__ == "__main__":
    main()
