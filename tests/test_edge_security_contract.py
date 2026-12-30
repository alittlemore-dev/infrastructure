#!/usr/bin/env python3
from __future__ import annotations

import os
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent
SOPS_BOOTSTRAP_SCRIPT = ROOT / "infra/scripts/bootstrap_sops_secrets.sh"
SSH_CONFIGURE_SCRIPT = ROOT / "infra/scripts/deploy_configure_ssh.sh"


class EdgeSecurityContractTest(unittest.TestCase):
    def test_nginx_blocks_internal_telegram_subtree_before_the_public_proxy(self) -> None:
        result = subprocess.run(
            ["python3", str(ROOT / "infra/scripts/test_telegram_edge.py")],
            capture_output=True, text=True, check=False, timeout=130,
        )
        self.assertEqual(0, result.returncode, result.stdout + result.stderr)

    def run_private_route_probe(self, status: int) -> subprocess.CompletedProcess[str]:
        script = '''set -euo pipefail
source "$1"
curl() { printf '%s' "$TEST_STATUS"; printf '%s\\n' "$*" >> "$TEST_CAPTURE"; }
verify_private_telegram_routes app.example.test
'''
        with tempfile.TemporaryDirectory() as temporary:
            capture = Path(temporary) / "calls"
            environment = dict(os.environ, TEST_STATUS=str(status), TEST_CAPTURE=str(capture))
            result = subprocess.run(
                ["bash", "-c", script, "edge-test", str(ROOT / "infra/scripts/edge_checks.sh")],
                env=environment, capture_output=True, text=True, check=False, timeout=5,
            )
            if status == 404:
                self.assertEqual(3, len(capture.read_text().splitlines()))
        return result

    def test_runtime_probe_accepts_only_hidden_internal_routes(self) -> None:
        self.assertEqual(0, self.run_private_route_probe(404).returncode)
        for status in (200, 401, 403, 500):
            result = self.run_private_route_probe(status)
            self.assertNotEqual(0, result.returncode)
            self.assertIn("expected 404", result.stderr)

    def test_sops_bootstrap_reuses_personal_workspace_source_for_telegram(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            fake_bin = temporary_path / "bin"
            fake_bin.mkdir()
            fake_python = fake_bin / "python3"
            fake_python.write_text(
                '#!/usr/bin/env bash\nprintf "%s\\n" "$@" > "$TEST_CAPTURE_FILE"\n',
                encoding="utf-8",
            )
            fake_python.chmod(0o755)
            capture = temporary_path / "arguments"
            personal_source = temporary_path / "personal-workspace.production.env"
            environment = os.environ.copy()
            environment.update(
                {
                    "PATH": f"{fake_bin}:{environment['PATH']}",
                    "TEST_CAPTURE_FILE": str(capture),
                }
            )

            result = subprocess.run(
                [
                    "bash",
                    str(SOPS_BOOTSTRAP_SCRIPT),
                    "--platform-env",
                    str(temporary_path / "platform.env"),
                    "--personal-workspace-env",
                    str(personal_source),
                    "--competency-trainer-env",
                    str(temporary_path / "competency.env"),
                    "--auth-api-env",
                    str(temporary_path / "auth.env"),
                    "--content-api-env",
                    str(temporary_path / "content-api.env"),
                    "--i18n-env",
                    str(temporary_path / "i18n.env"),
                    "--age-recipient",
                    "age1" + "q" * 58,
                    "--age-recipient",
                    "age1" + "p" * 58,
                ],
                cwd=ROOT,
                env=environment,
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )

            self.assertEqual(0, result.returncode, result.stderr)
            source_arguments = capture.read_text(encoding="utf-8").splitlines()
            self.assertIn(f"personal-workspace={personal_source}", source_arguments)
            self.assertIn(f"personal-workspace-telegram={personal_source}", source_arguments)

    def test_sops_bootstrap_reports_a_missing_option_value_as_usage_error(self) -> None:
        result = subprocess.run(
            ["bash", str(SOPS_BOOTSTRAP_SCRIPT), "--platform-env"],
            cwd=ROOT,
            check=False,
            capture_output=True,
            text=True,
            timeout=5,
        )

        self.assertEqual(2, result.returncode)
        self.assertIn("Usage:", result.stderr)
        self.assertNotIn("shift count", result.stderr)

    def test_ssh_host_pin_ignores_keyscan_comments(self) -> None:
        with tempfile.TemporaryDirectory() as temporary_directory:
            temporary_path = Path(temporary_directory)
            matching_key = temporary_path / "matching"
            unrelated_key = temporary_path / "unrelated"
            for key_path in (matching_key, unrelated_key):
                subprocess.run(
                    ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key_path)],
                    check=True,
                    capture_output=True,
                    text=True,
                )

            def known_hosts_line(key_path: Path) -> str:
                key_type, key_blob, *_ = key_path.with_suffix(".pub").read_text(
                    encoding="utf-8"
                ).split()
                return f"example.com {key_type} {key_blob}"

            matching_line = known_hosts_line(matching_key)
            keyscan_fixture = temporary_path / "keyscan-output"
            keyscan_fixture.write_text(
                "\n".join(
                    (
                        "# example.com:22 SSH-2.0-test-server",
                        known_hosts_line(unrelated_key),
                        "# example.com:22 SSH-2.0-test-server",
                        "example.com not-a-key invalid-data",
                        matching_line,
                    )
                )
                + "\n",
                encoding="utf-8",
            )

            fake_bin = temporary_path / "bin"
            fake_bin.mkdir()
            fake_keyscan = fake_bin / "ssh-keyscan"
            fake_keyscan.write_text(
                '#!/usr/bin/env bash\nexec /bin/cat "$SSH_KEYSCAN_FIXTURE"\n',
                encoding="utf-8",
            )
            fake_keyscan.chmod(0o755)
            fake_timeout = fake_bin / "timeout"
            fake_timeout.write_text(
                '#!/usr/bin/env bash\nshift\nexec "$@"\n',
                encoding="utf-8",
            )
            fake_timeout.chmod(0o755)

            fingerprint = subprocess.run(
                ["ssh-keygen", "-lf", str(matching_key.with_suffix(".pub")), "-E", "sha256"],
                check=True,
                capture_output=True,
                text=True,
            ).stdout.split()[1]
            home = temporary_path / "home"
            github_environment = temporary_path / "github-env"
            environment = os.environ.copy()
            environment.update(
                {
                    "PATH": f"{fake_bin}:{environment['PATH']}",
                    "HOME": str(home),
                    "SSH_KEYSCAN_FIXTURE": str(keyscan_fixture),
                    "REMOTE_HOST": "example.com",
                    "REMOTE_USER": "deploy",
                    "REMOTE_PATH": "/srv/alittlemore-dev",
                    "SSH_HOST_KEY_FINGERPRINT": fingerprint,
                    "SSH_PRIVATE_KEY": "test-private-key",
                    "GITHUB_RUN_ID": "123",
                    "GITHUB_RUN_ATTEMPT": "1",
                    "GITHUB_ENV": str(github_environment),
                }
            )

            result = subprocess.run(
                ["bash", str(SSH_CONFIGURE_SCRIPT)],
                cwd=ROOT,
                env=environment,
                check=False,
                capture_output=True,
                text=True,
                timeout=5,
            )

            self.assertEqual(0, result.returncode, result.stderr)
            self.assertEqual(
                [matching_line],
                (home / ".ssh/known_hosts").read_text(encoding="utf-8").splitlines(),
            )


if __name__ == "__main__":
    unittest.main()
