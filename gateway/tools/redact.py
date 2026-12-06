"""Last-resort masking for Ansible output the gateway hands back.

Ansible output is secret-bearing: a run has the vault unlocked, so a failing
task can print a value into its log that a playbook forgot to mark `no_log`.
The Semaphore and deployer tools both return that text to a caller that reads
every character of it, so both pass it through here.

This is not the control. The control is that playbooks never render a vaulted
value into a task result without `no_log: true` — enforced for this repo by
`scripts/validate-secret-logging.py` in awfulwoman/infra. Masking here is
deliberately narrow: only the two shapes that cannot be anything else. A
heuristic over `key: value` pairs was tried and reverted; it turned
`TASK [preflight-onepassword : Check ...]` into `TASK [preflight-onepassword :
<redacted> ...]`, and a log you cannot trust is worse than one you must know to
be careful with.
"""
from __future__ import annotations

import re

_REDACTIONS: list[tuple[re.Pattern, object]] = [
    # Ansible Vault ciphertext, as `ansible-vault view` or a dumped var prints it.
    (
        re.compile(r"\$ANSIBLE_VAULT;[^\n]*\n(?:[0-9a-f]{1,80}\n)+", re.MULTILINE),
        "<redacted: ansible-vault>",
    ),
    # PEM private keys.
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----",
            re.DOTALL,
        ),
        "<redacted: private key>",
    ),
]


def redact(text: str) -> str:
    """Mask secrets in text this process is about to hand to a caller."""
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text
