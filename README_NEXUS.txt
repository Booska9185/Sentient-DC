Sentient DC 1.1.2 - Fallout 3 - INSTALL
=======================================

Talk to anyone in the Capital Wasteland with your voice. NPCs answer out loud in their own voices with lip sync,
remember what you said, talk to each other, and react to your karma and quests.

TWO DOWNLOADS, THE SAME MOD
---------------------------
- Sentient DC-1.1.2-One-Click.zip (GitHub Releases): brings its own official Python 3.12.10. Easiest.
- Sentient DC-1.1.2-Nexus.zip (Nexus Mods): no scripts and no bundled runtime. You install Python yourself.

YOU NEED (install these first)
------------------------------
1. Fallout 3 version 1.7.0.3. The GOG edition is 1.7.0.3. Steam's newer 1.7.0.4 build must be put back to
   1.7.0.3 before any FOSE plugin will load.
2. FOSE 1.2 beta 2 or 1.3: https://fose.silverlock.org (fose_loader.exe next to Fallout3.exe).
3. One-Click: nothing else. Nexus: Python 3.12 from https://www.python.org/downloads/ (tick "Add python.exe to PATH").
4. A microphone for spoken chat (you can also type to NPCs in the Control Panel's Quick-Chat box).
5. An AI model. Setup can install LM Studio and download google/gemma-4-12b-qat for you. Or set your own
   Gemini / OpenRouter key in .env or the Control Panel.

INSTALL
-------
1. Install this archive with your mod manager (Mod Organizer 2 or Vortex). The FOMOD has no choices: it puts
   Sentient.esp, FOSE\Plugins\Fallout3AIChat.dll and the Capital Wasteland lore files in Data.
   Enable Sentient.esp. No mod manager? Extract the archive into the folder that contains Fallout3.exe.
2. One-Click: double-click "Install Sentient.cmd". Nexus: double-click "sentient_fallout3_setup.pyw".
   In Mod Organizer 2, right-click the mod -> Open in Explorer to find it.
   Choose the Fallout 3 folder and press "Install everything". Setup copies Sentient's files into your game
   folder, downloads speech recognition, and opens the voice setup when selected. It can also install LM Studio
   and the model. It creates a "Play Sentient DC" desktop shortcut, installs the Sentient Startup plugin when
   Mod Organizer 2 manages the game, and checks FOSE, the DLL and ESP, explaining anything that needs fixing.
   You can run setup again at any time; it never touches saves or settings.

PLAY
----
Double-click "Play Sentient DC" on your desktop. It starts LM Studio's server, loads the model, starts the AI,
opens the Pip-Boy Control Panel, and starts Fallout 3 through Mod Organizer 2 when it manages your game, or
through FOSE otherwise. With Mod Organizer 2 you can also restart MO2 once after setup and launch FOSE as usual:
Sentient Startup starts the AI with the game.

HOTKEYS (change them in the Control Panel; V, E, R, Q, Tab and WASD are never used)
-----------------------------------------------------------------------------------
F6   Talk: the NPC you look at (or the nearest one) answers; press again to stop
F7   Microphone on/off, hands-free
F8   Listen in on nearby NPC conversations
F10  Speak to NPCs: your character talks to the NPC you face (or the nearest one), who answers
Y/N  Accept / decline an NPC's offer or quest

CONTROL PANEL (http://127.0.0.1:50008)
--------------------------------------
Overview and Quick-Chat, Character, Inventory, Quests, Legend, Chronicle, People and Memories, Saves and
Timelines, World and Lore, Settings and Hotkeys, Health Check, Diagnostics.

TROUBLESHOOTING
---------------
- Fallout3AIChat.log (game folder) shows whether the plugin loaded.
- daemon_debug.log or the Control Panel's Diagnostics tab shows AI, microphone and voice problems.
- Fallout3AIChat.log.old holds the previous game session.
- Mod Organizer 2: restart MO2 once after setup so Sentient Startup loads.

WHAT IS IN THIS DOWNLOAD
------------------------
Python source files, the Control Panel page, the setup and launcher windows, Sentient.esp, the FOSE plugin Fallout3AIChat.dll, Capital Wasteland
lore files and data tables read from the game's own master files. No game executables, Bethesda audio, voice
clips, saves, logs or keys. Nothing is downloaded unless you tick it in setup, and every download is an exact,
SHA-256-checked file from the official source (see sentient_components.py). This mod generates NPC dialogue and
voices with AI on your PC (or through the cloud service you choose). Your conversations stay on your PC unless
you choose a cloud model.

CREDITS AND LICENSES (none of these are included in this download)
-------------------------------------------------------------------
FOSE (FOSE team) - required script extender.
whisper.cpp (ggml-org, MIT) and the OpenAI Whisper models (MIT) - speech recognition.
Silero VAD (MIT) - detects when you stop talking.
Coqui XTTS v2 (Coqui Public Model License, NON-COMMERCIAL) - NPC voice cloning; installed only after you accept it.
PyTorch, numpy, soundfile (BSD licenses).
LM Studio and Google Gemma - your AI model, under their own terms.
