"""One-command volunteer history check/export; no installation or upload."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import urllib.request

BASE = "https://raw.githubusercontent.com/KMX415/meshpoint/"
WORKERS = {
    "export": ("b7d95e0c69e978ad6447a48ef9210394313ece54/scripts/export_signal_history.py",
               "3fca983e9daf1f7267fee34c45a9587aefe4acfbff738c85088321ef59da0417"),
    "check": ("4203560d338976bc71aa0de080be9bd917dff67d/scripts/inspect_signal_retention.py",
              "840987c37a2182ae47f24294a1274ce1f103f280b9581c663adc19ea6c1cd1b8"),
}
MAX_OUTPUT = 2 * 1024 * 1024
BOOTSTRAP = r"""
import json, os, sys
if getattr(os, 'geteuid', lambda: -1)() == 0:
    print('Reader will not run as root.', file=sys.stderr)
    raise SystemExit(1)
namespace = {'__name__': 'verified_signal_worker'}
try:
    exec(compile(sys.stdin.buffer.read(), '<verified-signal-worker>', 'exec'), namespace)
    if sys.argv[1] == 'export':
        result = namespace['read_sample'](sys.argv[2], json.loads(sys.argv[3]))
    else:
        result = namespace['inspect'](sys.argv[2])
    print(json.dumps(result, separators=(',', ':'), allow_nan=False))
except Exception as exc:
    if type(exc).__name__ == 'ExportError':
        print(str(exc), file=sys.stderr)
    else:
        print('Could not read the database safely (' + type(exc).__name__ + '). Stop and share this error.', file=sys.stderr)
    raise SystemExit(1)
"""


class LaunchError(Exception):
    """Operator-facing error without database contents or credentials."""


def download(mode):
    resource, expected = WORKERS[mode]
    with urllib.request.urlopen(BASE + resource, timeout=30) as response:
        source = response.read(131073)
    if len(source) > 131072 or hashlib.sha256(source).hexdigest() != expected:
        raise LaunchError("Download verification failed. Nothing was run; stop and share this message.")
    return source


def service_account_needed(database):
    try:
        if not database.is_file():
            raise LaunchError("Database not found at the standard path. Stop and ask for help; nothing was created.")
        return not os.access(database, os.R_OK)
    except PermissionError:
        return True


def reader_command(database, mode, dates, service_user):
    command = [sys.executable, "-I", "-B", "-c", BOOTSTRAP, mode, str(database), json.dumps(dates)]
    if not service_account_needed(database):
        return command
    import pwd
    try:
        account = pwd.getpwnam(service_user)
    except KeyError:
        raise LaunchError("Meshpoint service account not found. Stop and ask for help.") from None
    if account.pw_uid == 0:
        raise LaunchError("Refusing to run the reader as root.")
    print("Your login cannot read Meshpoint's database. Using its existing service account.")
    print("If prompted, enter your Linux login password locally. No permissions or settings will change.", flush=True)
    # sudo reads authentication from the terminal, never from the script/input pipe.
    auth = subprocess.run(["sudo", "-u", service_user, "-v"], timeout=120, check=False)
    if auth.returncode:
        raise LaunchError("Service-account access was not approved. Nothing was read; stop and share this message.")
    return ["sudo", "-n", "-u", service_user, "--", "/usr/bin/python3", *command[1:]]


def collect(source, command, mode):
    result = subprocess.run(command, input=source, capture_output=True, timeout=15, check=False)
    if result.returncode:
        # Only the pinned worker produces these messages; never print raw data/stdout on failure.
        error = result.stderr.decode("utf-8", errors="replace").strip()
        raise LaunchError(error[:600] or "Reader failed. Stop and share this message.")
    if len(result.stdout) > MAX_OUTPUT:
        raise LaunchError("Result exceeded the file limit. No sample saved.")
    try:
        payload = json.loads(result.stdout)
    except (ValueError, UnicodeError):
        raise LaunchError("Reader did not produce a valid report. No sample saved.") from None
    if (not isinstance(payload, dict) or payload.get("schema") != 1
            or (mode == "export" and (payload.get("kind") != "meshpoint-signal-sample"
                                      or payload.get("indexed_query_finished") is not True))
            or (mode == "check" and payload.get("missing_required_columns"))):
        raise LaunchError("Database/report format was not supported. Stop and share this message.")
    return payload


def save(output, payload):
    body = (json.dumps(payload, separators=(",", ":"), allow_nan=False) + "\n").encode("utf-8")
    if len(body) > MAX_OUTPUT:
        raise LaunchError("Result exceeded the file limit. No sample saved.")
    fd, temporary = tempfile.mkstemp(prefix=".meshpoint-sample-", dir=output.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(body)
            stream.flush()
            os.fsync(stream.fileno())
        os.link(temporary, output)
    finally:
        Path(temporary).unlink(missing_ok=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("check", "export"))
    parser.add_argument("dates", nargs="*")
    parser.add_argument("--database", type=Path, default=Path("/opt/meshpoint/data/concentrator.db"))
    parser.add_argument("--service-user", default="meshpoint")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    try:
        if getattr(os, "geteuid", lambda: 0)() == 0:
            raise LaunchError("Paste this command as your normal Linux login, without sudo. It will request service-account access only if needed.")
        if args.mode == "export":
            try:
                parsed = [datetime.strptime(d, "%Y-%m-%d").date() for d in args.dates]
            except ValueError:
                raise LaunchError("Use dates in YYYY-MM-DD format.") from None
            if (not 1 <= len(parsed) <= 3 or len(set(parsed)) != len(parsed)
                    or max(parsed) >= datetime.now(timezone.utc).date()
                    or min(parsed).year < 1970 or (max(parsed) - min(parsed)).days > 31):
                raise LaunchError("Choose one to three past UTC dates within 31 days.")
            label = "signal-sample-" + "_".join(d.isoformat() for d in parsed)
        else:
            if args.dates:
                raise LaunchError("History check does not take dates.")
            label = "history-check-" + datetime.now(timezone.utc).strftime("%Y%m%d")
        output = (args.output or Path.home() / (label + ".json")).absolute()
        if output.exists() or output.is_symlink():
            raise LaunchError("A report with this name already exists. Send that file; do not rerun or overwrite it.")
        source = download(args.mode)
        command = reader_command(args.database, args.mode, args.dates, args.service_user)
        print("Checking retained history..." if args.mode == "check" else "Preparing your small signal sample...", flush=True)
        result = collect(source, command, args.mode)
        save(output, result)
    except (LaunchError, OSError, subprocess.TimeoutExpired) as exc:
        message = str(exc) if isinstance(exc, LaunchError) else "Download, access or time limit failed. Stop and share this message; do not retry repeatedly."
        print(message, file=sys.stderr)
        return 1
    print("Report ready." if args.mode == "check" else "Export ready.")
    print("Send this file privately to the person who requested it:")
    print(output)
    if args.mode == "check" and not result.get("scan_complete"):
        print("The check reached its limit; this partial report is still useful. Do not rerun.")
    if args.mode == "export":
        print(f"{len(result['observations'])} signal observations. Missing dates remain gaps.")
    print("Nothing was uploaded. Meshpoint settings and service were not changed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
