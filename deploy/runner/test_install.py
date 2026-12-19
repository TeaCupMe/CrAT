"""Linux sandbox tests. No calls to a live system manager, user database or API."""

import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

if sys.platform != "linux":
    raise unittest.SkipTest("Ubuntu systemd installer")

if __package__:
    from . import install
else:
    import install

INSTALLED = False


class ReleaseInputs(unittest.TestCase):
    def test_both_manifest_files_affect_release_id(self) -> None:
        self.assertEqual(set(install.H2_MANIFESTS), {"SHA256SUMS", "pa1-brr136/SHA256SUMS"})
        current = install.revision()
        for key in tuple(install.H2_MANIFESTS):
            with patch.dict(install.H2_MANIFESTS):
                del install.H2_MANIFESTS[key]
                self.assertNotEqual(install.revision(), current)


class StagedInstall(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.app = self.root / "app"
        self.app.mkdir()
        self.state = self.root / "state"
        self.unit = self.root / "crat-runner.service"
        self.builds = 0
        self.active = "inactive"
        self.broken = False
        self.revision = "first"
        self.actual = install.run
        replacements = {
            "run": self.fake,
            "account": lambda **_: (os.getuid(), os.getgid()),
            "APP": self.app,
            "STATE": self.state,
            "UNIT": self.unit,
            "revision": lambda: self.revision,
        }
        self.enterContext(patch.multiple(install, **replacements))

    def fake(self, *command: str | Path, **env: str) -> str:
        args = [str(part) for part in command]
        if args[:2] == ["systemctl", "show"]:
            if self.active == "unknown":
                raise subprocess.CalledProcessError(4, args)
            return self.active
        if args == ["systemctl", "daemon-reload"]:
            return ""
        if command[0] == install.UV:
            self.assertEqual(
                args[1:],
                [
                    "--no-config",
                    "sync",
                    "--locked",
                    "--no-dev",
                    "--no-editable",
                    "--package",
                    "crat-runner",
                    "--managed-python",
                    "--python",
                    "3.12.15",
                ],
            )
            directory = Path(env["UV_PROJECT_ENVIRONMENT"])
            self.assertTrue(directory.is_relative_to(self.app))
            self.assertEqual(Path(env["UV_PYTHON_INSTALL_DIR"]), self.app / "python")
            self.builds += 1
            if INSTALLED:
                # The optional offline API image already contains the locked runner.
                directory.symlink_to("/app/.venv", target_is_directory=True)
            else:
                (directory / "bin").mkdir(parents=True)
                (directory / "bin/crat-runner").touch(mode=0o755)
            return ""
        if args[:2] == ["systemd-analyze", "verify"]:
            if shutil.which("systemd-analyze"):
                return self.actual(*command)
            return ""
        if args[:4] == ["runuser", "-u", "crat-runner", "--"]:
            if self.broken and not args[4].endswith("/python"):
                return '{"virtual":true,"status":"driver_error"}'
            if args[4].endswith("/python"):
                self.assertEqual(args[5:], ["-I", "--version"])
            else:
                self.assertEqual(args[5:7], ["virtual", "--profile"])
                self.assertEqual(args[8:], ["--case", "normal"])
                self.assertIn(Path(args[7]).name, install.PROFILES)
            if INSTALLED:
                return self.actual(*command[4:])
            if args[4].endswith("/python"):
                return "Python 3.12.15"
            return '{"virtual":true,"status":"ok"}'
        raise AssertionError(f"Unexpected process {args[0]}")

    def test_reinstall_and_update_preserve_registration_and_journal(self) -> None:
        install.install(update=False)
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o700)
        before = {}
        for name in ("identity.json", "controller.sqlite", "owner.sqlite", "bindings.json"):
            path = self.state / name
            path.write_bytes(os.urandom(64))
            path.chmod(0o600)
            before[path] = (path.stat().st_ino, path.read_bytes())
        install.install(update=False)
        self.assertEqual(self.builds, 1)
        self.revision = "second"
        install.install(update=True)
        self.assertEqual(self.builds, 2)
        self.assertEqual((self.app / "current").resolve(), self.app / "releases/second")
        self.assertTrue((self.app / "releases/first/ready").is_file())
        for source, name in install.H2_MANIFESTS.items():
            self.assertEqual(
                (self.app / "current" / name).read_bytes(),
                (install.REPO / "firmware/f411" / source).read_bytes(),
            )
        for name in install.PI_EXAMPLES:
            self.assertEqual(
                (self.app / "current" / Path(name).name).read_bytes(),
                (install.REPO / "examples" / name).read_bytes(),
            )
        self.assertTrue(
            all((p.stat().st_ino, p.read_bytes()) == original for p, original in before.items())
        )

    def test_verification_failure_keeps_current_release(self) -> None:
        install.install(update=False)
        self.revision = "broken"
        self.broken = True
        with self.assertRaises(ValueError):
            install.install(update=True)
        self.assertEqual((self.app / "current").resolve(), self.app / "releases/first")

    def test_unknown_unit_is_only_allowed_before_first_install(self) -> None:
        self.active = "unknown"
        install.install(update=False)
        with self.assertRaises(subprocess.CalledProcessError):
            install.install(update=True)

    def test_running_service_blocks_update(self) -> None:
        self.active = "active"
        with self.assertRaises(ValueError):
            install.install(update=False)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.builds, 0)

    def test_unsafe_identity_and_directory_are_not_overwritten(self) -> None:
        self.state.symlink_to(self.app, target_is_directory=True)
        with self.assertRaises(ValueError):
            install.install(update=False)
        self.state.unlink()
        self.state.mkdir(mode=0o700)
        identity = self.state / "identity.json"
        identity.touch(mode=0o600)
        identity.chmod(0o644)
        with self.assertRaises(ValueError):
            install.install(update=False)
        identity.unlink()
        identity.symlink_to(self.app / "other")
        with self.assertRaises(ValueError):
            install.install(update=False)
        self.assertTrue(identity.is_symlink())
        self.assertEqual(self.builds, 0)

    def test_unit_runs_only_virtual_service(self) -> None:
        install.install(update=False)
        lines = self.unit.read_text().splitlines()
        self.assertEqual(
            [line for line in lines if line.startswith("Exec")],
            [
                "ExecStart=/opt/crat-runner/current/venv/bin/crat-runner "
                "serve-virtual --state /var/lib/crat-runner"
            ],
        )
        self.assertFalse(
            any(line.startswith(("Environment", "SupplementaryGroups")) for line in lines)
        )
        for directive in (
            "PrivateDevices=yes",
            "User=crat-runner",
            "Group=crat-runner",
            "StateDirectoryMode=0700",
            "UMask=0077",
            "ProtectSystem=strict",
            "RestartPreventExitStatus=2",
            "ConditionPathExists=/var/lib/crat-runner/identity.json",
        ):
            self.assertIn(directive, lines)

    def test_optional_monitor_has_separate_identity_and_device_policy(self) -> None:
        install.install(update=False)
        self.assertFalse((self.root / "crat-monitor.service").exists())
        source = (install.REPO / "deploy/runner/crat-monitor.service").read_text()
        lines = source.splitlines()
        self.assertEqual(
            [line for line in lines if line.startswith("Exec")],
            [
                "ExecStart=/opt/crat-runner/current/venv/bin/crat-runner "
                "monitor-pi --state /var/lib/crat-monitor --map /etc/crat-runner/pi3-map.json"
            ],
        )
        self.assertEqual(
            [line for line in lines if line.startswith("Device")],
            ["DevicePolicy=closed", "DeviceAllow=/dev/gpiochip0 r"],
        )
        for directive in (
            "User=crat-monitor",
            "Group=crat-monitor",
            "StateDirectory=crat-monitor",
            "StateDirectoryMode=0700",
            "ConditionPathExists=/var/lib/crat-monitor/monitor-identity.json",
            "NoNewPrivileges=yes",
            "ProtectSystem=strict",
        ):
            self.assertIn(directive, lines)
        if shutil.which("systemd-analyze"):
            candidate = self.root / "crat-monitor.service"
            candidate.write_text(
                source.replace("/opt/crat-runner/current/venv/bin/crat-runner", "/bin/true")
            )
            self.actual("systemd-analyze", "verify", candidate)

    def test_arm_userspace_and_word_size(self) -> None:
        with patch(
            "platform.freedesktop_os_release", return_value={"ID": "ubuntu", "VERSION_ID": "24.04"}
        ):
            for architecture, bits in (("armhf", "32"), ("arm64", "32"), ("armv7l", "64")):
                with (
                    patch.object(install, "run", side_effect=[architecture, bits]),
                    self.assertRaises(ValueError),
                ):
                    install.platform_check()
            with patch.object(install, "run", side_effect=["arm64", "64"]):
                self.assertEqual(install.platform_check(), "arm64")


if __name__ == "__main__":
    if "--installed-runtime" in sys.argv:
        sys.argv.remove("--installed-runtime")
        INSTALLED = True
    unittest.main(verbosity=2)
