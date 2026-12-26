import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "examples" / "changes.py"


def compare(tmp_path, *files):
    return subprocess.run(
        [sys.executable, str(SCRIPT), *files], cwd=tmp_path, text=True, capture_output=True
    )


def test_sample_marks_removed_and_added_percentages(tmp_path):
    result = compare(tmp_path)
    assert result.returncode == 0
    assert "[-12%-] {+27%+}" in result.stdout


def test_local_excerpts_show_only_changes_in_input_order(tmp_path):
    for name, amount in [("before", "€10"), ("after", "€16")]:
        (tmp_path / name).write_text(
            f"Outlook\n\nCosts rose to {amount} per unit.", encoding="utf-8"
        )
    result = compare(tmp_path, "before", "after")
    assert result.returncode == 0
    assert result.stdout.strip() == "Costs rose to [-€10-] {+€16+} per unit."
    same = compare(tmp_path, "after", "after")
    assert same.returncode == 0
    assert "No text changes" in same.stdout


@pytest.mark.parametrize("invalid", [b"", b"\xff", b"x" * 10_001, b"\x1b[31m"])
def test_bad_input_never_falls_back_to_sample(tmp_path, invalid):
    (tmp_path / "old").write_text("Earlier disclosure")
    (tmp_path / "new").write_bytes(invalid)
    result = compare(tmp_path, "old", "new")
    assert result.returncode == 2
    assert not result.stdout


def test_refuses_silently_capped_comparison(tmp_path):
    for version in ("old", "new"):
        text = "\n\n".join(f"Item {i} {version}\n\nAnchor {i}" for i in range(251))
        (tmp_path / version).write_text(text)
    result = compare(tmp_path, "old", "new")
    assert result.returncode == 2
    assert not result.stdout
    assert "shorter excerpts" in result.stderr
