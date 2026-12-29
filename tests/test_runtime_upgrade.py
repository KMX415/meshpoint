"""Offline checks. Never run the installer, contact systemd or open a device."""

from pathlib import Path
import runpy
import tempfile
import unittest
import unittest.mock


ROOT = Path(__file__).resolve().parents[1]
GUARD = runpy.run_path(str(ROOT / "scripts/verify_runtime.py"))


class UpgradeRuntimeTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        # Only stub source paths. Executing any one would be a test failure.
        for name in GUARD["CRITICAL"]:
            path = self.root.joinpath(*name.split("."))
            if any(other.startswith(name + ".") for other in GUARD["CRITICAL"]):
                path /= "__init__.py"
            else:
                path = path.with_suffix(".py")
            self.seed(path, b"raise AssertionError('unexpected import')")

    def seed(self, path, content=b"sentinel"):
        path = self.root / path
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(content)
        return path

    def test_rollback_dependencies_required_before_restart(self):
        for name in ("src.provisioned_identity", "src.api.update.identity"):
            with self.subTest(module=name):
                path = self.root.joinpath(*name.split(".")).with_suffix(".py")
                original = path.read_bytes()
                path.unlink()
                with self.assertRaisesRegex(ValueError, "Missing or shadowed"):
                    GUARD["verify_sources"](self.root)
                path.write_bytes(original)

    def test_block_then_quarantine_only_source_backed_files(self):
        keep = [
            self.seed(path)
            for path in (
                "src/hal/vendor.so",
                "config/local.yaml",
                "data/file",
                "venv/lib/api.so",
            )
        ]
        stale = [
            self.seed(path)
            for path in (
                "src/api/__init__.so",
                "src/api/upstream_client.abi3.so",
                "src/api/upstream_client.abi3-aarch64-linux-gnu.so",
                "src/api/routes/upstream_config_routes.abi3.so",
                "src/radio/receive_policy.so",
                "src/capture/meshcore_serial.pyc",
                "src/capture/meshcore_usb_source.cpython-311-aarch64-linux-gnu.so",
                "src/decode/meshtastic_decoder.pyc",
                "src/__pycache__/coordinator.cpython-312.pyc",
            )
        ]
        with self.assertRaises(ValueError):
            GUARD["verify_sources"](self.root)
        GUARD["quarantine"](self.root)
        GUARD["verify_sources"](self.root)
        GUARD["quarantine"](self.root)
        (folder,) = self.root.glob(".meshpoint-stale-*")
        for path in stale:
            self.assertFalse(path.exists())
            self.assertEqual(
                (folder / path.relative_to(self.root)).read_bytes(), b"sentinel"
            )
        for path in keep:
            self.assertEqual(path.read_bytes(), b"sentinel")

    def test_reject_link_before_moving_any_files(self):
        old = self.seed("src/api/upstream_client.so")
        marker = self.seed("data/other/module.so")
        try:
            (self.root / "src/link").symlink_to(marker.parent, target_is_directory=True)
        except OSError as exc:
            self.skipTest(str(exc))
        with self.assertRaises(ValueError):
            GUARD["quarantine"](self.root)
        self.assertTrue(old.exists())
        self.assertTrue(marker.exists())

    def test_missing_candidate_cannot_pass(self):
        (self.root / "src/api/public_advert.py").unlink()
        with self.assertRaises(ValueError):
            GUARD["verify_sources"](self.root)

    def test_requirements_and_guard_use_the_same_sdk(self):
        deps = (ROOT / "requirements.txt").read_text(encoding="utf-8").splitlines()
        self.assertEqual(
            [dep for dep in deps if dep.startswith("meshcore")],
            ["meshcore==" + GUARD["SDK"]],
        )

    def test_installer_keeps_both_private_settings_files(self):
        installer = (ROOT / "scripts/install.sh").read_text(encoding="utf-8")
        for path in ("local.yaml", "openhop-auth.json"):
            self.assertIn(f"--exclude='/config/{path}'", installer)

    def test_cleanup_works_without_a_pending_update_marker(self):
        with unittest.mock.patch.dict(GUARD["main"].__globals__, {"ROOT": self.root}), \
                unittest.mock.patch("sys.argv", ["verify_runtime.py", "--quarantine"]):
            GUARD["main"]()
        self.assertFalse((self.root / ".meshpoint-upgrade-pending").exists())


if __name__ == "__main__":
    unittest.main()
