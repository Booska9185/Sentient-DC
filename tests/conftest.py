"""Keep the NPC engine's memory out of the real game during tests (2026-12-05).

main.py starts the NPC engine on the Fallout 3 folder, so tests that import it wrote into
npc_mind_data/state_fallout3.sqlite, the same store the game uses (Oblivion's tests did the same and
later dropped a fixture line as "already said"). Tests now get their own engine state
(SENTIENT_NPC_MIND_STATE_DIR); the lore library (built from the game files) is still read from the real folder.
"""
from __future__ import annotations

import os
import tempfile

# Before any engine starts: this process and every subprocess a test launches keep NPC state in a temp folder.
os.environ["SENTIENT_NPC_MIND_STATE_DIR"] = tempfile.mkdtemp(prefix="fallout3_npc_mind_")
