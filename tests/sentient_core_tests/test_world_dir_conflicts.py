"""A failed world-folder creation must skip the best-effort step, not fail the request.

Runs in a temporary working directory, so the live worlds folder is never touched.
"""
from __future__ import annotations

import os

import pytest

import game_memory


@pytest.fixture
def workdir(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


def _occupy_with_file(world_id: str) -> str:
    path = game_memory.get_world_dir(world_id)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as blocker:
        blocker.write("occupied")
    return path


@pytest.mark.usefixtures("workdir")
def test_ensure_world_dir_creates_a_normal_folder() -> None:
    path = game_memory.get_world_dir("world_normal")

    assert game_memory.ensure_world_dir(path) is True
    assert os.path.isdir(path)


@pytest.mark.usefixtures("workdir")
def test_failed_creation_returns_false_and_logs_one_warning(capsys) -> None:
    path = _occupy_with_file("world_blocked")

    assert game_memory.ensure_world_dir(path) is False
    assert capsys.readouterr().out.count("Could not create world folder") == 1


@pytest.mark.usefixtures("workdir")
def test_fork_completes_when_the_new_world_path_is_occupied() -> None:
    _occupy_with_file("world_fork_target")

    # Must return normally: the caller's request continues without the memory copy.
    game_memory.fork_world_memories("world_source", "world_fork_target")
