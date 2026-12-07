SENTIENT FALLOUT 3 - NPC VOICE SERVER (optional)
================================================

Gives NPCs spoken voices cloned from Fallout 3's own voice actors (XTTS v2)
with automatic FaceGen .lip lip-sync. Without it the mod works fine with
subtitles only.

ONE-TIME SETUP
  1. Open a terminal in your Fallout 3 folder (File Explorer: click the address
     bar, type cmd, press Enter).
  2. Run:   python tools\voice-clone\setup_voice.py
  3. Type "I accept" when asked about the XTTS v2 model license (CPML).
  4. Wait. It creates a local venv, builds reference clips from YOUR OWN
     Fallout 3 BSA voice archives, and caches the voice model. Zero Bethesda
     audio ships with this mod.
  5. Make sure VOICE_OUTPUT_ENABLED=true in .env (or toggle it in the Pip-Boy
     Control Panel at http://127.0.0.1:50008).

From then on, just start the game. Sentient starts the voice server by itself;
voices become ready ~20-60 seconds after launch while XTTS loads onto your GPU.

VOICES
  speakers\ holds one clip per Fallout 3 voice type (fo3_<voicetype>.wav).
  Re-run  venv\Scripts\python.exe build_voices.py  any time to rebuild clips
  (existing clips are kept; add --force to overwrite).

LICENSE
  The XTTS v2 model is licensed under the Coqui Public Model License (CPML):
  free for non-commercial use only. https://coqui.ai/cpml
