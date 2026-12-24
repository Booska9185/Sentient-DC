#pragma once
// Dialogue subtitles ("Name: text") on the HUD Subtitles tile, one sentence at a time on the game thread.
// If that tile cannot be written, the line is logged and is not sent to the vault-boy toast.
// Voice plays from the NPC when the ogg/lip pair is stable. Otherwise the finished wav plays through the speakers.

#include <cstdint>
#include <string>

namespace fo3ai {

void HudMessage(const std::string& text, float seconds = 4.0f);
void SetHudStatus(const std::string& text);  // persistent status line below the AI subtitle

// What becomes of a line of world talk: the player hears it, its NPC says it out of the player's earshot (a
// conversation goes on when the player walks away; the game's 3D sound fades it), or it is never said. A line whose
// NPC is still walking over to join the conversation waits for them.
enum class LineFate { Dropped = 0, Heard = 1, OutOfEarshot = 2, Waiting = 3 };

struct LineSpec {
    std::string speaker;           // shown before the text; empty for narration
    std::string text;
    std::string audioFile;         // relative to Data\ (what the daemon sends); empty means subtitle only
    double seconds = 0.0;
    std::uint32_t speakerRefId = 0;
    std::uint32_t voiceTypeId = 0;
    bool toPlayer = true;          // direct conversation targets may look toward the player
    bool playerTurn = false;       // player lines and replies stay ahead of ambient group dialogue
    bool worldTalk = false;
    std::uint32_t sceneRequest = 0;
    // For a six-turn Auto Talk batch, both exact actors must remain addressable.
    std::uint32_t autoCastA = 0, autoBaseA = 0, autoCastB = 0, autoBaseB = 0;
    std::string lineKey;           // the AI's key for a scene line; reported back when it plays or is dropped
};

// A scene line is recorded by the AI only once the game says what became of it: report each key when its line
// starts (heard, or said out of the player's earshot) or is thrown away unsaid (dropped).
void SetLineReporter(void (*report)(const std::string& lineKey, LineFate fate));
void QueueLine(const LineSpec& line);
void QueueLine(const std::string& speaker, const std::string& text, const std::string& audioFile, double seconds);
void StopAllLines(bool touchWorld = true);
void StopPlayerLines();
void SetLinesPaused(bool paused);  // pause queued lines while a player request is active
void DropSceneLines(std::uint32_t sceneRequest);  // a scene ended: its waiting lines are not played
bool LinesPlaying();               // a line is showing/playing or waiting in the queue
double CurrentLineSecondsLeft();   // seconds until the current line ends (0 when idle)
std::size_t QueuedLines();         // lines waiting behind the current one
std::uint32_t LastSpeakerRefId();
bool CurrentLineSilent();          // the line now playing has no voice (subtitle only)
std::string CurrentLineSpeaker();  // who says the line now playing ("" when idle)
void PresentationTick();           // call every frame

}  // namespace fo3ai
