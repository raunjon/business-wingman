"""Wingman is open source: the tracked files name no particular business, host or server (BW-134).

The first business built on Wingman, its staging hosts and its server stay out of the public
tree; deployment values come from settings (deploy/README.md). The patterns are put together
from pieces so this file doesn't match them itself.
"""

import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

FORBIDDEN = [
    "thirty" + r"[ _.-]?" + "plus",
    "ran" + "win" + r"[ _.-]?" + "labs",
    "rw" + "labs",
    r"10\.0\.0\." + "135",
    "rau" + "nak@",
]


def _tracked_matches() -> str:
    result = subprocess.run(
        ["git", "grep", "-n", "-I", "-i", "-E", "|".join(FORBIDDEN)],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    # git grep exits 1 when nothing matches.
    assert result.returncode in (0, 1), result.stderr
    return result.stdout


@pytest.mark.skipif(
    shutil.which("git") is None or not (ROOT / ".git").exists(),
    reason="needs a git checkout",
)
def test_tracked_files_name_no_business_host_or_server():
    assert _tracked_matches() == ""
