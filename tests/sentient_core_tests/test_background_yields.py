"""Background model work never delays the player's conversation."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from sentient_core.model_stream import StreamStopped, stream_text

ROOT = Path(__file__).resolve().parents[2]


def _event(text: str) -> bytes:
    return f"data: {json.dumps({'choices': [{'delta': {'content': text}}]})}\n".encode()


def test_a_streamed_reply_is_read_in_full() -> None:
    lines = [_event("Hel"), b"\n", b": keep-alive\n", _event("lo."), b"data: [DONE]\n", _event("ignored")]

    assert stream_text(lines) == "Hello."


def test_a_streamed_reply_stops_as_soon_as_asked() -> None:
    read = []

    def lines():
        for piece in ("One", " two", " three"):
            read.append(piece)
            yield _event(piece)

    with pytest.raises(StreamStopped):
        stream_text(lines(), should_stop=lambda: len(read) >= 2)
    assert read == ["One", " two"]


def _run_main(script: str) -> str:
    code = f"import sys; sys.path.insert(0, {str(ROOT)!r}); import main\n" + script
    result = subprocess.run([sys.executable, "-B", "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stderr[-2000:]
    return result.stdout.strip().splitlines()[-1]


def test_bios_being_written_are_not_queued_again() -> None:
    script = """
main.open_db = lambda world_id: None
main.get_clean_name_for_display = lambda world_id, entity_id, name, **kwargs: name
# FO3 never queues wild creatures for bios (see test_creatures_never_get_human_settler_names_or_pregen_queue),
# so both actors here are NPCs.
nearby = [{"id": "lucassimms", "name": "Lucas Simms", "type": "NPC"}, {"id": "moirabrown", "name": "Moira Brown", "type": "NPC"}]
main.discover_and_queue_nearby_entities("w", nearby, "Megaton")
batch = main._take_pregen_batch(10)
main.discover_and_queue_nearby_entities("w", nearby, "Megaton")
while_writing = len(main.PENDING_PREGEN_QUEUE)
main._release_pregen_batch(batch, requeue=True)
print(len(batch), while_writing, len(main.PENDING_PREGEN_QUEUE), len(main.PREGEN_IN_FLIGHT))
"""
    assert _run_main(script) == "2 0 2 0"


def test_background_work_waits_through_a_conversation_and_just_after() -> None:
    script = """
import time
main.CONVERSATION_QUIET_SECONDS = 0.3
before = main.background_should_wait()
main.begin_interactive_request()
during = main.background_should_wait()
main.end_interactive_request()
just_after = main.background_should_wait()
time.sleep(0.4)
print(before, during, just_after, main.background_should_wait())
"""
    assert _run_main(script) == "False True True False"
