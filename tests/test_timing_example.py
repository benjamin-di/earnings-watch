import subprocess
import sys
from pathlib import Path


def test_offline_example_keeps_only_the_call_time_until_results_time_confirmed(tmp_path):
    script = Path(__file__).resolve().parents[1] / "examples" / "timing.py"
    output = subprocess.check_output([sys.executable, str(script)], cwd=tmp_path, text=True)
    original, updated = output.split("Updated announcement")
    call = "earnings-call  2026-12-28T09:00:00-05:00"
    assert call in original and call in updated
    assert "earnings  2026-12-28 (all day)" in original
    assert "earnings  2026-12-28T07:00:00-05:00" in updated
