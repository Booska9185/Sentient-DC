#pragma once
// Conversation state machine. Talk/Mic/Listen/Scene default to F6/F7/F8/F10 so they stay off Fallout 3
// movement, activate, and VATS. Y/N accept or decline a pending exchange. Replies go to HUD subtitles,
// NPC voice, and scripted actions.

#include <string>

namespace fo3ai {

using ConsoleRunner = void (*)(const char* line);

void ControllerInit(ConsoleRunner runner);
void ControllerFrame();                         // game thread, every frame

// Save-branched memory timeline stored in the FOSE co-save.
std::string ControllerOnSave();                 // returns the frozen checkpoint id to store in the co-save
void ControllerOnLoad(const std::string& savedCheckpointId);
void ControllerOnNewGame();

}  // namespace fo3ai
