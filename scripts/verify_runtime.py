"""Pre-import checks for source-based Meshpoint installs and updates.

Run with the installation's venv Python -IB. Never load application code or
touch config, data, plugins, HAL libraries or a serial port.
"""

from __future__ import annotations

import argparse
import importlib
import importlib.metadata
from importlib.machinery import EXTENSION_SUFFIXES, PathFinder
import os
from pathlib import Path
import re
import sys
import tempfile

SDK = "2.3.14"
ROOT = Path(__file__).resolve().parents[1]
# Match generated siblings only. Keep unmatched standalone libraries intact.
# Debian ARM Python also loads .abi3-aarch64-linux-gnu.so. Include the
# interpreter's exact suffixes before the generic .so fallback and any
# recognizable leftovers from a different Python or architecture.
NATIVE = "|".join(
    re.escape(x) for x in sorted(EXTENSION_SUFFIXES, key=len, reverse=True)
)
GENERATED = re.compile(
    rf"^(.+?)(?:{NATIVE}|(?:\.(?:cpython-[^.]+|abi3(?:-[^.]+)?|pypy[^.]*))?\.(?:so|py[co]))$"
)
CRITICAL = (
    "src",
    "src.api",
    "src.api.server",
    "src.config",
    "src.provisioned_identity",
    "src.api.update",
    "src.api.update.apply",
    "src.api.update.identity",
    "src.api.routes",
    "src.api.routes.upstream_config_routes",
    "src.api.routes.system_config_routes",
    "src.api.upstream_client",
    "src.api.public_native",
    "src.api.public_advert",
    "src.coordinator",
    "src.log_format",
    "src.radio",
    "src.radio.receive_policy",
    "src.capture",
    "src.capture.meshcore_usb_source",
    "src.capture.meshcore_serial",
    "src.capture.concentrator_source",
    "src.decode",
    "src.decode.meshtastic_decoder",
    "src.decode.crypto_service",
)


def _walk_failed(error):
    raise error


def generated_files(root):
    """Limit quarantine to source-backed Python modules inside the application."""
    tree = root / "src"
    if tree.is_symlink() or not tree.is_dir():
        raise ValueError("Expected a regular source directory")
    for folder, directories, files in os.walk(tree, onerror=_walk_failed):
        base = Path(folder)
        if any((base / name).is_symlink() for name in directories + files):
            raise ValueError("Refusing links inside the source tree")
        for name in files:
            item = base / name
            if base.name == "__pycache__":
                if (
                    name.endswith((".pyc", ".pyo"))
                    and (base.parent / (name.split(".")[0] + ".py")).is_file()
                ):
                    yield item
                continue
            match = GENERATED.fullmatch(name)
            if match and (base / (match[1] + ".py")).is_file():
                if not item.is_file():
                    raise ValueError("Unexpected generated module type")
                yield item


def quarantine(root):
    # Gather and validate everything before moving the first file. A retry
    # after interruption continues without replacing a previous quarantine.
    files = list(generated_files(root))
    if not files:
        return
    folder = Path(tempfile.mkdtemp(prefix=".meshpoint-stale-", dir=root))
    for item in files:
        target = folder / item.relative_to(root)
        target.parent.mkdir(parents=True, exist_ok=True)
        item.rename(target)
    print(f"Set aside {len(files)} generated files in {folder.name}")


def verify_sources(root):
    for item in generated_files(root):
        # Python may create fresh tagged caches after the service starts.
        if item.parent.name != "__pycache__":
            raise ValueError("Stale extension or legacy bytecode in application")
    importlib.invalidate_caches()
    for name in CRITICAL:
        path = root.joinpath(*name.split("."))
        expected = path / "__init__.py" if path.is_dir() else path.with_suffix(".py")
        spec = PathFinder.find_spec(name, [str(path.parent)])
        if spec is None or not spec.origin or Path(spec.origin) != expected:
            raise ValueError(f"Missing or shadowed source module: {name}")


def verify_environment():
    if (
        Path(sys.prefix).resolve() != (ROOT / "venv").resolve()
        or sys.prefix == sys.base_prefix
    ):
        raise ValueError("Expected the Meshpoint virtual environment")
    if importlib.metadata.version("meshcore") != SDK:
        raise ValueError(f"MeshCore {SDK} required for verified USB announcements")
    if PathFinder.find_spec("meshcore", [str(ROOT)]) is not None:
        raise ValueError("Local files shadow the installed SDK")
    from meshcore import serial_cx

    if (
        not Path(serial_cx.__file__)
        .resolve()
        .is_relative_to(Path(sys.prefix).resolve())
    ):
        raise ValueError("MeshCore loaded outside the virtual environment")
    # Constructing the SDK framer doesn't open a port. Older readers use
    # frame_size and cannot supply the verified receive-log hook.
    cx = serial_cx.SerialConnection("offline-check", 115200)
    if (
        getattr(cx, "frame_expected_size", None) != 0
        or not callable(getattr(cx, "set_reader", None))
        or not callable(getattr(cx, "set_disconnect_callback", None))
    ):
        raise ValueError("Incompatible MeshCore serial reader")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--quarantine", action="store_true")
    args = parser.parse_args()
    if args.quarantine:
        quarantine(ROOT)
    verify_sources(ROOT)
    if not args.quarantine:
        verify_environment()


if __name__ == "__main__":
    try:
        main()
    except (
        OSError,
        ValueError,
        ImportError,
        importlib.metadata.PackageNotFoundError,
    ) as exc:
        sys.exit(f"Meshpoint runtime check failed: {exc}")
