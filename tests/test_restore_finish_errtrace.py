"""Exercise the real restore function and error handler without live services."""
import os
from pathlib import Path
import re
import shutil
import subprocess

import pytest


def test_restore_function_failure_attempts_service_restart(tmp_path):
    bash = ("C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash"))
    if not bash or not Path(bash).is_file():
        pytest.skip("Bash is unavailable")
    source = (Path(__file__).parents[1] / "scripts/restore_finish.sh").read_text()
    options = re.search(r"^set -[A-Za-z]+ pipefail$", source, re.MULTILINE).group()
    def function(name):
        return re.search(r"^" + name + r"\(\) \{.*?^\}", source, re.MULTILINE | re.DOTALL).group()
    # Only extract function definitions and the ERR trap. Never execute the
    # production script's top-level restore, filesystem or service operations.
    error_handler = function("_on_error").replace("/usr/bin/systemctl", "fake_systemctl")
    trap = re.search(r"^trap .* ERR$", source, re.MULTILINE).group()
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "file").write_text("keep")
    script = "\n".join([
        options, 'MESHPOINT_DIR="$PWD"', 'SERVICE="test-meshpoint"',
        'log() { echo "$*"; }',
        'fake_systemctl() { echo "SERVICE:$*"; }',
        'rm() { return 23; }',
        function("_should_skip_data_entry"), function("_clear_live_data_tree"),
        error_handler, trap, "_clear_live_data_tree", 'echo "UNREACHABLE"',
    ])
    result = subprocess.run([bash, "-c", script], cwd=tmp_path, capture_output=True, text=True, timeout=10)
    assert result.returncode == 23, result.stderr
    assert "SERVICE:start test-meshpoint" in result.stdout
    assert "UNREACHABLE" not in result.stdout
    assert (tmp_path / "data" / "file").read_text() == "keep"
