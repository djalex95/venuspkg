#!/usr/bin/env python3
"""SSH_ASKPASS helper of venuspkg.

The OpenSSH client starts this program when it needs a password and reads
the answer from stdout. venuspkg puts the password into the environment of
the ssh process only (VENUSPKG_SSH_PASSWORD); nothing is stored. Questions
that are not a password prompt (host key confirmation) are answered "no".
"""
import os
import sys

prompt = " ".join(sys.argv[1:]).lower()
if "yes/no" in prompt or "fingerprint" in prompt:
    print("no")
else:
    print(os.environ.get("VENUSPKG_SSH_PASSWORD", ""))
