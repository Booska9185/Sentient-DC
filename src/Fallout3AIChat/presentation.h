#pragma once
// Dialogue subtitles ("Name: text") on the HUD Subtitles tile, one sentence at a time on the game thread.
// If that tile cannot be written, the line is logged and is not sent to the vault-boy toast.
// Voice plays from the NPC when the ogg/lip pair is stable. Otherwise the finished wav plays through the speakers.

#include <cstdint>
#include <string>

namespace fo3ai {

void HudMessage(const std::string& text, float seconds = 4.0f);
void SetHudStatus(const std::string& text);  // persistent status line below the AI subtitle

struct LineSpec {
    std::string speaker;           // shown before the text; empty for narration
    std::string text;
    std::string audioFile;         // relative to Data\ (what the daemon sends); empty means subtitle only
    double seconds = 0.0;
    std::uint32_t speakerRefId = 0;
    std::uint32_t voiceTypeId = 0;
    bool toPlayer = true;          // SayTo the player (conversation) or Say (overheard scenes)
    std::string lineKey;           // the AI's key for a scene line; reported back when it plays or is dropped
};

// A scene line is recorded by the AI only once the game says it played: report each key when its line
// starts (played) or is thrown away unplayed (dropped).
void SetLineReporter(void (*report)(const std::string& lineKey, bool played));
void QueueLine(const LineSpec& line);
void QueueLine(const std::string& speaker, const std::string& text, const std::string& audioFile, double seconds);
void StopAllLines();
bool LinesPlaying();               // a line is showing/playing or waiting in the queue
double CurrentLineSecondsLeft();   // seconds until the current line ends (0 when idle)
std::size_t QueuedLines();         // lines waiting behind the current one
std::uint32_t LastSpeakerRefId();
bool CurrentLineSilent();          // the line now playing has no voice (subtitle only)
std::string CurrentLineSpeaker();  // who says the line now playing ("" when idle)
void PresentationTick();           // call every frame

}  // namespace fo3ai
