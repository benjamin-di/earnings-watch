import subprocess
import sys
from pathlib import Path


def test_offline_example_keeps_only_the_call_time(tmp_path):
    script = Path(__file__).resolve().parents[1] / "examples" / "timing.py"
    output = subprocess.check_output([sys.executable, str(script)], cwd=tmp_path, text=True)
    assert sorted(line.split() for line in output.splitlines()) == [
        ["2026-12-28", "earnings", "time", "unknown"],
        ["2026-12-28", "earnings-call", "09:00", "America/New_York"],
    ]
