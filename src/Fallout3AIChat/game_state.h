#pragma once
// Read-only engine access for Fallout 3 1.7.0.3 and the JSON snapshots the Sentient daemon expects
// (player_data / target_data / nearby_entities in the same shape the MWSE client sends).

#include <cstdint>
#include <string>
#include <vector>

class TESObjectREFR;

namespace fo3ai {

struct ActorInfo {
    TESObjectREFR* ref = nullptr;
    std::uint32_t refId = 0;
    std::uint32_t baseId = 0;
    std::string name;
    std::string race;
    std::string className;
    std::string primaryFaction;
    bool female = false;
    bool creature = false;
    bool dead = false;
    bool isTeammate = false;
    int level = 1;
    std::uint32_t voiceTypeId = 0;
    double health = 0.0;
    double disposition = -1.0;  // toward the player; -1 when the engine reported nothing
    float distance = 0.0f;
    float x = 0.0f, y = 0.0f, z = 0.0f;
};

struct InvItem {
    std::uint32_t formId = 0;
    std::string id;
    std::string name;
    int count = 0;
    bool equipped = false;
    std::string slot;
    std::string type;  // Pip-Boy category from the form type: weapon, apparel, aid, ammo, book, note, key, misc
};

struct DialogMenuLine {
    std::uint32_t speakerRefId = 0;
    std::uint32_t speakerBaseId = 0;
    std::string speakerName;
    std::string prompt;
    std::string response;
};

void GameStateInit();
void SetCreatureSpeechMode(const std::string& mode);
std::string LookupItemFormId(const std::string& idOrHex);
std::string LookupItemEditorId(std::uint32_t formId);

TESObjectREFR* Player();
TESObjectREFR* CrosshairRef();
bool IsMenuMode();
bool IsMenuOpen(std::uint32_t menuType);
bool IsLivingActor(TESObjectREFR* ref);
bool Describe(TESObjectREFR* ref, ActorInfo& out);
bool CanActorSpeak(const ActorInfo& actor);
bool ReadActiveDialogMenu(DialogMenuLine& out);
std::vector<ActorInfo> NearbyActors(float radius, std::size_t limit);
std::vector<ActorInfo> NearbyActors(float radius);  // every loaded actor in range
std::vector<ActorInfo> LoadedActors();              // every engine high-process actor, with no player-radius filter
std::vector<ActorInfo> NearbyCorpses(float radius, std::size_t limit);
std::vector<InvItem> ActorItems(TESObjectREFR* ref);
float ActorDistance(TESObjectREFR* a, TESObjectREFR* b);
bool RefPosition(TESObjectREFR* ref, float& x, float& y, float& z);  // world position; false when unreadable
bool RefHeadingDegrees(TESObjectREFR* ref, float& degrees);         // rotZ in degrees, as SetAngle Z takes it
void SetHeadingDegrees(TESObjectREFR* ref, float degrees);          // write rotZ; SetAngle is ignored while restrained
TESObjectREFR* NearestActor(float radius);
std::string CellName();
std::string PlayerPoseJson();  // live map: {x,y,z,heading,cell_id,cell_name,interior,world_id,world_name} or null
std::string PoseActorsJson(const std::vector<ActorInfo>& actors);
std::string PlayerName();
std::string ActivePlayerNoteName();
std::string FormIdHex(std::uint32_t id);

// One of ref's factions by "0x0001B2A4", "0001B2A4" or its name. Returns its FormID (0 if ref isn't in it),
// with its display name and ref's rank there.
std::uint32_t FindFaction(TESObjectREFR* ref, const std::string& key, std::string& nameOut, int& rankOut);
// The current weather as a plain word ("clear", "cloudy", ...), or "" when the weather doesn't state one.
std::string WeatherText();

std::string PlayerDataJson();
std::string TargetDataJson(const ActorInfo& actor);
std::string NearbyJson(float radius);
std::string CellObjectsJson(float radius);
std::string HeardNearbyJson(float range);

// Engine condition evaluators (the same ones the game's scripts and dialogue conditions use).
bool HasLineOfSight(TESObjectREFR* from, TESObjectREFR* to);
bool Detects(TESObjectREFR* who, TESObjectREFR* target);
bool InCombat(TESObjectREFR* ref);
TESObjectREFR* CombatTargetOf(TESObjectREFR* ref);  // live GetCombatTarget; null when none / unreadable
bool WeaponOut(TESObjectREFR* ref);
bool Sneaking(TESObjectREFR* ref);
bool Talking(TESObjectREFR* ref);
bool Sleeping(TESObjectREFR* ref);
double SitState(TESObjectREFR* ref);
bool UsingFurniture(TESObjectREFR* ref);
bool Restrained(TESObjectREFR* ref);
bool IsPlayerTeammate(TESObjectREFR* ref);  // GetPlayerTeammate
bool WithinHeadTurn(TESObjectREFR* from, TESObjectREFR* to);
bool FacePointAngleDegrees(TESObjectREFR* from, float tx, float ty, float deadzoneCos, float& degOut);
bool FaceTargetAngleDegrees(TESObjectREFR* from, TESObjectREFR* to, float deadzoneCos, float& degOut);
bool ClampActorHeadTrack(TESObjectREFR* ref, bool letGo = false);  // letGo: clear every head-track target
TESObjectREFR* LoadedActorRef(std::uint32_t refId);
bool SameInteriorCell(TESObjectREFR* a, TESObjectREFR* b);
bool SamePlace(TESObjectREFR* a, TESObjectREFR* b);  // same interior cell, or outdoors in the same worldspace
// Can the player hear someone speaking at a normal voice? Walls and floors block it (2026-12-07). Used both to pick
// conversations the player can overhear and to decide whether each world-talk line is heard at all.
enum class Hearing { Heard, TooFar, Blocked, OtherPlace, SceneUnavailable };
Hearing PlayerHears(TESObjectREFR* who, float range);
const char* HearingText(Hearing h);
double GameHour();
std::string GameTimeText();
const void* PlayerCellPtr();
const void* PlayerPlacePtr();  // interior cell, or the open world's worldspace (a door changes it); null while loading

// What the crosshair points at, for activation events: "container", "book", "note", "item", "corpse", "actor", "door", "terminal", or "".
std::string RefKind(TESObjectREFR* ref, std::string& displayName);

struct QuestStage {
    const void* quest = nullptr;
    std::string name;
    int stage = 0;
};
std::vector<QuestStage> RunningQuestStages();

// Finds a TESGlobal by editor name (globals keep their names at runtime); returns its value slot or null.
TESObjectREFR* ConversationTravelMarker(std::uint32_t* markerId = nullptr);
bool PlaceConversationTravelMarker(TESObjectREFR* marker, TESObjectREFR* anchor);
std::uint32_t ConversationTravelPackageId();
std::uint32_t ConversationTravelPackageId(int walkerIndex);
bool ConversationTravelActive(TESObjectREFR* actor);
bool ConversationTravelActive(TESObjectREFR* actor, std::uint32_t packageId);
bool ConversationSight(TESObjectREFR* a, TESObjectREFR* b);
float* FindGlobalValue(const char* editorName, std::uint32_t* formId = nullptr);

}  // namespace fo3ai
