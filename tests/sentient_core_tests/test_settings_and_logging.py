"""The shared settings reader, the verbose-logging switch, daemon log rotation, and
the startup provider line.

The daemon checks run in a fresh interpreter inside a temporary folder, so the
live daemon_debug.log is never touched.
"""
from __future__ import annotations

import http.server
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from sentient_core import settings

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def reset_debug_cache(monkeypatch):
    monkeypatch.setattr(settings, "_debug_cache", None)


def test_environment_value_wins_over_env_file(tmp_path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("SENTIENT_DEBUG=0\n", encoding="utf-8")

    assert settings.read_setting("SENTIENT_DEBUG", {"SENTIENT_DEBUG": "1"}, env_file) == "1"


def test_env_file_value_is_read_without_quotes_or_spaces(tmp_path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text('# SENTIENT_DEBUG=1\nOTHER=x\nSENTIENT_DEBUG = "true"\n', encoding="utf-8")

    assert settings.read_setting("SENTIENT_DEBUG", {}, env_file) == "true"


def test_missing_setting_is_none(tmp_path) -> None:
    assert settings.read_setting("SENTIENT_DEBUG", {}, tmp_path / ".env") is None
    assert settings.read_setting("SENTIENT_DEBUG", {}, None) is None


@pytest.mark.parametrize("value,expected", [
    ("1", True), ("true", True), ("ON", True), ("0", False), ("", False),
])
def test_debug_switch_values(value, expected) -> None:
    assert settings.debug_enabled({"SENTIENT_DEBUG": value}, None, refresh=True) is expected


def test_debug_lines_print_only_when_enabled(capsys) -> None:
    settings.debug_enabled({}, None, refresh=True)
    settings.debug("hidden trace")
    settings.debug_enabled({"SENTIENT_DEBUG": "1"}, None, refresh=True)
    settings.debug("visible trace")

    out = capsys.readouterr().out
    assert "hidden trace" not in out
    assert "visible trace" in out


def _run_in(folder: Path, code: str) -> subprocess.CompletedProcess:
    script = f"import sys; sys.path.insert(0, {str(ROOT)!r}); {code}"
    return subprocess.run(
        [sys.executable, "-B", "-c", script],
        cwd=folder, capture_output=True, text=True, timeout=180,
    )


def test_importing_the_daemon_writes_no_log(tmp_path) -> None:
    result = _run_in(tmp_path, "import main")

    assert result.returncode == 0, result.stderr[-2000:]
    assert not (tmp_path / "daemon_debug.log").exists()


def test_each_start_keeps_the_previous_session_as_old(tmp_path) -> None:
    (tmp_path / "daemon_debug.log").write_text("previous session\n", encoding="utf-8")

    result = _run_in(tmp_path, "import main; main.Logger('daemon_debug.log')")

    assert result.returncode == 0, result.stderr[-2000:]
    assert (tmp_path / "daemon_debug.log.old").read_text(encoding="utf-8") == "previous session\n"
    fresh = (tmp_path / "daemon_debug.log").read_text(encoding="utf-8")
    assert "previous session" not in fresh
    assert "DAEMON STARTED" in fresh


class _ModelsHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/v1/models" else 404)
        self.end_headers()
        self.wfile.write(b'{"data": []}')

    def log_message(self, *args):
        pass


def _provider_status(tmp_path: Path, provider: str, url: str) -> str:
    code = (
        f"import main; main.LLM_CONFIG.update(provider={provider!r}, local_llm_url={url!r}, "
        "local_llm_model='stub-model'); main.report_provider_status()"
    )
    result = _run_in(tmp_path, code)
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout


def test_provider_status_reports_a_reachable_local_server(tmp_path) -> None:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _ModelsHandler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        out = _provider_status(tmp_path, "local", f"http://127.0.0.1:{server.server_address[1]}/v1")
    finally:
        server.shutdown()

    assert "local model 'stub-model'" in out
    assert "(reachable)" in out


def test_provider_status_warns_when_the_local_server_is_down(tmp_path) -> None:
    out = _provider_status(tmp_path, "local", "http://127.0.0.1:9/v1")

    assert "NOT reachable" in out


def test_provider_status_names_a_cloud_provider(tmp_path) -> None:
    out = _provider_status(tmp_path, "gemini", "")

    assert "Provider: gemini (cloud)." in out


def test_local_llm_autodiscovery_resolves_installed_lmstudio_paths(tmp_path) -> None:
    code = (
        "import os, main; "
        "exe = main._resolve_local_llm_exe(); "
        "gguf = main._resolve_local_llm_gguf('google/gemma-4-12b-qat'); "
        "host, port = main._parse_local_host_port('http://127.0.0.1:1234/v1'); "
        "print(host, port, bool(not exe or os.path.isfile(exe)), bool(not gguf or os.path.isfile(gguf)))"
    )
    result = _run_in(tmp_path, code)
    assert result.returncode == 0, result.stderr[-2000:]
    assert result.stdout.strip().splitlines()[-1] == "127.0.0.1 1234 True True"

