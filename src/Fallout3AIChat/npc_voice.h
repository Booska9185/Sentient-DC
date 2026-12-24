#pragma once
// NPC speech through Fallout 3's own voice files.
//
// Sentient.esp holds topic SentTopic with 16 responses. Response k plays only while global SentSlot == k.
// The engine name (0x00562E80 / 0x00562D60) is:
//   Data\Sound\Voice\Sentient.esp\<voice type>\SentQ_SentTopic_<refID & 0x00FFFFFF as %08X>_1.{ogg,lip}
// The worker copies a sentence there only after the ogg and lip sizes stay unchanged. The game thread then
// sets SentSlot and invokes FO3's native Actor speech/lip loader (the same path used by Cmd_SpeakSound).

#include <cstdint>
#include <string>

namespace fo3ai {

void NpcVoiceInit(bool consoleAvailable);
void NpcVoiceStop();
// True once Sentient.esp is loaded and the console runner exists (checked lazily after the game has loaded forms).
bool NpcVoiceAvailable();
// Starts copying the daemon's slot files for one sentence; returns a ticket (0 when NPC voice cannot be used).
std::uint32_t NpcVoicePrepare(const std::string& audioFileRel, std::uint32_t voiceTypeId);
enum class SlotState { Pending, Ready, Failed };
SlotState NpcVoiceState(std::uint32_t ticket);
// Marks a still-Pending ticket Failed so presentation can stop waiting and avoid Speakers-before-lip.
void NpcVoiceFail(std::uint32_t ticket, const char* reason);
// Plays a prepared slot from the speaker. toPlayer: SayTo the player (conversation) instead of Say (scenes).
bool NpcVoiceSpeak(std::uint32_t ticket, std::uint32_t speakerRefId, bool toPlayer);
// Fallout3.exe 1.7.0.3 Actor::StopDialogue, vtable slot 0x288. Cuts a sermon or
// other vanilla line already in progress so our line is the one that plays.
void NpcVoiceCutDialogue(std::uint32_t speakerRefId);

}  // namespace fo3ai
