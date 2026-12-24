#pragma once
// Conversation state machine. Talk/Mic/Listen/Scene default to F6/F7/F8/F10 so they stay off Fallout 3
// movement, activate, and VATS. Y/N accept or decline a pending exchange. Replies go to HUD subtitles,
// NPC voice, and scripted actions.

#include <cstdint>
#include <string>
#include <vector>

#include "presentation.h"

class TESObjectREFR;

namespace fo3ai {

// True when the line compiled. Callers can check the game state for its effect.
using ConsoleRunner = bool (*)(const char* line, TESObjectREFR* target);

void ControllerInit(ConsoleRunner runner);
void ControllerSetSaveReceiptHook(bool active);
bool ControllerNativeSaveReceipts();
void ControllerOnEngineSaveReceipt(const char* name);
void ControllerFrame();                         // game thread, every frame
LineFate WorldLineFate(std::uint32_t refId, std::uint32_t sceneRequest = 0);  // heard, out of earshot, or dropped
void BeginLineLook(std::uint32_t refId, bool toPlayer, std::uint32_t sceneRequest);
void TickLineLook();
void EndLineLook(bool touchWorld);

// Save-branched memory timeline stored in the FOSE co-save.
std::string ControllerOnSave();                 // returns the frozen checkpoint id to store in the co-save
void ControllerOnLoad(const std::string& savedCheckpointId);
void ControllerOnNewGame();
// NPCs a conversation holds in place (SetRestrained 1) are saved restrained: the co-save lists them and the load lets
// them go again once they are near.
std::vector<std::uint32_t> ControllerHeldActors();
std::vector<std::uint32_t> ControllerWalkingActors();
void ControllerReleaseTravelAfterLoad(const std::vector<std::uint32_t>& ids);
void ControllerReleaseAfterLoad(const std::vector<std::uint32_t>& ids);

}  // namespace fo3ai
