#!/usr/bin/env python3
"""Offline tests for venuspkg (no device, no network).

    python test_venuspkg.py

On Windows this also writes, reads and deletes a dummy entry
"venuspkg:test@venuspkg-selftest" in the Windows Credential Manager.
"""

import io
import os
import subprocess
import sys
import tarfile
import unittest
from unittest import mock

import venuspkg as vp


class Versions(unittest.TestCase):
    def test_order(self):
        tags = ["v1.2", "v1.10", "v1.9", "v1.10~2", "v1.10b1", "v1.10a3", "v1.10d1", "v2.0"]
        self.assertEqual(sorted(tags, key=vp.version_key, reverse=True),
                         ["v2.0", "v1.10", "v1.10~2", "v1.10b1", "v1.10a3", "v1.10d1",
                          "v1.9", "v1.2"])


class Archive(unittest.TestCase):
    def test_excludes_and_modes(self):
        files = {"version": b"v1.0\n", "setup": b"#!/bin/bash\n", "drv.py": b"print(1)\n",
                 "test_drv.py": b"", "README.md": b"x", "services/a/run": b"#!/bin/sh\n"}
        files = {k: v for k, v in files.items() if not vp._excluded(k)}
        self.assertNotIn("test_drv.py", files)
        data = vp.build_archive(files, "pkg")
        with tarfile.open(fileobj=io.BytesIO(data)) as t:
            modes = {m.name: m.mode for m in t.getmembers()}
        self.assertEqual(modes["pkg/setup"], 0o755)
        self.assertEqual(modes["pkg/services/a/run"], 0o755)
        self.assertEqual(modes["pkg/version"], 0o644)
        self.assertEqual(modes["pkg/README.md"], 0o644)

    def test_crlf_rejected(self):
        p = vp.check_package_tree({"version": b"v1\n", "setup": b"#!/bin/bash\r\n"}, "pkg")
        self.assertTrue(any("CRLF" in x for x in p))


class PasswordLogin(unittest.TestCase):
    def test_key_mode_is_batch(self):
        cmd = vp.Device("h", key="")._ssh_cmd("true")
        self.assertIn("BatchMode=yes", cmd)
        self.assertIsNone(vp.Device("h")._env())

    def test_password_mode(self):
        d = vp.Device("h", key="", password="s3cr%t &x^")
        cmd = d._ssh_cmd("true")
        self.assertIn("BatchMode=no", cmd)
        self.assertNotIn("s3cr%t &x^", " ".join(cmd))      # never on the command line
        env = d._env()
        self.assertEqual(env["SSH_ASKPASS_REQUIRE"], "force")
        self.assertEqual(env["VENUSPKG_SSH_PASSWORD"], "s3cr%t &x^")

    def _askpass(self, prompt, password):
        env = vp.Device("h", password=password)._env()
        helper = env["SSH_ASKPASS"]
        cmd = [helper, prompt] if os.name == "nt" else [sys.executable, helper, prompt]
        p = subprocess.run(cmd, env=env, stdout=subprocess.PIPE, **vp._hidden_console())
        return p.stdout.decode().rstrip("\r\n")

    def test_askpass_returns_password(self):
        # special characters that cmd.exe would mangle if they were echoed
        pw = 'a%PATH%b ^&|<>"c'
        self.assertEqual(self._askpass("root@192.168.1.2's password: ", pw), pw)

    def test_askpass_refuses_host_key_question(self):
        self.assertEqual(self._askpass(
            "Are you sure you want to continue connecting (yes/no/[fingerprint])?", "pw"), "no")

    def test_auth_error(self):
        fake = subprocess.CompletedProcess([], 255, stdout=b"root@h: Permission denied (publickey,password).\r\n")
        with mock.patch("subprocess.run", return_value=fake):
            with self.assertRaises(vp.AuthError):
                vp.Device("h", password="x").run("true", check=False)


@unittest.skipUnless(os.name == "nt", "Windows Credential Manager")
class CredentialStore(unittest.TestCase):
    def test_roundtrip(self):
        user, host = "test", "venuspkg-selftest"
        try:
            vp.save_password(user, host, "pässwört 123")
            self.assertEqual(vp.load_password(user, host), "pässwört 123")
        finally:
            vp.delete_password(user, host)
        self.assertIsNone(vp.load_password(user, host))


if __name__ == "__main__":
    unittest.main(verbosity=2)
