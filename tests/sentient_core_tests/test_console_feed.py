"""The console window shows a short plain-language feed; daemon_debug.log keeps everything."""
from __future__ import annotations

import io
import re
import subprocess
import sys
from pathlib import Path

from sentient_core import console

ROOT = Path(__file__).resolve().parents[2]


def test_a_feed_line_is_timestamped_and_coloured_by_kind(capsys) -> None:
    screen = io.StringIO()
    console.attach(screen)
    try:
        console.feed("Fargoth: Hello,\n   outlander.", "npc")
        console.feed("Bios ready.", "quiet", log=False)
    finally:
        console.attach(None)

    lines = screen.getvalue().splitlines()
    assert re.fullmatch(r"\x1b\[93m\d\d:\d\d:\d\d  Fargoth: Hello, outlander\.\x1b\[0m", lines[0])
    assert lines[1].startswith(console.STYLES["quiet"]) and lines[1].endswith("Bios ready.\x1b[0m")
    logged = capsys.readouterr().out
    assert "[FEED]" in logged and "Fargoth: Hello, outlander." in logged and "Bios ready." not in logged


def test_plain_drops_the_tag_and_fits_one_line() -> None:
    assert console.plain("[AI CORE ERROR]   Failed to save:\n disk full") == "Failed to save: disk full"
    assert console.plain("x" * 300, limit=20) == "x" * 17 + "..."


def _run_in(folder: Path, code: str) -> str:
    script = f"import sys; sys.path.insert(0, {str(ROOT)!r})\n{code}"
    result = subprocess.run([sys.executable, "-B", "-c", script], cwd=folder, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout


def test_the_window_shows_problems_in_plain_words_and_the_log_keeps_everything(tmp_path) -> None:
    out = _run_in(tmp_path, """
import io, main
from sentient_core import console
screen = io.StringIO()
console.attach(screen)
log = main.Logger("daemon_debug.log")
log.write("[AI CORE HUB] routine line\\n")
log.write("[AI CORE ERROR] Failed to save memory: disk full\\n")
log.write("[API WARNING] HTTP 503 received for model 'x'. Retrying\\n")
log.write("Traceback (most recent call last):\\n  File 'x', line 1\\nValueError: boom\\n")
sys.__stdout__.write(screen.getvalue())
""")
    log_text = (tmp_path / "daemon_debug.log").read_text(encoding="utf-8")

    assert "routine line" not in out
    assert "Failed to save memory: disk full" in out and "[AI CORE ERROR]" not in out
    assert "HTTP 503 received for model 'x'. Retrying" in out
    assert out.count("Unexpected error. The details are in daemon_debug.log.") == 1
    for line in ("routine line", "[AI CORE ERROR] Failed to save memory", "[API WARNING] HTTP 503", "ValueError: boom"):
        assert line in log_text


def test_the_players_turn_reads_naturally(tmp_path) -> None:
    out = _run_in(tmp_path, """
import io, main
from sentient_core import console
screen = io.StringIO()
console.attach(screen)
request = {"player_data": {"name": "Booska"}}
main._feed_player_turn(request, "Greet the player.", "Indrele Rathryon", True)
main._feed_player_turn(request, "The player handed over 10 Gold to you.", "Indrele Rathryon", False)
main._feed_player_turn(request, "Have you seen   anyone suspicious?", "Indrele Rathryon", False)
sys.__stdout__.write(re.sub(r"\\x1b\\[[0-9;]*m|\\d\\d:\\d\\d:\\d\\d  ", "", screen.getvalue()))
""".replace("import io, main", "import io, re, main"))

    assert out.splitlines()[-3:] == [  # the lines before these are the [FEED] copies for the log
        "Booska approaches Indrele Rathryon.",
        "Booska handed over 10 Gold to Indrele Rathryon.",
        "Booska: Have you seen anyone suspicious?",
    ]
