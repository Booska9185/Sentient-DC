#include "controller.h"
#include "vanilla_chatter.h"

#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <ctime>
#include <fstream>
#include <map>
#include <random>
#include <set>
#include <sstream>
#include <vector>

#include "common.h"
#include "game_state.h"
#include "ipc_client.h"
#include "json_lite.h"
#include "npc_voice.h"
#include "presentation.h"
#include "world_events.h"

namespace fo3ai {

namespace {

enum class Pending { None, Dialogue, Mic, Listen, Radiant, Bark, Describe, PlayerSpeak };

struct Item {
    std::string id;
    int count = 1;
};

constexpr int kMaxItemTransferCount = 10000;

ConsoleRunner g_console = nullptr;
std::map<char, int> g_keys;                        // action letter -> virtual key
std::map<int, bool> g_keyDown;
bool g_micKeyWasDown = false;
std::map<std::string, std::string> g_customActorNames;  // lowercase key -> custom display name
std::uint64_t g_lastActorNamesPollMs = 0;
std::uint64_t g_actorNamesMtime = 0;
std::uint64_t g_lastGameplayPollMs = 0;
std::uint64_t g_gameplayMtime = 0;
bool g_generatedNamesEnabled = true;
bool g_showActiveNpcName = true;
bool g_autoLaunchDaemon = true;
bool g_textInputEnabled = true;
bool g_micReadyIcon = true;

// The AI indicator (top-right corner icon + label). Progress frames say which step of the player's request
// runs now; ai_health.json (written by the AI every 3 s) says whether the model, voices and mic are up.
std::string g_progressStage;
std::string g_progressDetail;
std::uint32_t g_progressRequest = 0;
struct AiHealth {
    bool fresh = false;  // the file was written in the last 15 s (the AI is running)
    std::string model, voice, mic;
};
AiHealth g_health;
std::uint64_t g_nextHealthPollMs = 0;
double g_seenEventId = -1.0;
std::string g_micTargetMode = "open";
std::mt19937 g_rng{static_cast<unsigned>(std::time(nullptr))};

std::string g_groupError;
std::uint64_t g_groupErrorUntil = 0;

// Corner icon label only — never a long top-center sentence. Those collide with vanilla HIDDEN/DETECTED.
std::string GroupErrorHudLabel(const std::string& reason) {
    if (reason.find("no available pair") != std::string::npos) return "No pair ready";
    if (reason.find("hidden meeting marker") != std::string::npos) return "Gather failed";
    if (reason.find("meeting marker") != std::string::npos) return "Gather failed";
    if (reason.find("no group") != std::string::npos) return "Nobody nearby";
    if (reason.find("could not form") != std::string::npos) return "Group not ready";
    if (reason.find("dialogue is busy") != std::string::npos) return "Dialogue busy";
    if (reason.find("no longer together") != std::string::npos) return "They walked off";
    const std::string pref = "Conversation failed: ";
    std::string rest = reason.rfind(pref, 0) == 0 ? reason.substr(pref.size()) : reason;
    if (rest.size() > 22) rest = rest.substr(0, 19) + "...";
    return rest.empty() ? "Gather failed" : rest;
}

void ShowGroupError(const std::string& reason, bool showHud = true) {
    if (g_groupError != reason || NowMs() >= g_groupErrorUntil)
        Log("Conversation error: %s", reason.c_str());
    if (!showHud) return;  // ambient listen misses are expected; do not cover HIDDEN
    g_groupError = reason;
    g_groupErrorUntil = NowMs() + 4500;
}

struct GatherWalker {
    std::uint32_t id = 0;
    std::uint32_t packageId = 0;
    bool issued = false;
};
struct GatherState {
    bool active = false;
    bool anchorHeld = false;
    std::uint32_t anchor = 0;
    std::vector<GatherWalker> walkers;   // up to 4; the anchor stays, five people in all
    std::vector<std::uint32_t> waiting;  // already beside the anchor when the walk started
    Pending kind = Pending::None;
    std::uint64_t startedAt = 0;
    std::uint64_t lastTick = 0;  // walk time counts only while the game runs
    std::uint64_t nextCheck = 0;
    std::uint64_t nextTraceAt = 0;
};
std::uint64_t g_lastFailedGatherPair = 0;
std::set<std::uint32_t> g_releaseTravel;

std::uint64_t GatherPairKey(std::uint32_t a, std::uint32_t b) {
    const std::uint32_t lo = a < b ? a : b;
    const std::uint32_t hi = a < b ? b : a;
    return (static_cast<std::uint64_t>(lo) << 32) | hi;
}

void NoteGatherFailed(std::uint32_t a, std::uint32_t b) {
    g_lastFailedGatherPair = GatherPairKey(a, b);
}
GatherState g_gather;
std::uint64_t g_lastWebChatPollMs = 0;

std::string g_worldId = "default";
int g_saveSeq = 0;
bool g_privacyShown = false;

// conversation
std::uint32_t g_targetRef = 0;
std::string g_targetName;
std::uint32_t g_targetVoice = 0;
Pending g_pending = Pending::None;
std::uint32_t g_sideId = 0;
Pending g_sideKind = Pending::None;
bool g_sideStreamed = false;
bool g_sideAbandoned = false;   // the player left: the world talk still coming in is not played
std::string g_sideKey;          // the AI's request_id for the world talk request
std::uint32_t g_requestId = 0;
// Native advertised Auto Talk participants; IDs and base IDs, never stale pointers.
std::vector<std::pair<std::uint32_t, std::uint32_t>> g_autoTalkCast;
std::string g_requestKey;       // the AI's request_id ("fose_N") for the request in flight
std::vector<std::string> g_playedLineKeys, g_droppedLineKeys, g_unheardLineKeys;  // reported to the AI once per frame
bool g_streamedSentences = false;
bool g_micMode = false;
bool g_listenAfterReply = false;
std::vector<Item> g_offered, g_requested;
std::uint32_t g_tradeRef = 0;  // bind the proposal to its original conversation actor

// overheard scenes, radiant conversations and barks
bool g_listenMode = true;
bool g_listenWanted = true;
int g_sceneRound = 0;
int g_radiantRounds = 0;
// Ambient in-place band: pairs this close to the player start where they stand.
constexpr float kEarshotUnits = 700.0f;
// Overheard scenes (Fallout 3 Megaton 2026-12-07: the AI cast Jericho, Cromwell and two settlers from a group
// spread across town up to 2200 units away). Every member of a scene the player can overhear stands within
// kOverhearUnits of the player; a line whose speaker has since moved past kOutOfHearingUnits is not heard.
constexpr float kOverhearUnits = 1500.0f;  // match live map / NearbyJson so map-visible NPCs can be overheard
constexpr float kOutOfHearingUnits = 2000.0f;
constexpr float kTogetherUnits = 550.0f;  // people this close stand in one conversation
std::vector<ActorInfo> g_sceneGroup;
std::uint32_t g_sceneRequest = 0;
const void* g_place = nullptr;  // the player's place last frame: an interior cell, or the open world's worldspace
std::uint32_t g_directHold = 0;
struct LineLook {
    std::uint32_t speaker = 0;
    std::uint32_t partner = 0;  // zero means the player
    std::uint32_t request = 0;
    std::uint64_t nextCheck = 0;
};
LineLook g_lineLook;
// Conversation members who keep looking at each other after a line. With no head-track target the engine hands the
// head back to the idle animation, and the standing idles glance around: heads turned sideways as each line ended
// (the user, 2026-12-07). Let go when the conversation releases them.
std::set<std::uint32_t> g_keptLook;
std::uint64_t g_nextSceneAt = 0;
std::uint64_t g_nextBarkAt = 0;
// Prefer continuing the same overheard pair instead of thrashing Lois↔Tessa↔Travis every few seconds.
std::vector<std::uint32_t> g_stickyListenCast;
std::uint64_t g_stickyListenUntil = 0;
bool g_stickyListenCombat = false;
std::map<std::uint32_t, std::uint64_t> g_barkCooldown;
std::uint32_t g_barkRef = 0;
// Post-success ambient bark spacing. Was 120000 — stamped even on skipped replies, so a lone eyebot
// waited ~2 minutes for the next attempt. Keep short enough for a first bark soon after bios ready.
constexpr std::uint64_t kBarkCooldownMs = 35000;
constexpr std::uint64_t kBarkFirstReadyMs = 5000;   // first solo attempt after world/cell ready
constexpr std::uint64_t kBarkRetryMs = 6000;        // retry soon when a bark was refused / missed
std::map<std::uint32_t, std::uint64_t> g_spottedUntil;  // refId -> NowMs until which "recent cell" privacy holds
const void* g_spotCell = nullptr;
std::uint32_t g_nameplateRef = 0;

int Rand(int lo, int hi) { return std::uniform_int_distribution<int>(lo, hi)(g_rng); }
std::uint64_t Secs(int lo, int hi) { return static_cast<std::uint64_t>(Rand(lo, hi)) * 1000; }

std::string Lower(std::string s) {
    for (char& c : s) c = static_cast<char>(tolower(static_cast<unsigned char>(c)));
    return s;
}

std::string Timestamp() {
    std::time_t t = std::time(nullptr);
    std::tm tmv{};
    localtime_s(&tmv, &t);
    char buf[32];
    std::strftime(buf, sizeof(buf), "%Y_%m_%d_%H_%M_%S", &tmv);
    return buf;
}

std::string SafeId(const std::string& s) {
    std::string out;
    for (char c : s) out += (isalnum(static_cast<unsigned char>(c)) ? c : '_');
    return out.empty() ? "Wanderer" : out;
}

void NoteSpotting() {
    const void* cell = PlayerCellPtr();
    if (cell != g_spotCell) {
        g_spottedUntil.clear();
        g_spotCell = cell;
    }
    TESObjectREFR* player = Player();
    if (!player) return;
    std::uint64_t until = NowMs() + 180000;
    for (const ActorInfo& a : NearbyActors(450.0f, 64)) {
        if (Detects(a.ref, player)) g_spottedUntil[a.refId] = until;
    }
}

bool PrivacyDetected(const ActorInfo& a, TESObjectREFR* player) {
    NoteSpotting();
    if (Detects(a.ref, player)) return true;
    auto it = g_spottedUntil.find(a.refId);
    return it != g_spottedUntil.end() && NowMs() < it->second;
}

const char* PrivacyTier(const ActorInfo& a, TESObjectREFR* player) {
    if (Detects(a.ref, player)) return "sees";
    auto it = g_spottedUntil.find(a.refId);
    if (it != g_spottedUntil.end() && NowMs() < it->second) return "recent_cell";
    return "none";
}

void RefreshActorNames(bool force = false) {
    std::uint64_t now = NowMs();
    if (!force && now - g_lastActorNamesPollMs < 1000) return;
    g_lastActorNamesPollMs = now;
    std::string path = GameRoot() + "Data\\FOSE\\Plugins\\Sentient\\actor_names.json";
    WIN32_FILE_ATTRIBUTE_DATA fad{};
    if (!GetFileAttributesExA(path.c_str(), GetFileExInfoStandard, &fad)) return;
    std::uint64_t mtime = (static_cast<std::uint64_t>(fad.ftLastWriteTime.dwHighDateTime) << 32) |
                          static_cast<std::uint64_t>(fad.ftLastWriteTime.dwLowDateTime);
    if (!force && mtime == g_actorNamesMtime) return;
    g_actorNamesMtime = mtime;
    std::ifstream in(path);
    if (!in) return;
    std::stringstream ss;
    ss << in.rdbuf();
    JsonValue v;
    if (!ParseJson(ss.str(), v)) return;
    const JsonValue& names = v["names"];
    if (names.type != JsonValue::Type::Object) return;
    std::map<std::string, std::string> updated;
    for (const auto& kv : names.fields) {
        std::string disp = kv.second.Str();
        if (!kv.first.empty() && !disp.empty()) updated[Lower(kv.first)] = disp;
    }
    g_customActorNames = std::move(updated);
}

std::string DisplayActorName(const ActorInfo& a) {
    if (!g_generatedNamesEnabled) return a.name;
    RefreshActorNames();
    std::string refLow = Lower(FormIdHex(a.refId));
    std::string composite = Lower(FormIdHex(a.baseId)) + "#" + refLow;
    if (auto it = g_customActorNames.find(composite); it != g_customActorNames.end() && !it->second.empty())
        return it->second;
    if (auto it = g_customActorNames.find(refLow); it != g_customActorNames.end() && !it->second.empty())
        return it->second;
    return a.name;
}

void RefreshGameplayConfig(bool force = false) {
    std::uint64_t now = NowMs();
    if (!force && now - g_lastGameplayPollMs < 1500) return;
    g_lastGameplayPollMs = now;
    std::string path = GameRoot() + "Data\\FOSE\\Plugins\\Sentient\\config\\gameplay.json";
    WIN32_FILE_ATTRIBUTE_DATA fad{};
    if (!GetFileAttributesExA(path.c_str(), GetFileExInfoStandard, &fad)) return;
    std::uint64_t mtime = (static_cast<std::uint64_t>(fad.ftLastWriteTime.dwHighDateTime) << 32) |
                          static_cast<std::uint64_t>(fad.ftLastWriteTime.dwLowDateTime);
    if (!force && mtime == g_gameplayMtime) return;
    g_gameplayMtime = mtime;
    std::ifstream in(path);
    if (!in) return;
    std::stringstream ss;
    ss << in.rdbuf();
    JsonValue v;
    if (!ParseJson(ss.str(), v)) return;
    if (!v["creature_speech"].IsNull()) SetCreatureSpeechMode(v["creature_speech"].Str("all"));
    if (!v["generated_names_enabled"].IsNull()) g_generatedNamesEnabled = v["generated_names_enabled"].Truthy();
    if (!v["show_active_npc_name"].IsNull()) g_showActiveNpcName = v["show_active_npc_name"].Truthy();
    if (!v["auto_launch_daemon"].IsNull()) g_autoLaunchDaemon = v["auto_launch_daemon"].Truthy();
    if (!v["text_input_enabled"].IsNull()) g_textInputEnabled = v["text_input_enabled"].Truthy();
    if (!v["mic_ready_icon"].IsNull()) g_micReadyIcon = v["mic_ready_icon"].Truthy();
    std::string mode = Lower(v["mic_target_mode"].Str("open"));
    if (mode == "open" || mode == "look") g_micTargetMode = mode;
}

void AutoLaunchDaemonIfMissing() {
    static bool s_attempted = false;
    if (s_attempted || !g_autoLaunchDaemon) return;
    s_attempted = true;
    std::string root = GameRoot();
    std::string mainPy = root + "main.py";
    if (GetFileAttributesA(mainPy.c_str()) == INVALID_FILE_ATTRIBUTES) return;
    if (IpcPortListening()) return;

    const char* pyCandidates[] = {
        "C:\\Program Files\\Python311\\pythonw.exe",
        "C:\\Program Files\\Python312\\pythonw.exe",
        "pythonw.exe",
        "python.exe",
    };
    for (const char* exe : pyCandidates) {
        std::string cmd = std::string("\"") + exe + "\" -B \"" + mainPy + "\"";
        STARTUPINFOA si{};
        PROCESS_INFORMATION pi{};
        si.cb = sizeof(si);
        std::vector<char> mutableCmd(cmd.begin(), cmd.end());
        mutableCmd.push_back('\0');
        if (CreateProcessA(nullptr, mutableCmd.data(), nullptr, nullptr, FALSE, CREATE_NO_WINDOW, nullptr,
                           root.c_str(), &si, &pi)) {
            CloseHandle(pi.hThread);
            CloseHandle(pi.hProcess);
            Log("Auto-started Sentient Python daemon via %s", exe);
            return;
        }
    }
    Log("Auto-launch skipped: pythonw.exe/python.exe could not be started");
}

int ParseVirtualKey(const std::string& raw) {
    std::string s;
    for (unsigned char c : raw) {
        if (c == ' ' || c == '_' || c == '-') continue;
        s += static_cast<char>(toupper(c));
    }
    if (s.rfind("VK", 0) == 0) s = s.substr(2);
    if (s.size() == 1) {
        unsigned char c = static_cast<unsigned char>(s[0]);
        if ((c >= 'A' && c <= 'Z') || (c >= '0' && c <= '9')) return c;
    }
    if (s == "GRAVE" || s == "TILDE" || s == "OEM3" || s == "`" || s == "~") return 0xC0;
    if (s.rfind("NUMPAD", 0) == 0) return 0;
    if (s.size() >= 2 && s[0] == 'F') {
        int n = std::atoi(s.c_str() + 1);
        if (n >= 1 && n <= 24) return 0x70 + n - 1;
    }
    return 0;
}

std::string KeyLabel(char action) {
    auto it = g_keys.find(action);
    int vk = (it != g_keys.end()) ? it->second : 0;
    if (vk >= 0x70 && vk <= 0x87) return "F" + std::to_string(vk - 0x70 + 1);
    if ((vk >= 'A' && vk <= 'Z') || (vk >= '0' && vk <= '9')) return std::string(1, static_cast<char>(vk));
    if (vk == 0xC0) return "~";
    return "?";
}

// True when this virtual key's DI scan code is one of the 28 binds the game is using right now.
// V is always reserved: vanilla VATS is V, and a missing input object must not turn the mic into VATS.
bool IsGameplayKey(int vk) {
    if (!vk || vk == 'V' || (vk >= '0' && vk <= '9')) return true;
    UINT scan = MapVirtualKeyA(static_cast<UINT>(vk), MAPVK_VK_TO_VSC);
    if (!scan || scan > 255) return false;
    try {
        auto* glob = *reinterpret_cast<const std::uint8_t**>(addr::kOSInputGlobals);
        if (!glob || IsBadReadPtr(glob + addr::kKeyBinds, addr::kMaxControlBinds)) return false;
        const auto* binds = glob + addr::kKeyBinds;
        for (std::size_t i = 0; i < addr::kMaxControlBinds; ++i)
            if (binds[i] == scan) return true;
    } catch (...) {
    }
    return false;
}

void LoadConfig() {
    GameStateInit();
    // Function keys sit outside Fallout 3's ordinary movement, activate, and VATS binds.
    g_keys = {{'K', ParseVirtualKey("F6")}, {'V', ParseVirtualKey("F7")}, {'L', ParseVirtualKey("F8")},
              {'O', ParseVirtualKey("F10")}, {'Y', 'Y'}, {'N', 'N'}};
    std::ifstream hk(GameRoot() + "Data\\FOSE\\Plugins\\Sentient\\config\\hotkeys.json");
    if (hk) {
        std::stringstream ss;
        ss << hk.rdbuf();
        JsonValue v;
        if (ParseJson(ss.str(), v)) {
            const std::pair<const char*, char> names[] = {{"HOTKEY_TALK", 'K'}, {"MICROPHONE_HOTKEY", 'V'}, {"HOTKEY_LISTEN", 'L'},
                                                          {"HOTKEY_DESCRIBE", 'O'}, {"HOTKEY_NARRATE", 'D'}, {"HOTKEY_ACCEPT", 'Y'}, {"HOTKEY_DECLINE", 'N'}};
            for (const auto& n : names) {
                std::string token = v[n.first].Str();
                int vk = ParseVirtualKey(token);
                if (!vk || IsGameplayKey(vk)) {
                    if (!token.empty())
                        Log("Ignoring hotkey %s=%s; it is VATS or a current control bind", n.first, token.c_str());
                    continue;
                }
                g_keys[n.second] = vk;
            }
        }
    }
    for (auto& kv : g_keys) {
        if (kv.second && IsGameplayKey(kv.second)) {
            Log("Hotkey action %c vk=%d collides with VATS or a control bind; disabled", kv.first, kv.second);
            kv.second = 0;
        }
    }
    RefreshActorNames(true);
    RefreshGameplayConfig(true);
    Log("Config: %u custom actor names, hotkeys talk=%d mic=%d listen=%d scene=%d accept=%d decline=%d",
        static_cast<unsigned>(g_customActorNames.size()), g_keys['K'], g_keys['V'], g_keys['L'], g_keys['O'], g_keys['Y'],
        g_keys['N']);
}

bool KeyDown(int vk) {
    if (!vk) return false;
    UINT scan = MapVirtualKeyA(static_cast<UINT>(vk), MAPVK_VK_TO_VSC);
    if (!scan || scan > 255) return (GetAsyncKeyState(vk) & 0x8000) != 0;
    try {
        auto* glob = *reinterpret_cast<const std::uint8_t**>(addr::kOSInputGlobals);
        if (!glob || IsBadReadPtr(glob + addr::kCurrKeyStates, 256)) return (GetAsyncKeyState(vk) & 0x8000) != 0;
        static int s_logged = 0;
        if (!s_logged) {
            s_logged = 1;
            Log("Input: DirectInput key buffer at OSInputGlobals+0x18F8");
        }
        return (glob[addr::kCurrKeyStates + scan] & 0x80) != 0;
    } catch (...) {
        return (GetAsyncKeyState(vk) & 0x8000) != 0;
    }
}

bool Pressed(char action) {
    int vk = g_keys[action];
    bool down = KeyDown(vk);
    bool was = g_keyDown[vk];
    g_keyDown[vk] = down;
    return down && !was;
}

// F7 only. DirectInput's scan-code byte chatters while a key is held, so Pressed()
// was treating each flicker as a new press and toggling the mic in a loop.
// Oblivion samples GetAsyncKeyState and acts on the rising edge alone: one fire
// on key-down, nothing while held, nothing on key-up. Morrowind's keyDown event
// is the same edge. This state is updated every frame, including menus, so a key
// that is already down when play resumes does not fire.
bool MicRisingEdge() {
    const int vk = g_keys['V'];
    const bool down = vk && (GetAsyncKeyState(vk) & 0x8000) != 0;
    const bool edge = down && !g_micKeyWasDown;
    g_micKeyWasDown = down;
    return edge;
}

bool GameHasFocus() {
    DWORD pid = 0;
    GetWindowThreadProcessId(GetForegroundWindow(), &pid);
    return pid == GetCurrentProcessId();
}

bool Run(const std::string& line, TESObjectREFR* target = nullptr) {
    if (!g_console) {
        Log("Script runner unavailable; skipped: %s", line.c_str());
        return false;
    }
    Log("Run: %s", line.c_str());
    try {
        const bool compiled = g_console(line.c_str(), target);
        if (!compiled) Log("Script line could not be compiled or submitted: %s", line.c_str());
        return compiled;
    } catch (...) {
        Log("Script line faulted: %s", line.c_str());
        return false;
    }
}

std::string Ref(std::uint32_t refId) { return FormIdHex(refId) + "."; }

bool FindActor(std::uint32_t refId, ActorInfo& out) {
    for (const ActorInfo& a : LoadedActors())
        if (a.refId == refId) {
            out = a;
            return true;
        }
    // High-process list can flicker mid-travel; form-table lookup keeps gather/scenes alive.
    if (TESObjectREFR* ref = LoadedActorRef(refId)) return Describe(ref, out);
    return false;
}

bool CurrentTarget(ActorInfo& out) { return g_targetRef && FindActor(g_targetRef, out) && !out.dead; }
bool CanConverse(const ActorInfo& actor);

// Open mic stays armed. A different person under the crosshair, or clearly closer
// than the current partner, takes the next line. Looking away does not.
bool PersonInFront(ActorInfo& out) {
    TESObjectREFR* cross = CrosshairRef();
    if (cross && IsLivingActor(cross) && Describe(cross, out) && CanConverse(out) && out.distance <= 450.0f)
        return true;
    TESObjectREFR* closest = NearestActor(350.0f);
    if (!closest || !Describe(closest, out) || !CanConverse(out)) return false;
    ActorInfo current;
    if (!CurrentTarget(current) || current.refId == out.refId) return true;
    return out.distance + 80.0f < current.distance;
}

std::string BasePayload(const char* command) {
    static std::uint32_t s_payloadSeq = 0;
    return std::string("{\"command\":") + JsonStr(command) + ",\"request_id\":\"fose_" + std::to_string(++s_payloadSeq) +
           "\",\"engine\":\"fose\",\"world_id\":" + JsonStr(g_worldId) + ",\"player_name\":" + JsonStr(PlayerName()) +
           ",\"active_cell\":" + JsonStr(CellName()) + ",\"weather\":" + JsonStr(WeatherText()) + ",\"game_time\":" + JsonStr(GameTimeText()) +
           ",\"line_acks\":true";  // this plugin reports which scene lines it played (scene_lines)
}

std::string RequestKeyOf(const std::string& payload) {
    const std::string tag = "\"request_id\":\"";
    const size_t at = payload.find(tag);
    if (at == std::string::npos) return {};
    const size_t from = at + tag.size();
    const size_t to = payload.find('"', from);
    return to == std::string::npos ? std::string() : payload.substr(from, to - from);
}

// Heard: the player heard the line. Out of earshot: its NPC said it where the player could not hear it (the people in
// the scene remember it, the player does not). Dropped: never said.
void ReportLine(const std::string& lineKey, LineFate fate) {
    if (lineKey.empty()) return;
    (fate == LineFate::Heard ? g_playedLineKeys : fate == LineFate::OutOfEarshot ? g_unheardLineKeys : g_droppedLineKeys)
        .push_back(lineKey);
}

std::string KeyList(const std::vector<std::string>& keys) {
    std::string out = "[";
    for (size_t i = 0; i < keys.size(); ++i) out += (i ? "," : "") + JsonStr(keys[i]);
    return out + "]";
}

// The AI records a scene (feed, memories) only with the lines reported played here.
void FlushLineReports() {
    if (g_playedLineKeys.empty() && g_droppedLineKeys.empty() && g_unheardLineKeys.empty()) return;
    IpcSend("{\"command\":\"scene_lines\",\"engine\":\"fose\",\"world_id\":" + JsonStr(g_worldId) +
            ",\"played\":" + KeyList(g_playedLineKeys) + ",\"unheard\":" + KeyList(g_unheardLineKeys) +
            ",\"dropped\":" + KeyList(g_droppedLineKeys) + "}");
    g_playedLineKeys.clear();
    g_unheardLineKeys.clear();
    g_droppedLineKeys.clear();
}

// A frame the game will not play: its scene lines count as dropped.
void DropFrameLines(const std::string& json) {
    if (json.find("line_key") == std::string::npos) return;
    JsonValue v;
    if (!ParseJson(json, v)) return;
    ReportLine(v["line_key"].Str(), LineFate::Dropped);
    ReportLine(v["sentence"]["line_key"].Str(), LineFate::Dropped);
    for (const JsonValue& s : v["sentences"].items) ReportLine(s["line_key"].Str(), LineFate::Dropped);
    for (const JsonValue& s : v["lines"].items) ReportLine(s["line_key"].Str(), LineFate::Dropped);
    for (const JsonValue& s : v["auto_talk_lines"].items) ReportLine(s["line_key"].Str(), LineFate::Dropped);
}

void SendSceneCancelled(const std::string& requestKey) {
    FlushLineReports();
    if (requestKey.empty()) return;
    IpcSend("{\"command\":\"scene_cancelled\",\"engine\":\"fose\",\"world_id\":" + JsonStr(g_worldId) +
            ",\"cancel_request_id\":" + JsonStr(requestKey) + "}");
}

bool IsGroupScene(Pending kind) { return kind == Pending::Listen || kind == Pending::Radiant; }
bool IsSceneKind(Pending kind) { return IsGroupScene(kind) || kind == Pending::Bark; }

// Drop the request in flight. The AI is told when it was a scene, so it stops writing it and never records it
// as heard (2026-12-07: a Megaton scene dropped at a door was still saved to six memories).
void CancelActive() {
    if (IsSceneKind(g_pending) || (g_pending==Pending::PlayerSpeak && !g_autoTalkCast.empty())) SendSceneCancelled(g_requestKey);
    else FlushLineReports();
    IpcCancel();
}

// World talk still being written is no longer wanted after the player leaves the place or turns Listen-in off.
// Player dialogue does not cancel it; queued scene lines pause until the player's turn ends.
void AbandonWorldTalk(const char* why) {
    if (!g_sideId || g_sideAbandoned) return;
    g_sideAbandoned = true;
    SendSceneCancelled(g_sideKey);
    Log("World talk req=%u dropped: %s", g_sideId, why);
}

bool IsPlayerTurn(Pending kind) {
    return kind == Pending::Dialogue || kind == Pending::PlayerSpeak || kind == Pending::Describe;
}

void Begin(Pending kind, const std::string& payload) {
    CancelActive();
    g_pending = kind;
    g_streamedSentences = false;
    g_requestKey = RequestKeyOf(payload);
    g_requestId = IpcRequest(payload);
}

bool DispatchWorld(Pending kind, const std::string& payload) {
    if (IsGroupScene(kind) || g_micMode || g_pending == Pending::Mic) {
        if (g_sideId) return false;
        g_sideKind = kind;
        g_sideStreamed = false;
        g_sideAbandoned = false;
        g_sideKey = RequestKeyOf(payload);
        g_sideId = IpcRequestParallel(payload);
        if (IsGroupScene(kind)) g_sceneRequest = g_sideId;
        Log("World talk alongside open mic kind=%d req=%u", static_cast<int>(kind), g_sideId);
        return true;
    }
    Begin(kind, payload);
    if (IsGroupScene(kind)) g_sceneRequest = g_requestId;
    return true;
}

// --- Facing the people one talks with -----------------------------------------------------------------------------
// "Their heads keep going sideways when talking" (the user, 2026-12-07, Fallout 3 and New Vegas). A standing NPC a
// conversation held was frozen facing wherever they happened to face, and the engine's head tracking then twisted the
// neck up to 120-180 degrees toward the one they talked with, the player or a passer-by. A standing NPC this plugin
// holds now turns their body toward the people they talk with, a step at a time (ConversationHeadsTick), and nobody
// in a conversation turns their head more than 35 degrees off their body (ClampActorHeadTrack).
constexpr float kFaceTurnCos = 0.9063f;    // turn the body when the others are more than 25 degrees off
constexpr float kTurnStepDegrees = 15.0f;  // one step every kTurnStepMs: a quick, natural turn
constexpr std::uint64_t kTurnStepMs = 40;
struct Turn {
    float heading = 0.0f;  // degrees, the heading the body ends on
    int stepsLeft = 0;     // a turn the engine does not take (SetAngle refused) gives up
};
std::map<std::uint32_t, Turn> g_turnTo;

void TurnToward(std::uint32_t refId, TESObjectREFR* ref, float x, float y) {
    float heading = 0.0f;
    if (ref && FacePointAngleDegrees(ref, x, y, kFaceTurnCos, heading)) {
        const auto existing = g_turnTo.find(refId);
        const bool fresh = existing == g_turnTo.end() ||
            std::fabs(std::remainder(existing->second.heading - heading, 360.0f)) > 5.0f;
        g_turnTo[refId] = Turn{heading, static_cast<int>(180.0f / kTurnStepDegrees) + 3};
        if (fresh) {
            float now = 0.0f;
            RefHeadingDegrees(ref, now);
            Log("NPC face %08X heading %.0f -> %.0f sit=%.0f", refId, now, heading, SitState(ref));
        }
    } else {
        g_turnTo.erase(refId);
    }
}

void LetGoOfLook(std::uint32_t refId) {
    if (!g_keptLook.erase(refId)) return;
    ActorInfo actor;
    if (!FindActor(refId, actor) || !actor.ref) return;
    Run(Ref(refId) + "StopLook");
    ClampActorHeadTrack(actor.ref, true);
}

// Keep ownership until a held actor can be released, even if they unload first.
std::set<std::uint32_t> g_pendingHoldRelease;

bool SetActorRestrained(std::uint32_t id, TESObjectREFR* ref, bool on) {
    const char* command = on ? "SetRestrained 1" : "SetRestrained 0";
    if (!Run(command, ref)) {
        Log("NPC hold: %s could not be compiled or submitted for %08X", command, id);
        return false;
    }
    if (Restrained(ref) != on) {
        Log("NPC hold: %s did not change restraint for %08X", command, id);
        return false;
    }
    return true;
}

bool TryReleaseActorHold(std::uint32_t id) {
    TESObjectREFR* ref = LoadedActorRef(id);
    if (!ref) return false;
    if (!Restrained(ref)) return true;
    if (!SetActorRestrained(id, ref, false)) return false;
    if (!UsingFurniture(ref)) {
        Run("RemoveScriptPackage", ref);
        if (!Run("evp", ref)) Log("NPC hold: package reevaluation failed for %08X", id);
    }
    Log("NPC hold: released %08X", id);
    return true;
}

void ReleaseActorHold(std::uint32_t id) {
    if (TryReleaseActorHold(id)) {
        g_pendingHoldRelease.erase(id);
    } else if (g_pendingHoldRelease.insert(id).second) {
        Log("NPC hold: release pending for %08X", id);
    }
}

void Stage(std::uint32_t refId, bool on) {
    if (!refId) return;
    ActorInfo actor;
    if (on) {
        // Creatures/robots speak without SetRestrained (eyebots, etc.); combatants stay free to fight.
        if (!FindActor(refId, actor) || !actor.ref || actor.creature || UsingFurniture(actor.ref) || Restrained(actor.ref)) return;
        if (InCombat(actor.ref)) return;
        NpcVoiceCutDialogue(refId);
        if (SetActorRestrained(refId, actor.ref, true)) {
            g_directHold = refId;
            float px = 0.0f, py = 0.0f, pz = 0.0f;
            if (RefPosition(Player(), px, py, pz)) TurnToward(refId, actor.ref, px, py);
        }
    } else if (g_directHold == refId) {
        g_directHold = 0;
        g_turnTo.erase(refId);
        LetGoOfLook(refId);
        ReleaseActorHold(refId);
    }
}

// NPCs a conversation holds in place (SetRestrained 1) until it ends; see HoldCircle.
std::vector<std::uint32_t> g_heldActors;
// Their package is sit. Restraining them in the sit==0 gap between chairs froze the next sit in midair
// (Jasper 00041716, 23:24:24 sit=0 then sit=3 at 2,-191 with no chair).
std::set<std::uint32_t> g_sceneSitters;

bool HeldByUs(std::uint32_t id) {
    return id && (id == g_directHold || std::find(g_heldActors.begin(), g_heldActors.end(), id) != g_heldActors.end());
}

void ReleaseHeldActors() {
    for (std::uint32_t id : g_heldActors) {
        if (id == g_targetRef && !g_directHold) {
            g_directHold = id;  // the player is talking with them: Stage lets them go when that talk ends
            continue;
        }
        LetGoOfLook(id);
        ReleaseActorHold(id);
        g_turnTo.erase(id);
    }
    g_heldActors.clear();
}

bool TryStopConversationTravel(std::uint32_t id) {
    TESObjectREFR* ref = LoadedActorRef(id);
    if (!ref) return false;
    if (!ConversationTravelActive(ref)) return true;
    return Run("RemoveScriptPackage", ref) && !ConversationTravelActive(ref);
}

void StopConversationTravel(std::uint32_t id) {
    if (id && !TryStopConversationTravel(id)) {
        Log("Gather Travel cleanup pending: walker=%08X", id);
        g_releaseTravel.insert(id);
    }
}

void ReleaseGather(bool releaseAnchor = true) {
    if (!g_gather.active) return;
    for (const GatherWalker& walker : g_gather.walkers)
        if (walker.issued) StopConversationTravel(walker.id);
    if (releaseAnchor && g_gather.anchorHeld) ReleaseHeldActors();
    g_gather = GatherState{};
}

std::vector<std::uint32_t> g_sceneHeard;  // who has spoken in the scene request in flight (AdoptSceneSpeaker)

bool CanConverse(const ActorInfo& actor) {
    if (!actor.ref || !actor.refId || actor.dead) return false;
    try {
        if (Sleeping(actor.ref)) return false;
    } catch (...) {
        return false;
    }
    return CanActorSpeak(actor);
}

std::string ParticipantsJson(const std::vector<ActorInfo>& group);
std::string CandidateGroupsJson(const std::vector<std::vector<ActorInfo>>& groups);
bool GroupOrPlayerInCombat(const std::vector<ActorInfo>& group);
bool AnyNearbyCombat();

// A scene is bound to the circle of people who started it (defined with the conversation circles below).
void BindSceneCircle(std::uint32_t request, const std::vector<ActorInfo>& cast,
                     const std::vector<std::vector<ActorInfo>>& offered = {});

bool BeginRadiant(const std::vector<ActorInfo>& cast, bool cont) {
    if (!g_listenWanted) return false;
    if (cast.size() < 2) return false;
    int round = cont ? g_radiantRounds + 1 : 1;
    if (round < 1) round = 1;
    g_sceneGroup = cast;
    g_sceneHeard.clear();
    g_sceneRound = round;
    if (!DispatchWorld(Pending::Radiant, BasePayload("radiant_conversation") + ",\"participants\":" + ParticipantsJson(cast) +
                                ",\"candidate_groups\":" + CandidateGroupsJson({cast}) +
                                ",\"scene_round\":" + std::to_string(round) +
                                ",\"is_continue\":" + (cont ? "true" : "false") + ",\"previous_participants\":[]," +
                                "\"in_combat\":" + (GroupOrPlayerInCombat(cast) ? "true" : "false") +
                                ",\"player_data\":" + PlayerDataJson() + ",\"nearby_entities\":" + NearbyJson(1500.0f) + "}"))
        return false;
    BindSceneCircle(g_sceneRequest, cast);
    g_radiantRounds = round;
    return true;
}

bool BeginListenContinue(const std::vector<ActorInfo>& cast, int nextRound) {
    if (cast.size() < 2 || nextRound < 2) return false;
    std::string prev = "[";
    for (size_t i = 0; i < cast.size(); ++i) prev += (i ? "," : "") + JsonStr(FormIdHex(cast[i].baseId));
    prev += "]";
    g_sceneGroup = cast;
    g_sceneHeard.clear();
    g_sceneRound = nextRound;
    g_stickyListenCast.clear();
    for (const ActorInfo& a : cast) g_stickyListenCast.push_back(a.refId);
    g_stickyListenCombat = GroupOrPlayerInCombat(cast) || AnyNearbyCombat();
    g_stickyListenUntil = NowMs() + (g_stickyListenCombat ? Secs(45, 70) : Secs(20, 35));
    if (!DispatchWorld(Pending::Listen, BasePayload("listen_to_conversation") + ",\"participants\":" + ParticipantsJson(cast) +
                                ",\"candidate_groups\":" + CandidateGroupsJson({cast}) +
                                ",\"scene_round\":" + std::to_string(nextRound) +
                                ",\"is_continue\":true,\"previous_participants\":" + prev +
                                ",\"in_combat\":" + (GroupOrPlayerInCombat(cast) ? "true" : "false") +
                                ",\"player_data\":" + PlayerDataJson() + ",\"nearby_entities\":" +
                                HeardNearbyJson(kOverhearUnits) + "}")) {
        return false;
    }
    BindSceneCircle(g_sceneRequest, cast);
    return true;
}


void ShowPrivacyOnce() {
    if (g_privacyShown) return;
    g_privacyShown = true;
    HudMessage("Sentient sends nearby game details to the AI set in .env (local model by default).", 5.0f);
}


bool CanParleyWith(const ActorInfo& actor) {
    auto* player = Player();
    if (!player || !actor.ref || actor.dead || actor.creature || actor.distance > 500.0f ||
        !InCombat(player) || !InCombat(actor.ref) || WeaponOut(player)) return false;
    const auto role = Lower(actor.name + " " + actor.className + " " + actor.primaryFaction);
    if (role.find("guard") != std::string::npos || role.find("officer") != std::string::npos) return false;
    bool isOutlaw = false;
    for (const char* keyword : {"bandit", "raider", "fiend", "marauder", "powder ganger", "jackal", "viper"}) {
        if (role.find(keyword) != std::string::npos) isOutlaw = true;
    }
    if (!isOutlaw) return false;
    for (const auto& other : NearbyActors(1000.0f, 48)) {
        if (other.refId != actor.refId && other.ref && !other.dead && InCombat(other.ref)) return false;
    }
    return true;
}

int MoneyInHand() {
    for (const auto& item : ActorItems(Player())) {
        if (item.formId == 0x0000000F) return item.count;
    }
    return 0;
}

void SendDialogue(const ActorInfo& target, const std::string& prompt) {
    g_tradeRef = 0;
    g_requested.clear();
    g_offered.clear();
    if (!CanActorSpeak(target)) {
        Log("Dialogue: %s skipped; creature speech is off", target.name.c_str());
        return;
    }
    // A player-started conversation takes priority over ambient/radiant/bark
    // presentation. IPC cancellation alone does not clear subtitles, audio,
    // or queued scene lines that have already reached the presentation layer.
    if (g_targetRef != target.refId) {
        Stage(g_targetRef, false);
        Stage(target.refId, true);
    }
    std::string dispName = DisplayActorName(target);
    if (g_targetRef != target.refId || !(target.refId)) { g_tradeRef = 0; g_requested.clear(); g_offered.clear(); }
    g_targetRef = target.refId;
    g_targetName = dispName;
    g_targetVoice = target.voiceTypeId;
    std::string p = BasePayload("dialogue") + ",\"prompt\":" + JsonStr(prompt) + ",\"npc\":" + JsonStr(target.name) +
                    ",\"npc_id\":" + JsonStr(FormIdHex(target.baseId)) +
                    ",\"instance_id\":" + JsonStr(FormIdHex(target.refId)) +
                    ",\"entity_type\":" + JsonStr(target.creature ? "Creature" : "NPC") +
                    ",\"intelligence\":\"50\",\"system_prompt\":\"\",\"player_data\":" + PlayerDataJson() +
                    ",\"nearby_entities\":" + NearbyJson(1500.0f) + ",\"target_data\":" + TargetDataJson(target) +
                    ",\"in_combat\":" + (InCombat(Player()) ? "true" : "false") +
                    ",\"can_parley\":" + (CanParleyWith(target) ? "true" : "false") + "}";
    Begin(Pending::Dialogue, p);
}

void EndConversation(bool quiet, bool touchWorld = true) {
    if (touchWorld) {
        Stage(g_targetRef, false);  // never run script lines while a save is loading
    } else {
        g_gather = GatherState{};
        g_directHold = 0;
    }
    if (g_pending == Pending::Mic) IpcSend(BasePayload("cancel_microphone_listen") + "}");
    CancelActive();
    if (touchWorld) StopPlayerLines();
    else StopAllLines(false);
    g_pending = Pending::None;
    if (g_targetRef != 0 || !(0)) { g_tradeRef = 0; g_requested.clear(); g_offered.clear(); }
    g_targetRef = 0;
    // Open mic is its own switch. Ending a partner, walking out of range, or
    // changing cells must not force the player to press F7 again.
    if (g_micMode) g_listenAfterReply = true;
    else g_listenAfterReply = false;
    g_listenMode = g_listenWanted;
    if (!g_sideId && g_sceneGroup.empty()) {
        g_sceneRound = 0;
        g_radiantRounds = 0;
    }
    g_offered.clear();
    g_requested.clear();
    SetHudStatus("");
    if (!quiet) HudMessage("Conversation ended.", 1.5f);
}

void StartMicListen() {
    Begin(Pending::Mic, BasePayload("listen_for_speech") + ",\"timeout\":12}");
    HudMessage("Listening... speak now", 2.5f);
}

bool GroupOrPlayerInCombat(const std::vector<ActorInfo>& group) {
    if (TESObjectREFR* player = Player(); player && InCombat(player)) return true;
    for (const ActorInfo& a : group) {
        if (a.ref && InCombat(a.ref)) return true;
    }
    return false;
}

std::string ParticipantCombatFields(const ActorInfo& a) {
    std::string fields;
    if (a.ref && InCombat(a.ref)) fields += ",\"in_combat\":true";
    if (a.isTeammate) fields += ",\"is_teammate\":true";
    if (a.disposition >= 0) fields += ",\"disposition\":" + std::to_string(static_cast<int>(a.disposition));
    TESObjectREFR* player = Player();
    TESObjectREFR* target = a.ref ? CombatTargetOf(a.ref) : nullptr;
    if (target) {
        if (player && target == player) {
            fields += ",\"combat_target\":" + JsonStr(PlayerName());
            fields += ",\"combat_target_is_player\":true";
            fields += ",\"hostile\":true";
        } else {
            ActorInfo info;
            if (Describe(target, info)) {
                if (!info.name.empty()) fields += ",\"combat_target\":" + JsonStr(info.name);
                if (info.refId) fields += ",\"combat_target_ref\":" + JsonStr(FormIdHex(info.refId));
            }
            if (a.ref && InCombat(a.ref) && !a.isTeammate && a.disposition >= 0.0 && a.disposition < 30.0)
                fields += ",\"hostile\":true";
        }
    } else if (a.ref && InCombat(a.ref) && !a.isTeammate && a.disposition >= 0.0 && a.disposition < 30.0) {
        fields += ",\"hostile\":true";
    }
    return fields;
}

std::string ParticipantsJson(const std::vector<ActorInfo>& group) {
    TESObjectREFR* player = Player();
    std::string parts = "[";
    for (size_t i = 0; i < group.size(); ++i) {
        const ActorInfo& a = group[i];
        if (i) parts += ",";
        parts += "{\"id\":" + JsonStr(FormIdHex(a.baseId)) + ",\"refId\":" + JsonStr(FormIdHex(a.refId)) +
                 ",\"instance_id\":" + JsonStr(FormIdHex(a.refId)) + ",\"name\":" + JsonStr(a.name) +
                 ",\"race\":" + JsonStr(a.race) + ",\"gender\":" + JsonStr(a.female ? "female" : "male") +
                 ",\"class\":" + JsonStr(a.className) +
                 ",\"voice_type\":" + JsonStr(a.voiceTypeId ? FormIdHex(a.voiceTypeId) : "") +
                 ",\"faction\":" + JsonStr(a.primaryFaction) + ",\"level\":" + std::to_string(a.level) +
                 ",\"type\":" + JsonStr(a.creature ? "Creature" : "NPC") +
                 ",\"distance_to_player\":" + std::to_string(static_cast<int>(a.distance)) +
                 ",\"los_to_player\":" + (Detects(a.ref, player) ? "true" : "false") +
                 ",\"detected_player\":" + (PrivacyDetected(a, player) ? "true" : "false") +
                 ",\"privacy_tier\":" + JsonStr(PrivacyTier(a, player)) + ParticipantCombatFields(a) + "}";
    }
    return parts + "]";
}

// --- Conversation circles (2026-12-07, the user: "they are talking from so far away ... look at this as a whole").
// An overheard conversation is between people who are really together: settled (seated, or standing still for a
// moment rather than walking past each other), within talking distance of everyone else in it, on the same floor,
// and it starts only where the player hears it. The scene then belongs to that circle and only its people end it: when
// one leaves the shared place/floor, dies, or sleeps, the AI stops writing it and its waiting lines are not said.
// Combat movement must NOT end the scene — fighters stay free (no SetRestrained) and routinely drift while still
// talking. The player walking away does not end it: each line is said by its NPC in the world, native 3D sound fades
// it, and its words show only while the player hears.
constexpr float kCircleUnits = 700.0f;         // ambient group / in-place conversation distance
constexpr float kCircleFloorUnits = 120.0f;    // interiors / real multi-storey
constexpr float kOutdoorFloorUnits = 360.0f;   // open yards (Springvale school) — rubble/slopes, not floors
constexpr float kArrivalRange = 170.0f;        // walk this close, and be able to see each other, before the talk starts
constexpr float kBarkUnits = 900.0f;           // solo ambient bark radius (must match HasSingle + TryAmbientBark)

bool LineHeard(std::uint32_t speakerRef, Hearing& why);

// A wall in the same interior is not a conversation. Ongoing scenes use CircleTogether, which does not call this,
// because cached LOS can flicker once people are already talking. Starting and facing still require a real sight path.
bool ConversationVisible(const ActorInfo& a, const ActorInfo& b) {
    if (!a.ref || !b.ref || !SamePlace(a.ref, b.ref)) return false;
    if (!SameInteriorCell(a.ref, b.ref)) return true;
    try {
        return HasLineOfSight(a.ref, b.ref) || HasLineOfSight(b.ref, a.ref);
    } catch (...) {
        return false;
    }
}

float FloorSlack(const ActorInfo& a) {
    // SameInteriorCell(ref, ref) is true only in a real interior; open yards (Springvale) use the outdoor slack.
    if (a.ref && !SameInteriorCell(a.ref, a.ref)) return kOutdoorFloorUnits;
    return kCircleFloorUnits;
}

bool SameFloor(const ActorInfo& a, const ActorInfo& b) {
    if (!a.ref || !b.ref) return false;
    try {
        float ax = 0.0f, ay = 0.0f, az = 0.0f, bx = 0.0f, by = 0.0f, bz = 0.0f;
        if (!RefPosition(a.ref, ax, ay, az) || !RefPosition(b.ref, bx, by, bz)) return false;
        return std::fabs(az - bz) <= (std::max)(FloorSlack(a), FloorSlack(b));
    } catch (...) {
        return false;
    }
}

// Within talking distance of each other, in the same place, and on the same floor.
bool Together(const ActorInfo& a, const ActorInfo& b, float slack = 0.0f) {
    if (!a.ref || !b.ref) return false;
    if (!ConversationVisible(a, b)) return false;
    try {
        return SameFloor(a, b) && ActorDistance(a.ref, b.ref) <= kCircleUnits + slack;
    } catch (...) {
        return false;
    }
}

// Once an overheard scene has started, cached NPC line-of-sight can flicker between frames in Fallout 3.
// Keep the scene alive while its participants remain physically together; LOS is only an admission check.
bool CircleTogether(const ActorInfo& a, const ActorInfo& b, float slack = 0.0f) {
    if (!a.ref || !b.ref || !SamePlace(a.ref, b.ref)) return false;
    try {
        return SameFloor(a, b) && ActorDistance(a.ref, b.ref) <= kCircleUnits + slack;
    } catch (...) {
        return false;
    }
}

bool CircleGroupTogether(const std::vector<ActorInfo>& group) {
    if (group.size() < 2) return false;
    for (std::size_t i = 0; i < group.size(); ++i)
        for (std::size_t j = i + 1; j < group.size(); ++j)
            if (!CircleTogether(group[i], group[j])) return false;
    return true;
}

struct CirclePos {
    float x = 0.0f, y = 0.0f;
};
struct SceneCircle {
    std::uint32_t request = 0;                          // the scene request the circle belongs to
    std::vector<std::uint32_t> cast;                    // who is in the conversation
    std::map<std::uint32_t, CirclePos> start;           // where each of them stood when it began (refreshed mid-fight)
    std::vector<std::vector<std::uint32_t>> offered;    // every circle offered to the AI's director with the request
    const void* place = nullptr;                        // the player's place when it began (a door leaves it behind)
    std::uint64_t nextCheck = 0;
    std::uint64_t nextTraceAt = 0;
    bool ended = false;
};
SceneCircle g_circle;

// Recent participants get time to run their normal packages before another group scene.
std::map<std::uint32_t, std::uint64_t> g_sceneRestUntil;

bool RestingAfterScene(std::uint32_t refId, std::uint64_t now) {
    const auto it = g_sceneRestUntil.find(refId);
    return it != g_sceneRestUntil.end() && now < it->second;
}

bool AnyNearbyCombat() {
    if (TESObjectREFR* player = Player(); player && InCombat(player)) return true;
    for (const ActorInfo& a : NearbyActors(kOverhearUnits, 48)) {
        if (a.ref && !a.dead && InCombat(a.ref)) return true;
    }
    return false;
}

void ResetSceneCircle() {
    g_circle = SceneCircle{};
    g_sceneSitters.clear();
    g_sceneGroup.clear();
    g_sceneHeard.clear();
    g_sceneRound = 0;
    g_radiantRounds = 0;
}

void FinishSceneCircle(std::uint64_t now) {
    const bool combat = g_stickyListenCombat || AnyNearbyCombat() || GroupOrPlayerInCombat(g_sceneGroup);
    const std::uint64_t rest = combat ? Secs(28, 40) : Secs(18, 30);
    for (auto it = g_sceneRestUntil.begin(); it != g_sceneRestUntil.end();) {
        if (now >= it->second) it = g_sceneRestUntil.erase(it);
        else ++it;
    }
    g_stickyListenCast = g_circle.cast;
    g_stickyListenCombat = combat;
    g_stickyListenUntil = now + (combat ? Secs(45, 70) : Secs(20, 35));
    for (std::uint32_t id : g_circle.cast) {
        g_sceneRestUntil[id] = now + rest;
        Log("Scene cooldown req=%u: ref=%08X for %u seconds%s",
            g_circle.request, id, static_cast<unsigned>(rest / 1000), combat ? " (combat stick)" : "");
    }
    ReleaseHeldActors();
    ResetSceneCircle();
    // Let the overheard exchange breathe before another nearby pair starts (esp. mid-fight thrash).
    g_nextSceneAt = now + (combat ? Secs(8, 14) : Secs(2, 4));
}

std::uint64_t g_nextReleaseCheck = 0;

void ReleaseConversationActorsTick(std::uint64_t now) {
    if ((g_pendingHoldRelease.empty() && g_releaseTravel.empty()) || now < g_nextReleaseCheck) return;
    g_nextReleaseCheck = now + 1000;
    for (auto it = g_releaseTravel.begin(); it != g_releaseTravel.end();) {
        if (TryStopConversationTravel(*it)) it = g_releaseTravel.erase(it);
        else ++it;
    }
    for (auto it = g_pendingHoldRelease.begin(); it != g_pendingHoldRelease.end();) {
        if (HeldByUs(*it) || TryReleaseActorHold(*it)) it = g_pendingHoldRelease.erase(it);
        else ++it;
    }
}

// Peaceful MeetingGroup / Stage leave SetRestrained on actors who then fight when the player attacks.
// Combat stickiness keeps speech alive — locomotion/AI must be freed immediately (never silence).
// Gate to the player or this cast/gather — unrelated fights in earshot must not drop peaceful holds.
void FreeCombatLocomotion() {
    const bool sceneLive = g_circle.request && !g_circle.ended;
    const bool playerFighting = []() {
        TESObjectREFR* player = Player();
        return player && InCombat(player);
    }();
    bool castFighting = false;
    if (sceneLive) {
        for (std::uint32_t cid : g_circle.cast) {
            if (TESObjectREFR* cref = LoadedActorRef(cid); cref && InCombat(cref)) {
                castFighting = true;
                break;
            }
        }
    }
    const bool sceneHostilities = playerFighting || castFighting;
    auto shouldFree = [&](std::uint32_t id, TESObjectREFR* ref) -> bool {
        if (!ref) return false;
        if (InCombat(ref)) return true;
        // Player / cast opened fire on a peaceful scene: free before the engine marks each InCombat.
        return sceneHostilities && sceneLive &&
               std::find(g_circle.cast.begin(), g_circle.cast.end(), id) != g_circle.cast.end();
    };
    if (g_directHold) {
        if (TESObjectREFR* ref = LoadedActorRef(g_directHold); shouldFree(g_directHold, ref))
            Stage(g_directHold, false);
    }
    for (auto it = g_heldActors.begin(); it != g_heldActors.end();) {
        const std::uint32_t id = *it;
        TESObjectREFR* ref = LoadedActorRef(id);
        if (!shouldFree(id, ref)) {
            ++it;
            continue;
        }
        LetGoOfLook(id);
        ReleaseActorHold(id);
        g_turnTo.erase(id);
        StopConversationTravel(id);
        Log("Combat free: released hold on %08X so combat AI can move", id);
        it = g_heldActors.erase(it);
    }
    if (g_gather.active) {
        bool combatGather = playerFighting;
        ActorInfo anchor, walker;
        if (FindActor(g_gather.anchor, anchor) && anchor.ref && InCombat(anchor.ref)) combatGather = true;
        for (const GatherWalker& order : g_gather.walkers)
            if (FindActor(order.id, walker) && walker.ref && InCombat(walker.ref)) combatGather = true;
        if (combatGather) {
            Log("Combat free: dropping gather so combat AI runs");
            ReleaseGather();
        }
    }
}

void BindCircleMember(const ActorInfo& a) {
    if (!a.ref || std::find(g_circle.cast.begin(), g_circle.cast.end(), a.refId) != g_circle.cast.end()) return;
    g_circle.cast.push_back(a.refId);
    g_circle.start[a.refId] = CirclePos{a.x, a.y};
}

// Everyone standing in a conversation stays put until it is over (SetRestrained 1; released when it ends: the user,
// 2026-12-07, "force the NPCs to do what we want"). A seated NPC keeps their seat and is never touched; the player's
// companions, and anyone the game itself already holds, are left alone.
// The sit package is still current after he stands, so he walks to the next chair (Stan, 23:28:19,
// sit=0 at 46,-223, then across the room). A travel package on this spot replaces it before the hold.
bool PlantStandPackage(const ActorInfo& a) {
    TESObjectREFR* marker = ConversationTravelMarker(nullptr);
    std::uint32_t packageId = ConversationTravelPackageId(3);
    if (!packageId) packageId = ConversationTravelPackageId(0);
    if (!a.ref || !marker || !packageId || !PlaceConversationTravelMarker(marker, a.ref)) {
        Log("NPC stand package failed %08X", a.refId);
        return false;
    }
    if (!Run("AddScriptPackage " + FormIdHex(packageId), a.ref)) {
        Log("NPC stand package failed %08X: AddScriptPackage %08X", a.refId, packageId);
        return false;
    }
    Log("NPC stand package %08X package=%08X", a.refId, packageId);
    return true;
}

void HoldMember(const ActorInfo& a) {
    if (!a.ref || !a.refId || a.dead || HeldByUs(a.refId)) return;
    const double sit = SitState(a.ref);
    if (InCombat(a.ref)) {
        Log("NPC hold skipped %08X: in combat", a.refId);
        return;
    }
    if (sit != 0.0 || Sleeping(a.ref)) {
        Log("NPC hold skipped %08X: sit=%.0f sleeping=%d", a.refId, sit, Sleeping(a.ref) ? 1 : 0);
        return;
    }
    if (Restrained(a.ref)) {
        Log("NPC hold skipped %08X: already restrained", a.refId);
        return;
    }
    if (SetActorRestrained(a.refId, a.ref, true)) {
        g_heldActors.push_back(a.refId);
        Log("NPC hold: restrained %08X for the scene", a.refId);
    }
}

// Everyone a conversation holds standing faces the middle of the others there: two people face each other, three
// or more stand in a ring. Someone still walking over is not faced until they get there.
void FaceCircle() {
    std::vector<std::pair<std::uint32_t, TESObjectREFR*>> here;
    for (std::uint32_t id : g_circle.cast) {
        if (TESObjectREFR* ref = LoadedActorRef(id)) here.emplace_back(id, ref);
    }
    for (const auto& m : here) {
        if (!HeldByUs(m.first) || InCombat(m.second) || UsingFurniture(m.second)) continue;
        float sx = 0.0f, sy = 0.0f;
        int n = 0;
        for (const auto& o : here) {
            float x = 0.0f, y = 0.0f, z = 0.0f;
            if (o.first == m.first || !SamePlace(m.second, o.second) || !RefPosition(o.second, x, y, z)) continue;
            if (SameInteriorCell(m.second, o.second)) {
                bool seen = false;
                try { seen = HasLineOfSight(m.second, o.second) || HasLineOfSight(o.second, m.second); }
                catch (...) { seen = false; }
                if (!seen) continue;
            }
            sx += x;
            sy += y;
            ++n;
        }
        if (n) TurnToward(m.first, m.second, sx / static_cast<float>(n), sy / static_cast<float>(n));
        else g_turnTo.erase(m.first);
    }
}

// Each frame of a conversation: a held NPC still turning takes the next step, and the head of everyone in it
// (talking or listening, standing or seated, or talking with the player) stays within 35 degrees of their body.
std::uint64_t g_nextTurnStep = 0, g_nextHeadClamp = 0;
std::map<std::uint32_t, std::uint64_t> g_clampLogAt;  // at most one log line per NPC every 3 s

void ConversationHeadsTick(std::uint64_t now) {
    if (!g_turnTo.empty() && now >= g_nextTurnStep) {
        g_nextTurnStep = now + kTurnStepMs;
        for (auto it = g_turnTo.begin(); it != g_turnTo.end();) {
            TESObjectREFR* ref = HeldByUs(it->first) ? LoadedActorRef(it->first) : nullptr;
            float current = 0.0f;
            if (!ref || InCombat(ref) || UsingFurniture(ref) || --it->second.stepsLeft < 0 || !RefHeadingDegrees(ref, current)) {
                it = g_turnTo.erase(it);
                continue;
            }
            const float delta = std::remainder(it->second.heading - current, 360.0f);
            const bool last = std::fabs(delta) <= kTurnStepDegrees;
            float next = last ? it->second.heading : current + (delta > 0.0f ? kTurnStepDegrees : -kTurnStepDegrees);
            if (next < 0.0f) next += 360.0f;
            if (next >= 360.0f) next -= 360.0f;
            char angle[32];
            std::snprintf(angle, sizeof(angle), "%.1f", next);
            const bool submitted = Run(std::string("SetAngle Z ") + angle, ref);
            // SetRestrained keeps the body on the heading it had. Write the angle the command was refused.
            SetHeadingDegrees(ref, next);
            if (!submitted && it->second.stepsLeft == static_cast<int>(180.0f / kTurnStepDegrees) + 2)
                Log("NPC face %08X: SetAngle Z %s refused; heading written directly", it->first, angle);
            if (last) it = g_turnTo.erase(it);
            else ++it;
        }
    }
    if (now < g_nextHeadClamp) return;
    g_nextHeadClamp = now + 50;
    std::set<std::uint32_t> ids(g_heldActors.begin(), g_heldActors.end());
    if (g_circle.request && !g_circle.ended) ids.insert(g_circle.cast.begin(), g_circle.cast.end());
    for (std::uint32_t id : {g_directHold, g_targetRef, g_lineLook.speaker, g_lineLook.partner})
        if (id && id != 0x14) ids.insert(id);
    for (std::uint32_t id : ids) {
        TESObjectREFR* ref = LoadedActorRef(id);
        if (ref && !InCombat(ref) && ClampActorHeadTrack(ref) && now >= g_clampLogAt[id]) {
            g_clampLogAt[id] = now + 3000;
            Log("Head clamp: %08X turned its head past 35 degrees; let go", id);
        }
    }
}

void HoldCircle() {
    for (std::uint32_t id : g_circle.cast) {
        ActorInfo a;
        if (FindActor(id, a)) HoldMember(a);
    }
    FaceCircle();
}

void BindSceneCircle(std::uint32_t request, const std::vector<ActorInfo>& cast,
                     const std::vector<std::vector<ActorInfo>>& offered) {
    ReleaseHeldActors();  // whoever the last conversation held goes back to what they were doing
    g_circle = SceneCircle{};
    g_sceneSitters.clear();
    if (!request || cast.size() < 2) return;
    g_circle.request = request;
    g_circle.place = PlayerPlacePtr();
    g_circle.nextTraceAt = NowMs();
    for (const ActorInfo& a : cast) BindCircleMember(a);
    for (const auto& g : offered) {
        std::vector<std::uint32_t> ids;
        for (const ActorInfo& a : g) ids.push_back(a.refId);
        g_circle.offered.push_back(std::move(ids));
    }
    // Stick with this overheard cast for continues / next gather preference.
    g_stickyListenCast.clear();
    for (const ActorInfo& a : cast) g_stickyListenCast.push_back(a.refId);
    g_stickyListenCombat = GroupOrPlayerInCombat(cast) || AnyNearbyCombat();
    g_stickyListenUntil = NowMs() + (g_stickyListenCombat ? Secs(45, 70) : Secs(20, 35));
    HoldCircle();
    Log("Scene bound req=%u: %u people standing together, %u held", request,
        static_cast<unsigned>(g_circle.cast.size()),
        static_cast<unsigned>(g_heldActors.size()));
}

// The AI gave a line to someone outside the circle: they join if they stand with it, and when they belong to another
// circle offered with the request (the director switched groups), the scene moves to that circle.
bool AdmitToCircle(std::uint32_t refId) {
    ActorInfo who;
    if (RestingAfterScene(refId, NowMs()) || !FindActor(refId, who) || !who.ref || who.dead) return false;
    for (std::uint32_t id : g_circle.cast) {
        ActorInfo m;
        if (FindActor(id, m) && Together(who, m)) {
            BindCircleMember(who);
            HoldMember(who);
            FaceCircle();
            return true;
        }
    }
    for (const auto& ids : g_circle.offered) {
        if (std::find(ids.begin(), ids.end(), refId) == ids.end()) continue;
        ReleaseHeldActors();
        g_circle.cast.clear();
        g_circle.start.clear();
        for (std::uint32_t id : ids) {
            ActorInfo m;
            if (FindActor(id, m)) BindCircleMember(m);
        }
        HoldCircle();
        Log("Scene req=%u moved to the group of %s", g_circle.request, DisplayActorName(who).c_str());
        return true;
    }
    return false;
}

// Group dialogue is rechecked at playback time because the player may move while the AI is writing.
LineFate SceneLineFate(std::uint32_t speakerRef, std::uint32_t sceneRequest, Hearing& why) {
    if (!sceneRequest) {
        const bool heard = LineHeard(speakerRef, why);
        return heard ? LineFate::Heard : LineFate::Dropped;
    }
    if (sceneRequest != g_circle.request || g_circle.ended) {
        why = Hearing::SceneUnavailable;
        return LineFate::Dropped;
    }
    for (std::uint32_t id : g_circle.cast) {
        ActorInfo member;
        if (FindActor(id, member) && member.ref && Sleeping(member.ref)) return LineFate::Waiting;
    }
    const bool heard = LineHeard(speakerRef, why);
    if (std::find(g_circle.cast.begin(), g_circle.cast.end(), speakerRef) == g_circle.cast.end() && !AdmitToCircle(speakerRef)) {
        why = Hearing::TooFar;
        return LineFate::Dropped;
    }
    // Participants were checked when the scene began. Native positional audio fades with distance; transient LOS /
    // earshot / combat drift must not cancel lines that were already dispatched.
    return heard ? LineFate::Heard : LineFate::OutOfEarshot;
}

bool SceneStillRunning(std::uint32_t request) {
    return request && ((g_sideId == request && !g_sideAbandoned) || (IsGroupScene(g_pending) && g_requestId == request));
}

// The conversation is over where it stands: the AI stops writing it (and records only the lines that played), and
// its lines still waiting are not played. The line already playing finishes (DropSceneLines leaves the active line).
void EndSceneCircle(const std::string& why) {
    g_circle.ended = true;
    Log("Scene ended req=%u: %s", g_circle.request, why.c_str());
    if (g_sideId && g_sideId == g_circle.request) {
        AbandonWorldTalk("the scene ended");
    } else if (IsGroupScene(g_pending) && g_requestId == g_circle.request) {
        CancelActive();
        g_pending = Pending::None;
    }
    DropSceneLines(g_circle.request);
    const std::uint64_t now = NowMs();
    FinishSceneCircle(now);
    // Do not start a replacement scene while the last utterance is still on the speakers.
    const std::uint64_t next = now + (LinesPlaying() ? Secs(2, 4) : Secs(1, 2));
    if (g_nextSceneAt < next) g_nextSceneAt = next;
}

bool MeetingGroupReady(const std::vector<ActorInfo>& group);
bool BeginListenContinue(const std::vector<ActorInfo>& cast, int nextRound);

void CheckSceneCircle(std::uint64_t now) {
    if (!g_circle.request || g_circle.ended) return;
    if (!SceneStillRunning(g_circle.request) && !LinesPlaying()) {
        // Flow: keep the same overheard pair for a couple continues before resting / swapping.
        std::vector<ActorInfo> still;
        for (std::uint32_t id : g_circle.cast) {
            ActorInfo cur;
            if (FindActor(id, cur) && cur.ref && !cur.dead && CanActorSpeak(cur)) still.push_back(cur);
        }
        const bool combat = GroupOrPlayerInCombat(still) || AnyNearbyCombat();
        const int maxRounds = combat ? 3 : 2;
        if (g_listenMode && still.size() >= 2 && MeetingGroupReady(still) && g_sceneRound > 0 &&
            g_sceneRound < maxRounds && g_pending == Pending::None && !g_sideId) {
            Log("Scene sticky continue: round %d -> %d (%zu cast, combat=%d)", g_sceneRound, g_sceneRound + 1,
                still.size(), combat ? 1 : 0);
            if (BeginListenContinue(still, g_sceneRound + 1)) return;
        }
        FinishSceneCircle(now);
        return;
    }
    if (now < g_circle.nextCheck) return;
    g_circle.nextCheck = now + 400;
    // Only its people end a conversation; the player walking away does not. Through a door, or into another
    // worldspace, the player leaves them behind, as in the game itself.
    const void* place = PlayerPlacePtr();
    if (place && g_circle.place && place != g_circle.place) return EndSceneCircle("the player left");
    std::vector<ActorInfo> here;
    bool waitingForAwakeParticipant = false;
    for (std::uint32_t id : g_circle.cast) {
        ActorInfo cur;
        if (!FindActor(id, cur) || !cur.ref) continue;  // too far from the player to look at: still talking
        const std::string name = DisplayActorName(cur);
        if (cur.dead) return EndSceneCircle(name + " is dead");
        if (Sleeping(cur.ref)) {
            waitingForAwakeParticipant = true;
            continue;
        }
        // Combatants are not restrained; they strafe/advance while talking. Never treat fight movement as walk-off.
        if (InCombat(cur.ref)) {
            if (auto it = g_circle.start.find(id); it != g_circle.start.end()) {
                it->second.x = cur.x;
                it->second.y = cur.y;
            }
        } else {
            const double sit = SitState(cur.ref);
            if (sit != 0.0) {
                // On a chair, or getting in or out. Restraining here froze the sit idle in midair.
                if (g_sceneSitters.insert(id).second)
                    Log("NPC sit %08X: sit=%.0f, left on the furniture", id, sit);
                if (HeldByUs(id)) {
                    g_turnTo.erase(id);
                    LetGoOfLook(id);
                    ReleaseActorHold(id);
                    g_heldActors.erase(std::remove(g_heldActors.begin(), g_heldActors.end(), id), g_heldActors.end());
                    Log("NPC hold released %08X: sit=%.0f, the sit was freezing off the chair", id, sit);
                }
            } else if (!HeldByUs(id)) {
                // Stood up. Replace the sit package before the hold, or he walks to the next chair.
                if (!g_sceneSitters.count(id) || PlantStandPackage(cur)) HoldMember(cur);
            }
        }
        here.push_back(cur);
    }
    // Facing is decided again after someone stands up. The bind-time pass skipped Lamar while sit=2.
    FaceCircle();
    if (waitingForAwakeParticipant || here.size() < 2) return;
    const bool combatKeep = GroupOrPlayerInCombat(here) || AnyNearbyCombat();
    const bool trace = now >= g_circle.nextTraceAt;
    if (trace) g_circle.nextTraceAt = now + 1000;
    for (const ActorInfo& m : here) {
        bool withSomeone = false;
        for (const ActorInfo& o : here) {
            if (o.refId == m.refId) continue;
            // Mid-fight slopes/strafe were ending healthy scenes on floor_delta / Together alone.
            // Same place + still in conversation range is enough while combat is live.
            const float apart = ActorDistance(m.ref, o.ref);
            const bool sameConversationLevel =
                SamePlace(m.ref, o.ref) &&
                (SameFloor(m, o) || (combatKeep && apart <= kCircleUnits + 120.0f));
            const bool together =
                combatKeep ? (sameConversationLevel && apart <= kCircleUnits + 150.0f)
                           : Together(m, o, 150.0f);
            if (trace) {
                const float floorDelta = std::fabs(m.z - o.z);
                float head = 0.0f, aim = 0.0f;
                RefHeadingDegrees(m.ref, head);
                aim = std::atan2(o.x - m.x, o.y - m.y) * 57.2957795f;
                if (aim < 0.0f) aim += 360.0f;
                Log("Scene trace req=%u actor=%s (%08X) pos=%.0f,%.0f,%.0f held=%d restrained=%d "
                    "sit=%.0f sleep=%d travel=%d head=%.0f aim=%.0f off=%.0f partner=%s apart=%.0f same_place=%d floor_delta=%.0f together=%d combat=%d",
                    g_circle.request, DisplayActorName(m).c_str(), m.refId, m.x, m.y, m.z,
                    HeldByUs(m.refId) ? 1 : 0, Restrained(m.ref) ? 1 : 0, SitState(m.ref),
                    Sleeping(m.ref) ? 1 : 0, ConversationTravelActive(m.ref) ? 1 : 0, head, aim,
                    std::remainder(aim - head, 360.0f), DisplayActorName(o).c_str(),
                    apart, SamePlace(m.ref, o.ref) ? 1 : 0, floorDelta,
                    together ? 1 : 0, combatKeep ? 1 : 0);
            }
            if (together) {
                withSomeone = true;
                break;
            }
        }
        if (!withSomeone) {
            for (const ActorInfo& o : here) {
                if (o.refId == m.refId) continue;
                Log("Scene separation trace req=%u actor=%s (%08X) partner=%s (%08X) apart=%.0f same_place=%d "
                    "floor_delta=%.0f combat=%d",
                    g_circle.request, DisplayActorName(m).c_str(), m.refId, DisplayActorName(o).c_str(), o.refId,
                    ActorDistance(m.ref, o.ref), SamePlace(m.ref, o.ref) ? 1 : 0,
                    std::fabs(m.z - o.z), combatKeep ? 1 : 0);
            }
            return EndSceneCircle(DisplayActorName(m) + " left the shared place or floor");
        }
    }
}

void SceneCircleTick() {
    const std::uint64_t now = NowMs();
    FreeCombatLocomotion();  // peaceful MeetingGroup → attack: unrestrain before combat AI is stuck
    CheckSceneCircle(now);
}

std::vector<std::vector<ActorInfo>> CollectCandidateGroups(std::uint64_t now) {
    const bool combatNearby = AnyNearbyCombat();
    std::vector<ActorInfo> candidates;
    for (const ActorInfo& a : NearbyActors(kOverhearUnits, 96)) {
        if (!CanConverse(a) || a.refId == g_targetRef) continue;
        // Idle: resting actors in earshot may overhear again. Combat: honor rest fully so the same
        // three raiders do not thrash new_scene pair swaps every few seconds.
        if (RestingAfterScene(a.refId, now)) {
            if (combatNearby || a.distance > kEarshotUnits) continue;
        }
        candidates.push_back(a);
    }
    std::vector<std::vector<ActorInfo>> groups;
    if (candidates.size() < 2) return groups;

    std::set<std::uint32_t> used;
    // Sticky preference: keep offering the last overheard pair while the stick window is live.
    if (g_listenMode && now < g_stickyListenUntil && g_stickyListenCast.size() >= 2) {
        std::vector<ActorInfo> stickyValid;
        for (std::uint32_t id : g_stickyListenCast) {
            for (const ActorInfo& cur : candidates) {
                if (cur.refId == id && used.insert(cur.refId).second) {
                    stickyValid.push_back(cur);
                    break;
                }
            }
        }
        bool stickyCircle = stickyValid.size() >= 2;
        for (size_t i = 0; i < stickyValid.size() && stickyCircle; ++i)
            for (size_t k = i + 1; k < stickyValid.size() && stickyCircle; ++k)
                stickyCircle = Together(stickyValid[i], stickyValid[k]) ||
                               (combatNearby && SamePlace(stickyValid[i].ref, stickyValid[k].ref) &&
                                ActorDistance(stickyValid[i].ref, stickyValid[k].ref) <= kCircleUnits + 120.0f);
        if (stickyCircle) groups.push_back(std::move(stickyValid));
        else used.clear();
    }
    if (g_listenMode && g_sceneGroup.size() >= 2) {
        std::vector<ActorInfo> activeValid;
        for (const ActorInfo& prev : g_sceneGroup) {
            for (const ActorInfo& cur : candidates) {
                if (cur.refId == prev.refId && used.insert(cur.refId).second) {
                    activeValid.push_back(cur);
                    break;
                }
            }
        }
        // The last cast is offered again only while it is still a circle (it used to be kept while each of them was
        // within 1400 units of the player, so two people who had walked to opposite ends of a room kept "talking").
        bool stillACircle = activeValid.size() >= 2;
        for (size_t i = 0; i < activeValid.size() && stillACircle; ++i)
            for (size_t k = i + 1; k < activeValid.size() && stillACircle; ++k)
                stillACircle = Together(activeValid[i], activeValid[k]);
        if (stillACircle) groups.push_back(std::move(activeValid));
        else used.clear();
    }

    struct ClusterItem {
        std::vector<ActorInfo> actors;
        float minPlayerDist = 0.0f;
    };
    std::vector<ClusterItem> clusters;
    const float kPairDist = kCircleUnits;

    for (const ActorInfo& anchor : candidates) {
        if (used.count(anchor.refId)) continue;
        struct Neighbor {
            const ActorInfo* actor = nullptr;
            float pairDist = 0.0f;
        };
        std::vector<Neighbor> neighbors;
        for (const ActorInfo& other : candidates) {
            if (other.refId == anchor.refId || used.count(other.refId)) continue;
            float d = ActorDistance(anchor.ref, other.ref);
            // No line-of-sight raycasts from the plugin: a raycast from the main-loop hook is the suspected cause of
            // the first live-test crash (terrain read at 0x004CAE0F, 2026-11-24). Pair by distance instead.
            if (d <= kPairDist && Together(anchor, other)) {
                neighbors.push_back({&other, d});
            }
        }
        if (neighbors.empty()) continue;
        std::sort(neighbors.begin(), neighbors.end(), [](const Neighbor& x, const Neighbor& y) { return x.pairDist < y.pairDist; });
        ClusterItem cl;
        cl.actors.push_back(anchor);
        cl.minPlayerDist = anchor.distance;
        used.insert(anchor.refId);
        for (const Neighbor& nb : neighbors) {
            // Every member stays inside the same circle-distance, same-place, same-floor band.
            bool together = true;
            for (size_t k = 1; k < cl.actors.size() && together; ++k) {
                float apart = kPairDist + 1.0f;
                try {
                    apart = ActorDistance(cl.actors[k].ref, nb.actor->ref);
                } catch (...) {
                }
                together = apart <= kPairDist && Together(cl.actors[k], *nb.actor);
            }
            if (!together) continue;
            used.insert(nb.actor->refId);
            cl.minPlayerDist = (std::min)(cl.minPlayerDist, nb.actor->distance);
            cl.actors.push_back(*nb.actor);
        }
        clusters.push_back(std::move(cl));
    }

    std::sort(clusters.begin(), clusters.end(),
              [](const ClusterItem& a, const ClusterItem& b) { return a.minPlayerDist < b.minPlayerDist; });
    for (ClusterItem& cl : clusters) {
        groups.push_back(std::move(cl.actors));
    }
    return groups;
}


std::string CandidateGroupsJson(const std::vector<std::vector<ActorInfo>>& groups) {
    std::string out = "[";
    bool first = true;
    for (const auto& g : groups) {
        if (g.size() < 2) continue;
        if (!first) out += ",";
        first = false;
        out += ParticipantsJson(g);
    }
    return out + "]";
}

bool NearbyPairBlocksBarks() {
    constexpr float kBarkGroupDistance = kCircleUnits;
    const auto nearby = NearbyActors(kOverhearUnits + kBarkGroupDistance);
    for (const ActorInfo& a : nearby) {
        if (!a.ref || a.dead || a.creature || a.distance > kOverhearUnits) continue;
        for (const ActorInfo& b : nearby) {
            if (!b.ref || b.refId == a.refId || b.dead || b.creature || !SamePlace(a.ref, b.ref)) continue;
            if (ActorDistance(a.ref, b.ref) > kBarkGroupDistance) continue;
            float ax, ay, az, bx, by, bz;
            if (!RefPosition(a.ref, ax, ay, az) || !RefPosition(b.ref, bx, by, bz)) continue;
            const float floorSlack = (std::max)(FloorSlack(a), FloorSlack(b));
            if (std::fabs(az - bz) <= floorSlack) return true;
        }
    }
    return false;
}

bool HasSingleNearbyBarkCandidate() {
    // Solo bark when the nearest speakable is close and no second speakable is also in the player's
    // earshot. Requiring exactly one speakable in the entire bark radius blocked eyebots outdoors
    // whenever any distant settler was still loaded nearby. SamePlace is preferred; earshot still
    // counts when parentCell is flaky (robots), matching TryAmbientBark.
    TESObjectREFR* player = Player();
    if (!player) return false;
    const ActorInfo* nearest = nullptr;
    std::size_t closeCount = 0;
    for (const ActorInfo& a : NearbyActors(kBarkUnits, 64)) {
        if (!a.ref || a.ref == player || a.dead || a.distance > kBarkUnits || !CanActorSpeak(a)) continue;
        if (!SamePlace(a.ref, player) && a.distance > kEarshotUnits) continue;
        if (!nearest || a.distance < nearest->distance) nearest = &a;
        if (a.distance <= kEarshotUnits) ++closeCount;
    }
    return nearest && nearest->distance <= kBarkUnits && closeCount <= 1;
}


// One NPC stays where they are, so the engine can route the other to a fixed point on the navmesh.
constexpr std::uint64_t kWalkTimeout = 60000;
constexpr std::uint64_t kPackageStartTimeout = 10000;

const char* MeetingAvailability(const ActorInfo& a) {
    if (!a.ref || !a.refId || a.dead) return "actor unavailable";
    if (a.creature) return "not a human NPC";
    if (Sleeping(a.ref)) return "asleep";
    if (a.refId == g_targetRef) return "talking to the player";
    return nullptr;
}

const char* WalkerBlock(const ActorInfo& a) {
    if (Restrained(a.ref)) return "restrained";
    if (g_releaseTravel.count(a.refId)) return "previous travel cleanup pending";
    return nullptr;
}

bool GroupHeard(const std::vector<ActorInfo>& group);

// In-place starts only inside the arrival range, and indoors only with a line of sight. Anyone farther, or behind
// a wall, walks over first. Combatants keep the wide rule: they cannot walk over.
bool MeetingReady(const ActorInfo& a, const ActorInfo& b) {
    if (!Together(a, b)) return false;
    if (InCombat(a.ref) || InCombat(b.ref)) return true;
    return ActorDistance(a.ref, b.ref) <= kArrivalRange;
}

bool MeetingGroupReady(const std::vector<ActorInfo>& group) {
    if (group.size() < 2) return false;
    for (std::size_t i = 0; i < group.size(); ++i)
        for (std::size_t j = i + 1; j < group.size(); ++j)
            if (!MeetingReady(group[i], group[j])) return false;
    return true;
}

bool StartConversationWalk(Pending kind, std::uint64_t now) {
    const auto nearby = LoadedActors();
    struct Candidate {
        const ActorInfo* actor;
        const char* unavailable;
        const char* walkBlocked;
        Hearing hearing;
        bool resting;
    };
    std::vector<Candidate> candidates;
    for (const ActorInfo& actor : nearby) {
        if (actor.creature || actor.dead || !actor.ref) continue;
        const char* unavailable = MeetingAvailability(actor);
        candidates.push_back({&actor, unavailable, unavailable ? unavailable : WalkerBlock(actor),
                              PlayerHears(actor.ref, kOverhearUnits), RestingAfterScene(actor.refId, now)});
    }

    // Already standing together (including combat): start in place. Do not require a Travel walker —
    // combatants cannot walk, and the live Springvale log rejected every pair as "walker=in combat".
    {
        const ActorInfo* readyA = nullptr;
        const ActorInfo* readyB = nullptr;
        float bestReady = 1.0e9f;
        const bool combatNearby = AnyNearbyCombat();
        const bool stickyLive = now < g_stickyListenUntil && g_stickyListenCast.size() >= 2;
        for (const Candidate& aCand : candidates) {
            if (aCand.unavailable || aCand.hearing != Hearing::Heard) continue;
            // Combat thrash fix: never reuse resting cast members while a fight is live.
            if (aCand.resting && combatNearby) continue;
            for (const Candidate& bCand : candidates) {
                if (bCand.unavailable || bCand.actor->refId == aCand.actor->refId) continue;
                if (bCand.hearing != Hearing::Heard) continue;
                if (aCand.resting || bCand.resting) continue;
                if (!MeetingReady(*aCand.actor, *bCand.actor)) continue;
                float score = ActorDistance(aCand.actor->ref, bCand.actor->ref) +
                              (std::min)(aCand.actor->distance, bCand.actor->distance);
                // Prefer the sticky overheard pair so Lois↔Tessa↔Travis do not rotate every new_scene.
                if (stickyLive) {
                    const bool aSticky =
                        std::find(g_stickyListenCast.begin(), g_stickyListenCast.end(), aCand.actor->refId) !=
                        g_stickyListenCast.end();
                    const bool bSticky =
                        std::find(g_stickyListenCast.begin(), g_stickyListenCast.end(), bCand.actor->refId) !=
                        g_stickyListenCast.end();
                    if (aSticky && bSticky) score -= 5000.0f;
                    else if (aSticky || bSticky) score -= 500.0f;
                }
                if (score >= bestReady) continue;
                bestReady = score;
                readyA = aCand.actor;
                readyB = bCand.actor;
            }
        }
        if (readyA && readyB) {
            // The size is rolled here. The director used to see one pair because only people within
            // 170 of that one anchor were kept, and anyone else in the room cancelled the start.
            struct Near { const ActorInfo* actor; float dist; };
            std::vector<Near> room{{readyA, 0.0f}, {readyB, ActorDistance(readyA->ref, readyB->ref)}};
            bool grew = true;
            while (grew) {
                grew = false;
                for (const Candidate& cand : candidates) {
                    if (!cand.actor->ref || cand.unavailable || cand.resting || cand.hearing != Hearing::Heard) continue;
                    bool already = false;
                    for (const Near& m : room) if (m.actor->refId == cand.actor->refId) already = true;
                    if (already) continue;
                    for (const Near& m : room) {
                        if (!Together(*m.actor, *cand.actor)) continue;
                        room.push_back({cand.actor, ActorDistance(readyA->ref, cand.actor->ref)});
                        grew = true;
                        break;
                    }
                }
            }
            if (room.size() > 2)
                std::sort(room.begin() + 2, room.end(), [](const Near& a, const Near& b) { return a.dist < b.dist; });
            const int cap = static_cast<int>((std::min)(room.size(), static_cast<std::size_t>(5)));
            int want = 2;
            if (cap >= 3 && Rand(0, 3) != 0) want = Rand(3, cap);
            std::vector<ActorInfo> cast;
            for (int i = 0; i < want; ++i) cast.push_back(*room[static_cast<std::size_t>(i)].actor);
            Log("Gather: in-place start %d of %u around %s", want, static_cast<unsigned>(room.size()), readyA->name.c_str());
            if (kind == Pending::Radiant) {
                if (!BeginRadiant(cast, false)) return false;
            } else {
                g_sceneGroup = cast;
                g_sceneHeard.clear();
                g_sceneRound = 0;
                if (DispatchWorld(kind, BasePayload("listen_to_conversation") +
                                        ",\"participants\":" + ParticipantsJson(cast) +
                                        ",\"candidate_groups\":" + CandidateGroupsJson({cast}) +
                                        ",\"scene_round\":0,\"is_continue\":false,\"previous_participants\":[]," +
                                        "\"in_combat\":" + (GroupOrPlayerInCombat(cast) ? "true" : "false") +
                                        ",\"player_data\":" + PlayerDataJson() + ",\"nearby_entities\":" +
                                        HeardNearbyJson(kOverhearUnits) + ",\"quick_start\":true,\"forced_cast\":true}")) {
                    BindSceneCircle(g_sceneRequest, cast);
                    ++g_sceneRound;
                } else {
                    g_sceneGroup.clear();
                    ShowGroupError("Conversation failed: dialogue is busy", false);
                    return false;
                }
            }
            return true;
        }
    }

    const ActorInfo* bestAnchor = nullptr;
    const ActorInfo* bestWalker = nullptr;
    std::vector<std::pair<const ActorInfo*, const ActorInfo*>> eligible;
    const ActorInfo* lastFailedAnchor = nullptr;
    const ActorInfo* lastFailedWalker = nullptr;
    float lastFailedScore = 1.0e9f;
    const char* closestPairBlock = nullptr;
    const ActorInfo* closestRejectedWalker = nullptr;
    float rejectedScore = 1.0e9f;
    bool waitingForCooldown = false;
    for (const Candidate& anchorCandidate : candidates) {
        const ActorInfo& anchor = *anchorCandidate.actor;
        if (anchorCandidate.unavailable) continue;
        for (const Candidate& walkerCandidate : candidates) {
            const ActorInfo& walker = *walkerCandidate.actor;
            if (walker.refId == anchor.refId) continue;
            const float apart = ActorDistance(anchor.ref, walker.ref);
            if (apart > kCircleUnits) continue;
            // Player is HIDDEN behind cover: still only gather people they can overhear.
            if (anchorCandidate.hearing != Hearing::Heard && walkerCandidate.hearing != Hearing::Heard) continue;
            const float score = apart + (UsingFurniture(anchor.ref) ? 0.0f : 100.0f);
            const bool wasLastFailedPair = GatherPairKey(anchor.refId, walker.refId) == g_lastFailedGatherPair;
            const char* block = walkerCandidate.walkBlocked;
            if (!SamePlace(anchor.ref, walker.ref)) block = "in a different cell or worldspace";
            else if (!SameFloor(anchor, walker)) block = "on a different floor";
            else if (!block && (anchorCandidate.resting || walkerCandidate.resting)) {
                waitingForCooldown = true;
                continue;
            }
            if (block) {
                if (score < rejectedScore) {
                    rejectedScore = score;
                    closestPairBlock = block;
                    closestRejectedWalker = &walker;
                }
                continue;
            }
            if (wasLastFailedPair) {
                if (score < lastFailedScore) {
                    lastFailedScore = score;
                    lastFailedAnchor = &anchor;
                    lastFailedWalker = &walker;
                }
                continue;
            }
            eligible.push_back({&anchor, &walker});
        }
    }
    if (!eligible.empty()) {
        const auto& pick = eligible[std::uniform_int_distribution<std::size_t>(0, eligible.size() - 1)(g_rng)];
        bestAnchor = pick.first;
        bestWalker = pick.second;
    }
    // Prefer a different pair after a failed approach, but retry the failed pair if it is the only option.
    if (!bestWalker && lastFailedWalker) {
        bestAnchor = lastFailedAnchor;
        bestWalker = lastFailedWalker;
    }
    if (!bestWalker) {
        if (waitingForCooldown) {
            g_groupErrorUntil = 0;
            g_nextSceneAt = now + 400;
            return true;
        }
        if (candidates.size() < 2) return false;
        std::string reason = "no available pair";
        if (closestRejectedWalker) {
            reason = DisplayActorName(*closestRejectedWalker) + ": " + closestPairBlock;
        } else {
            for (const Candidate& candidate : candidates)
                if (candidate.unavailable) {
                    reason = DisplayActorName(*candidate.actor) + ": " + candidate.unavailable;
                    break;
                }
        }
        const std::string message = "Conversation failed: " + reason;
        if (message != g_groupError || now >= g_groupErrorUntil + 6000) {
            unsigned shown = 0;
            for (const Candidate& candidate : candidates) {
                if (++shown > 8) break;
                const ActorInfo& actor = *candidate.actor;
                Log("Gather rejected: %s (%08X), %.0f from player, hearing=%s, anchor=%s, walker=%s",
                    actor.name.c_str(), actor.refId, actor.distance, HearingText(candidate.hearing),
                    candidate.unavailable ? candidate.unavailable : "available",
                    candidate.walkBlocked ? candidate.walkBlocked : "available");
            }
        }
        ShowGroupError(message, false);  // listen/radiant: log only — leave HIDDEN alone
        return false;
    }
    const ActorInfo& anchor = *bestAnchor;
    const ActorInfo& walker = *bestWalker;
    std::uint32_t markerId = 0;
    TESObjectREFR* marker = ConversationTravelMarker(&markerId);
    if (!PlaceConversationTravelMarker(marker, anchor.ref)) {
        NoteGatherFailed(anchor.refId, walker.refId);
        const char* error = marker ? "Conversation failed: could not place the hidden meeting marker"
                                   : "Conversation failed: the hidden meeting marker is missing";
        if (g_groupError != error || now >= g_groupErrorUntil) {
            Log("Gather marker placement failed: marker=%08X anchor=%08X walker=%08X same_place=%d distance=%.0f",
                markerId, anchor.refId, walker.refId, SamePlace(marker, anchor.ref) ? 1 : 0,
                ActorDistance(marker, anchor.ref));
        }
        ShowGroupError(error);  // short HUD label; marker is a real install problem
        return true;
    }
    g_lastFailedGatherPair = 0;
    g_groupErrorUntil = 0;
    g_gather.active = true;
    g_gather.anchor = anchor.refId;
    std::vector<const ActorInfo*> extras;
    std::vector<std::uint32_t> already;
    for (const Candidate& cand : candidates) {
        if (!cand.actor->ref || cand.unavailable) continue;
        if (cand.actor->refId == anchor.refId || cand.actor->refId == walker.refId) continue;
        if (!SamePlace(anchor.ref, cand.actor->ref) || !SameFloor(anchor, *cand.actor)) continue;
        if (ActorDistance(anchor.ref, cand.actor->ref) > kCircleUnits) continue;
        if (MeetingReady(anchor, *cand.actor)) {
            already.push_back(cand.actor->refId);
            continue;
        }
        if (cand.walkBlocked || cand.resting) continue;
        extras.push_back(cand.actor);
    }
    std::shuffle(extras.begin(), extras.end(), g_rng);
    std::shuffle(already.begin(), already.end(), g_rng);
    g_gather.walkers.push_back(GatherWalker{walker.refId, 0, false});
    for (const ActorInfo* extra : extras) {
        if (g_gather.walkers.size() >= 4) break;
        g_gather.walkers.push_back(GatherWalker{extra->refId, 0, false});
    }
    for (std::uint32_t id : already) {
        if (g_gather.waiting.size() >= 4) break;
        g_gather.waiting.push_back(id);
    }
    std::shuffle(g_gather.walkers.begin(), g_gather.walkers.end(), g_rng);
    g_gather.kind = kind;
    g_gather.startedAt = now;
    g_gather.lastTick = now;
    g_gather.nextCheck = now + 250;
    g_gather.nextTraceAt = now;
    HoldMember(anchor);
    g_gather.anchorHeld = HeldByUs(anchor.refId);
    Log("Gather: %s (%08X) will walk to %s (%08X), %.0f units apart (marker=%08X, arrival range %.0f)",
        walker.name.c_str(), walker.refId, anchor.name.c_str(), anchor.refId,
        ActorDistance(anchor.ref, walker.ref), markerId, kArrivalRange);
    return true;
}

void FailConversationWalk(const char* reason) {
    const std::uint32_t walker = g_gather.walkers.empty() ? 0 : g_gather.walkers.front().id;
    Log("Gather failed: anchor=%08X walkers=%u first=%08X: %s",
        g_gather.anchor, static_cast<unsigned>(g_gather.walkers.size()), walker, reason);
    NoteGatherFailed(g_gather.anchor, walker);
    ReleaseGather();
    ShowGroupError(std::string("Walk failed: ") + reason);
}

void TickGather(std::uint64_t now) {
    // Menus and frame stalls freeze the world, not the clock: move the walk timer past that time so a walker
    // is never timed out while the game was paused (2026-12-13).
    if (IsMenuMode()) {
        if (g_gather.lastTick && now > g_gather.lastTick) g_gather.startedAt += now - g_gather.lastTick;
        g_gather.lastTick = now;
        return;
    }
    if (g_gather.lastTick && now > g_gather.lastTick + 750) {
        const std::uint64_t paused = now - g_gather.lastTick - 250;
        g_gather.startedAt += paused;
        Log("Scene walk: game paused %llu ms; walk timer moved past it", static_cast<unsigned long long>(paused));
    }
    g_gather.lastTick = now;
    if (now < g_gather.nextCheck) return;
    g_gather.nextCheck = now + 250;
    ActorInfo anchor;
    if (!FindActor(g_gather.anchor, anchor) || !anchor.ref || anchor.dead) {
        FailConversationWalk("the anchor became unavailable");
        return;
    }
    if (Sleeping(anchor.ref)) return;
    const std::uint64_t elapsed = now - g_gather.startedAt;
    for (auto it = g_gather.walkers.begin(); it != g_gather.walkers.end();) {
        ActorInfo walker;
        if (!FindActor(it->id, walker) || !walker.ref || walker.dead || Sleeping(walker.ref) ||
            !SamePlace(anchor.ref, walker.ref)) {
            if (it->issued) StopConversationTravel(it->id);
            it = g_gather.walkers.erase(it);
        } else {
            ++it;
        }
    }
    if (g_gather.walkers.empty() && g_gather.waiting.empty()) {
        FailConversationWalk("one of the NPCs became unavailable");
        return;
    }
    if (now >= g_gather.nextTraceAt && !g_gather.walkers.empty()) {
        ActorInfo walker;
        FindActor(g_gather.walkers.front().id, walker);
        Log("Gather trace: %u walkers, first=%s apart=%.0f anchor=%s",
            static_cast<unsigned>(g_gather.walkers.size()), walker.name.c_str(),
            walker.ref ? ActorDistance(anchor.ref, walker.ref) : -1.0f, anchor.name.c_str());
        g_gather.nextTraceAt = now + 1000;
    }
    bool allHere = true;
    for (const GatherWalker& order : g_gather.walkers) {
        ActorInfo walker;
        if (!FindActor(order.id, walker) || !MeetingReady(anchor, walker)) allHere = false;
    }
    if (allHere || elapsed >= kWalkTimeout) {
        std::vector<ActorInfo> cast{anchor};
        for (std::uint32_t id : g_gather.waiting) {
            ActorInfo who;
            if (cast.size() < 5 && FindActor(id, who) && who.ref && !who.dead && MeetingReady(anchor, who))
                cast.push_back(who);
        }
        for (const GatherWalker& order : g_gather.walkers) {
            ActorInfo who;
            if (cast.size() < 5 && FindActor(order.id, who) && who.ref && MeetingReady(anchor, who))
                cast.push_back(who);
        }
        if (cast.size() < 2) {
            FailConversationWalk("the Travel package did not bring the NPCs inside the 170-unit arrival range");
            return;
        }
        Log("Gather: %u people reached %s", static_cast<unsigned>(cast.size() - 1), anchor.name.c_str());
        const Pending kind = g_gather.kind;
        ReleaseGather(false);
        if (kind == Pending::Radiant) {
            if (!BeginRadiant(cast, false)) ReleaseHeldActors();
        } else {
            g_sceneGroup = cast;
            g_sceneHeard.clear();
            g_sceneRound = 0;
            if (DispatchWorld(kind, BasePayload("listen_to_conversation") +
                                    ",\"participants\":" + ParticipantsJson(cast) +
                                    ",\"candidate_groups\":" + CandidateGroupsJson({cast}) +
                                    ",\"scene_round\":0,\"is_continue\":false,\"previous_participants\":[]," +
                                    "\"in_combat\":" + (GroupOrPlayerInCombat(cast) ? "true" : "false") +
                                    ",\"player_data\":" + PlayerDataJson() + ",\"nearby_entities\":" +
                                    HeardNearbyJson(kOverhearUnits) + ",\"quick_start\":true,\"forced_cast\":true}")) {
                BindSceneCircle(g_sceneRequest, cast);
                ++g_sceneRound;
            } else {
                g_sceneGroup.clear();
                ReleaseHeldActors();
                ShowGroupError("Conversation failed: dialogue is busy");
            }
        }
        return;
    }
    if (elapsed >= kWalkTimeout) {
        FailConversationWalk("the Travel package did not bring the NPCs inside the 170-unit arrival range");
        return;
    }
    bool packagePending = false;
    for (const GatherWalker& order : g_gather.walkers) if (!order.issued) packagePending = true;
    if (packagePending) {
        std::uint32_t markerId = 0;
        TESObjectREFR* marker = ConversationTravelMarker(&markerId);
        const bool markerSamePlace = marker && SamePlace(marker, anchor.ref);
        const float markerDistance = marker ? ActorDistance(marker, anchor.ref) : 999999.0f;
        if (!marker || !markerSamePlace || markerDistance > 32.0f) {
            if (elapsed >= 2000) {
                float markerX = 0.0f, markerY = 0.0f, markerZ = 0.0f;
                float anchorX = 0.0f, anchorY = 0.0f, anchorZ = 0.0f;
                const bool markerPositionValid = RefPosition(marker, markerX, markerY, markerZ);
                const bool anchorPositionValid = RefPosition(anchor.ref, anchorX, anchorY, anchorZ);
                Log("Gather marker rejected: marker=%08X pos_valid=%d pos=%.0f,%.0f,%.0f "
                    "anchor=%08X pos_valid=%d pos=%.0f,%.0f,%.0f same_place=%d distance=%.0f max=32",
                    markerId, markerPositionValid ? 1 : 0, markerX, markerY, markerZ,
                    anchor.refId, anchorPositionValid ? 1 : 0, anchorX, anchorY, anchorZ,
                    markerSamePlace ? 1 : 0, markerDistance);
                if (!marker) {
                    FailConversationWalk("the Sentient meeting marker could not be found");
                } else if (!markerSamePlace) {
                    FailConversationWalk("the meeting marker is in a different cell or worldspace");
                } else {
                    char reason[128];
                    std::snprintf(reason, sizeof(reason),
                                  "the meeting marker is %.0f units from the anchor (maximum 32)", markerDistance);
                    FailConversationWalk(reason);
                }
            }
            return;
        }
        for (std::size_t i = 0; i < g_gather.walkers.size(); ++i) {
            GatherWalker& order = g_gather.walkers[i];
            if (order.issued) continue;
            ActorInfo walker;
            if (!FindActor(order.id, walker) || !walker.ref) continue;
            const std::uint32_t packageId = ConversationTravelPackageId(static_cast<int>(i));
            if (!packageId) {
                Log("Gather: no distinct travel package for %s (%08X)", walker.name.c_str(), walker.refId);
                continue;
            }
            if (!Run("AddScriptPackage " + FormIdHex(packageId), walker.ref)) {
                FailConversationWalk("AddScriptPackage could not be compiled or submitted");
                return;
            }
            order.packageId = packageId;
            order.issued = true;
            Log("Gather: Travel package %s requested for %s (%08X)",
                FormIdHex(packageId).c_str(), walker.name.c_str(), walker.refId);
        }
    } else if (elapsed >= kPackageStartTimeout) {
        for (auto it = g_gather.walkers.begin(); it != g_gather.walkers.end();) {
            ActorInfo walker;
            if (!FindActor(it->id, walker) || !walker.ref) {
                ++it;
                continue;
            }
            if (it->issued && !ConversationTravelActive(walker.ref, it->packageId) &&
                ActorDistance(anchor.ref, walker.ref) > kArrivalRange) {
                Log("Gather: travel package not current for %s (%08X); leaving them out",
                    walker.name.c_str(), walker.refId);
                StopConversationTravel(it->id);
                it = g_gather.walkers.erase(it);
            } else {
                ++it;
            }
        }
    }
}

void SendScene(Pending kind, const char* command, bool isContinue) {
    if (IsGroupScene(kind) && !g_listenWanted) return;
    const std::uint64_t now = NowMs();
    if (g_gather.active || (g_circle.request && !g_circle.ended) || now < g_nextSceneAt) return;
    std::string prev = "[";
    for (size_t i = 0; i < g_sceneGroup.size(); ++i) prev += (i ? "," : "") + JsonStr(FormIdHex(g_sceneGroup[i].baseId));
    prev += "]";
    auto candidateGroups = CollectCandidateGroups(now);
    candidateGroups.erase(std::remove_if(candidateGroups.begin(), candidateGroups.end(),
                                         [](const std::vector<ActorInfo>& g) { return !MeetingGroupReady(g); }),
                          candidateGroups.end());
    std::vector<ActorInfo> group;
    if (!candidateGroups.empty()) group = candidateGroups[0];
    else if (!isContinue && StartConversationWalk(kind, now)) return;
    else {
        const bool nearbyPair = NearbyPairBlocksBarks();
        if (kind == Pending::Listen || isContinue || nearbyPair)
            ShowGroupError(nearbyPair ? "Conversation failed: nearby NPCs could not form a group"
                                      : "Conversation failed: no group in earshot",
                           false);  // ambient — do not cover HIDDEN
        return;
    }
    g_groupErrorUntil = 0;
    g_sceneGroup = group;
    g_sceneHeard.clear();
    if (!DispatchWorld(kind, BasePayload(command) + ",\"participants\":" + ParticipantsJson(group) +
                    ",\"candidate_groups\":" + CandidateGroupsJson(candidateGroups) +
                    ",\"scene_round\":" + std::to_string(g_sceneRound) +
                    ",\"is_continue\":" + (isContinue ? "true" : "false") + ",\"previous_participants\":" + prev +
                    ",\"in_combat\":" + (GroupOrPlayerInCombat(group) ? "true" : "false") +
                    ",\"player_data\":" + PlayerDataJson() + ",\"nearby_entities\":" + HeardNearbyJson(kOverhearUnits) +
                    (isContinue ? "" : ",\"quick_start\":true") + "}"))
        return;
    BindSceneCircle(g_sceneRequest, group, candidateGroups);
    ++g_sceneRound;
    if (kind == Pending::Radiant) g_radiantRounds = 1;
}

void OnTalk() {
    ShowPrivacyOnce();
    TESObjectREFR* cross = CrosshairRef();
    ActorInfo target;
    bool hasTarget = cross && IsLivingActor(cross) && Describe(cross, target) && target.distance <= 450.0f &&
                     CanActorSpeak(target);
    if (!hasTarget) {
        TESObjectREFR* nearest = NearestActor(650.0f);
        hasTarget = nearest && Describe(nearest, target) && !target.dead && CanActorSpeak(target);
    }
    if (hasTarget && !CanConverse(target)) hasTarget = false;
    const bool joining = g_gather.active || g_radiantRounds > 0 ||
                         (g_sceneGroup.size() >= 2 && (g_pending == Pending::Radiant || g_pending == Pending::Listen));
    const char* greet = joining ? "You were in a conversation. The player just stepped in. Pause and answer them."
                                : "Greet the player.";
    if (g_targetRef) {
        if (hasTarget && target.refId != g_targetRef) {
            const bool mic = g_micMode;
            EndConversation(true);
            g_micMode = mic;
            SendDialogue(target, greet);
            if (mic) g_listenAfterReply = true;
        } else {
            EndConversation(false);
        }
    } else if (hasTarget) {
        SendDialogue(target, greet);
    }
}

void OnMic() {
    ShowPrivacyOnce();
    if (g_micMode) {
        g_micMode = false;
        g_listenAfterReply = false;
        if (g_pending == Pending::Mic) {
            IpcSend(BasePayload("cancel_microphone_listen") + "}");
            CancelActive();
            g_pending = Pending::None;
        }
        HudMessage("Mic off.", 1.5f);
        return;
    }
    // Turning the mic on never cuts anyone off. 2026-12-07: F7 while Buck was talking cancelled the overheard
    // scene and threw his second line away. A scene still being written or voiced finishes; the mic opens
    // right after it, and later scenes run alongside the open mic. Who the player talks to is settled when
    // they speak (the transcript goes to the person in front, the partner, whoever spoke last, the nearest).
    // F6 and O still cut in at once.
    if (IsSceneKind(g_pending) || (!g_targetRef && LinesPlaying())) {
        g_micMode = true;
        g_listenAfterReply = true;
        HudMessage("Mic on: listening when they finish.", 2.0f);
        return;
    }
    ActorInfo front;
    if (PersonInFront(front) && front.refId != g_targetRef) {
        Stage(g_targetRef, false);
        Stage(front.refId, true);
        if (g_targetRef != front.refId || !(front.refId)) { g_tradeRef = 0; g_requested.clear(); g_offered.clear(); }
        g_targetRef = front.refId;
        g_targetName = DisplayActorName(front);
        g_targetVoice = front.voiceTypeId;
    }
    if (!g_targetRef) {
        // Joining an overheard scene: talk to whoever spoke last, else the nearest person.
        ActorInfo a;
        bool found = (LastSpeakerRefId() && FindActor(LastSpeakerRefId(), a) && !a.dead && a.distance <= 900.0f);
        if (!found) {
            TESObjectREFR* nearest = NearestActor(650.0f);
            found = nearest && Describe(nearest, a);
        }
        if (found) {
            Stage(a.refId, true);
            if (g_targetRef != a.refId || !(a.refId)) { g_tradeRef = 0; g_requested.clear(); g_offered.clear(); }
            g_targetRef = a.refId;
            g_targetName = DisplayActorName(a);
            g_targetVoice = a.voiceTypeId;
        }
    }
    g_micMode = true;
    if (g_pending == Pending::None && !LinesPlaying()) {
        StartMicListen();
    } else {
        g_listenAfterReply = true;
        HudMessage("Mic on: listening when they finish.", 2.0f);
    }
}

void OnListen() {
    ShowPrivacyOnce();
    if (g_listenWanted) {
        g_listenWanted = false;
        g_listenMode = false;
        g_groupErrorUntil = 0;
        if (g_gather.active) ReleaseGather();
        if (g_circle.request) EndSceneCircle("Listen disabled");
        ReleaseHeldActors();
        g_radiantRounds = 0;
        if (IsGroupScene(g_pending)) {
            CancelActive();
            g_pending = Pending::None;
        }
        if (g_sideId && IsGroupScene(g_sideKind)) AbandonWorldTalk("Listen-in turned off");
        ResetSceneCircle();
        g_stickyListenCast.clear();
        g_stickyListenUntil = 0;
        g_stickyListenCombat = false;
        g_streamedSentences = false;
        g_sceneGroup.clear();
        g_sceneRound = 0;
        // The persistent corner indicator already shows this state. Do not use QueueUIMessage here:
        // Fallout's top-center HIDDEN/DETECTED text occupies the same band and the two labels overlap.
        return;
    }
    if (g_targetRef || IsPlayerTurn(g_pending)) { g_listenWanted = true; return; }
    // The persistent corner indicator already shows this state; keep the vanilla stealth/status band clear.
    g_listenWanted = true;
    g_listenMode = true;
    g_sceneRound = 0;
    g_sceneGroup.clear();
    SendScene(Pending::Listen, "listen_to_conversation", false);
}

// O: speak to NPCs (Morrowind parity). The player's character says one line written from their race,
// class, memories and what just happened; a nearby NPC who heard it may answer and becomes the partner.
// With nobody around it is a line said aloud. The daemon's player_speak handler writes both lines.
void OnPlayerSpeak() {
    ShowPrivacyOnce();
    if (g_pending == Pending::Dialogue || g_pending == Pending::PlayerSpeak || g_pending == Pending::Describe) return;
    if (g_pending == Pending::Mic) {
        IpcSend(BasePayload("cancel_microphone_listen") + "}");
        if (g_micMode) g_listenAfterReply = true;
    }
    // The line is said TO one exact person, chosen as the open mic chooses: the person in front (crosshair,
    // or clearly closer than the partner), else the partner. Sent by ref, because a base id is shared (all
    // four believers in the Children of Atom house are one "Child of Atom" record).
    ActorInfo partner;
    const bool aimed = PersonInFront(partner) || CurrentTarget(partner);
    const std::string partnerId = aimed ? FormIdHex(partner.baseId) : std::string();
    const std::string targetRef = aimed ? FormIdHex(partner.refId) : std::string();
    std::vector<std::pair<std::uint32_t, std::uint32_t>> autoCast;
    auto offer = [&](const ActorInfo& a) {
        if (autoCast.size() >= 2 || !a.baseId || !CanConverse(a) || a.distance > 1500.0f ||
                PlayerHears(a.ref, 1500.0f) != Hearing::Heard) return;
        if (a.distance > 1000.0f && (!aimed || a.refId != partner.refId)) return;
        for (const auto& item : autoCast) if (item.first == a.refId) return;
        autoCast.emplace_back(a.refId, a.baseId);
    };
    const auto nearby = NearbyActors(1500.0f, 24);
    if (aimed) for (const ActorInfo& a : nearby) if (a.refId == partner.refId) offer(a);
    for (const ActorInfo& a : nearby) offer(a);
    std::string autoCapability;
    if (autoCast.size() == 2) {
        autoCapability = ",\"auto_talk_turns\":6,\"auto_talk_actor_ids\":[" +
            JsonStr(FormIdHex(autoCast[0].first)) + "," + JsonStr(FormIdHex(autoCast[1].first)) + "]";
    } else autoCast.clear();
    Begin(Pending::PlayerSpeak, BasePayload("player_speak") + ",\"mode\":\"player_speak\",\"prompt\":\"__AUTO_SPEAK__\",\"npc\":" +
                                    JsonStr(PlayerName()) + ",\"npc_id\":\"player\",\"entity_type\":\"Player\",\"partner_id\":" +
                                    JsonStr(partnerId) + ",\"target_ref_id\":" + JsonStr(targetRef) +
                                    ",\"player_data\":" + PlayerDataJson() +
                                    ",\"nearby_entities\":" + NearbyJson(1500.0f) + autoCapability + "}");
    g_autoTalkCast = std::move(autoCast);
    HudMessage(PlayerName() + " is thinking...", 1.5f);
}

void OnDescribe() {
    Begin(Pending::Describe, BasePayload("dialogue") + ",\"prompt\":\"Describe what you observe in the immediate vicinity.\",\"npc\":\"Narrator\"," +
                                 "\"npc_id\":\"Narrator\",\"entity_type\":\"NPC\",\"intelligence\":\"50\",\"system_prompt\":\"\",\"player_data\":" +
                                 PlayerDataJson() + ",\"nearby_entities\":" + NearbyJson(1500.0f) + "}");
    HudMessage("Observing scene... (logged to Sentient journal)", 1.5f);
    try {
        std::ofstream journal(GameRoot() + "Data\\FOSE\\Plugins\\Sentient\\journal.jsonl", std::ios::app);
        if (journal) {
            journal << "{\"cell\":" << JsonStr(CellName()) << ",\"time\":" << JsonStr(GameTimeText())
                    << ",\"weather\":" << JsonStr(WeatherText()) << "}\n";
        }
    } catch (...) {
    }
}

std::string ItemNames(const std::vector<Item>& items) {
    std::string out;
    for (const Item& it : items) out += (out.empty() ? "" : ", ") + std::to_string(it.count) + " " + it.id;
    return out;
}

void OnAcceptOrDecline(bool accept) {
    const bool requested = !g_requested.empty();
    const std::vector<Item> list = requested ? g_requested : g_offered;
    if (list.empty()) return;
    const std::uint32_t proposalActor = g_tradeRef;
    // Consume the pending proposal once even when it has become stale.
    g_tradeRef = 0;
    g_requested.clear();
    g_offered.clear();
    ActorInfo target;
    if (!proposalActor || !CurrentTarget(target) || target.refId != proposalActor || !target.ref || !Player()) {
        Log("Item exchange rejected: missing or changed proposal actor");
        HudMessage("Exchange expired: conversation target changed.", 2.5f);
        return;
    }
    const std::string names = ItemNames(list);
    auto reject = [](const char* why) {
        Log("Item exchange rejected or incomplete: %s", why);
        HudMessage(std::string("Exchange not confirmed: ") + why, 3.0f);
    };
    if (accept) {
        TESObjectREFR* source = requested ? Player() : target.ref;
        auto stock = [](TESObjectREFR* actor) {
            std::map<std::uint32_t, std::int64_t> counts;
            for (const InvItem& row : ActorItems(actor))
                if (row.formId && row.count > 0) counts[row.formId] += row.count;
            return counts;
        };
        auto available = stock(source);
        std::map<std::uint32_t, std::int64_t> totals;
        for (const Item& it : list) {
            const std::string fid = LookupItemFormId(it.id);
            if (fid.empty() || it.count <= 0 || it.count > 10000) {
                reject("invalid item or quantity");
                return;
            }
            const std::uint32_t form = static_cast<std::uint32_t>(std::strtoul(fid.c_str(), nullptr, 16));
            if (!form || (totals[form] += it.count) > 10000 || totals[form] > available[form]) {
                reject("source stock unavailable");
                return;
            }
        }
        // Read-only preflight passed. The current bridge has only two unrelated
        // console mutations; neither atomic movement nor verified compensation
        // is supported. Fail closed rather than mint or lose inventory.
        reject("atomic native item transfer not yet verified");
        return;
    }
    HudMessage(std::string(accept ? (requested ? "Handed over " : "Accepted ") : (requested ? "Refused to give " : "Declined ")) + names, 2.5f);
    std::string prompt = accept ? (requested ? "The player handed over " + names + " to you." : "The player accepted " + names + " from you.")
                                : (requested ? "The player refused to give you " + names + "." : "The player declined " + names + " offered by you.");
    SendDialogue(target, prompt);
}

// The player joins the speaker's faction at rank 0, or gains one rank in it.
// The AI names the faction by its hex ID or its name, as sent in the snapshot's faction lists.
void JoinOrPromote(bool promote, const std::string& key, std::uint32_t actorRef) {
    if (key.empty()) return;
    std::string name;
    int npcRank = -1;
    std::uint32_t facId = 0;
    for (const ActorInfo& a : NearbyActors(2200.0f, 48)) {
        if (a.refId == actorRef) {
            facId = FindFaction(a.ref, key, name, npcRank);
            break;
        }
    }
    std::string playerFacName;
    int playerRank = -1;
    std::uint32_t playerFac = FindFaction(Player(), facId ? FormIdHex(facId) : key, playerFacName, playerRank);
    if (!facId) {
        facId = playerFac;
        name = playerFacName;
    }
    if (!facId) {
        Log("Faction action ignored: '%s' is not a faction of the speaker or the player", key.c_str());
        return;
    }
    std::string fid = FormIdHex(facId);
    if (!promote) {
        if (playerRank < 0) Run("player.AddToFaction " + fid + " 0");
        HudMessage("Joined faction: " + name, 3.0f);
    } else {
        if (playerRank < 0) Run("player.AddToFaction " + fid + " 1");
        else Run("player.ModFactionRank " + fid + " 1");
        HudMessage("Promoted in " + name + "!", 3.0f);
    }
}

void ApplyActions(const JsonValue& actions, std::uint32_t actorRef) {
    if (!actorRef) return;
    std::string r = Ref(actorRef);
    for (const JsonValue& a : actions.items) {
        std::string kind = a["action"].Str();
        int value = static_cast<int>(a["value"].Num());
        if (kind == "negotiated_truce") {
            ActorInfo who;
            if (value < 0 || value > 999 || Lower(a["ref"].Str()) != Lower(FormIdHex(actorRef)) ||
                !FindActor(actorRef, who) || !CanParleyWith(who)) continue;
            const int funds = MoneyInHand();
            if (value > funds) {
                HudMessage("You do not have the offered money.", 3.0f);
                continue;
            }
            Stage(actorRef, false);
            Run(r + "StopCombat");
            if (InCombat(who.ref)) continue;
            if (value > 0) {
                Run("player.RemoveItem 0000000F " + std::to_string(value));
                if (funds - MoneyInHand() == value) Run(r + "AddItem 0000000F " + std::to_string(value));
            }
            HudMessage("Your opponent stopped fighting.", 3.0f);
            continue;
        }
        if (kind == "disposition") Run(r + "ModDisposition 00000014 " + std::to_string(value));
        else if (kind == "crime") Run("RewardKarma " + std::to_string(-std::abs(value)));
        else if (kind == "ai_combat") { Stage(actorRef, false); Run(r + "StartCombat 00000014"); }
        else if (kind == "ai_flee") { Stage(actorRef, false); Run(r + "SetAV Confidence 0"); Run(r + "StartCombat 00000014"); }
        else if (kind == "ai_follow") Run(r + "SetPlayerTeammate 1");
        else if (kind == "ai_stop_follow") { Run(r + "SetPlayerTeammate 0"); Run(r + "EvaluatePackage"); }
        // [HEAL] service (Morrowind parity). Evidence: Cmd_RestoreActorValue_Execute (0x00521E30) + vanilla
        // FO3 doctor script HD00InfirmaryScript.txt / MS03MoiraScript.txt (player.RestoreAV RadiationRads).
        else if (kind == "heal") {
            Run("player.RestoreActorValue Health 10000");
            Run("player.RestoreActorValue RadiationRads 10000");
            Run("player.RestoreActorValue PerceptionCondition 100");
            Run("player.RestoreActorValue EnduranceCondition 100");
            Run("player.RestoreActorValue LeftAttackCondition 100");
            Run("player.RestoreActorValue RightAttackCondition 100");
            Run("player.RestoreActorValue LeftMobilityCondition 100");
            Run("player.RestoreActorValue RightMobilityCondition 100");
            HudMessage("Wounds, limbs, and radiation tended.", 2.5f);
        }
        // [KARMA: +/-N] explicit Karma adjustment. Evidence: Cmd_RewardKarma_Execute (0x0052C9A0).
        else if (kind == "karma") {
            int k = (std::max)(-100, (std::min)(100, value));
            if (k != 0) Run("RewardKarma " + std::to_string(k));
        }
        // [REPAIR] equipped weapon condition restore. Evidence: Cmd_SetWeaponHealthPerc_Execute (0x005380A0).
        else if (kind == "repair") {
            Run("player.SetWeaponHealthPerc 100");
            HudMessage("Equipped weapon repaired.", 2.5f);
        }
        // [TRAIN]: ModPCSkill (ModPCS) [Actor Value, Amount], no ref, in this exe's command table (2026-11-30).
        else if (kind == "train_skill") {
            std::string av;
            for (char ch : a["skill_av"].Str()) if (std::isalpha(static_cast<unsigned char>(ch))) av += ch;
            if (!av.empty()) { Run("ModPCS " + av + " 1"); HudMessage("Lesson learned: " + av + " +1", 2.5f); }
        }
        else if (kind == "create_note") HudMessage("Note: " + a["title"].Str(), 3.0f);
        else if (kind == "faction_join" || kind == "faction_promote") JoinOrPromote(kind == "faction_promote", a["faction_id"].Str(), actorRef);
        else if (kind == "organic_quest") HudMessage("Your Pip-Boy has been updated: " + a["title"].Str(), 3.0f);
        else if (kind == "complete_quest") HudMessage("Quest completed: " + a["title"].Str(), 3.0f);
    }
}

void ReadItems(const JsonValue& list, std::vector<Item>& out) {
    for (const JsonValue& it : list.items) {
        const double count = it["count"].Num(0);
        if (!std::isfinite(count) || count <= 0.0 || count > 10000.0 || std::floor(count) != count) {
            Log("IPC item transfer rejected: invalid quantity");
            continue;
        }
        Item item{it["id"].Str(), static_cast<int>(count)};
        if (!item.id.empty()) out.push_back(item);
    }
}

// Finds which actor speaks a line: match composite base#ref, exact ref, base form, then custom/raw name.
// The ref id in a speaker id ("base#ref" or a bare ref), 0 if there is none.
std::uint32_t SpeakerRefOf(const std::string& sid) {
    const std::string hex = sid.substr(sid.find('#') == std::string::npos ? 0 : sid.find('#') + 1);
    if (hex.empty() || hex.size() > 8 || hex.find_first_not_of("0123456789abcdefABCDEF") != std::string::npos) return 0;
    return static_cast<std::uint32_t>(std::strtoul(hex.c_str(), nullptr, 16));
}

// `outside` (optional): when the speaker id names an actor who is loaded but not in `pool` (the AI cast someone
// the player has walked away from), that actor is looked up by ref and returned in it. Megaton 2026-12-07:
// Jenny Stahl's last line found nobody in the 2200-unit pool and played through the desktop instead of her.
const ActorInfo* SpeakerFor(const std::string& name, const std::string& speakerId, const std::vector<ActorInfo>& pool,
                            ActorInfo* outside = nullptr) {
    std::string sid = Lower(speakerId);
    if (!sid.empty()) {
        for (const ActorInfo& a : pool) {
            std::string bHex = Lower(FormIdHex(a.baseId));
            std::string rHex = Lower(FormIdHex(a.refId));
            if (sid == bHex + "#" + rHex || sid == rHex) return &a;
            if (auto pos = sid.find('#'); pos != std::string::npos && sid.substr(pos + 1) == rHex) return &a;
        }
        for (const ActorInfo& a : pool) {
            if (sid == Lower(FormIdHex(a.baseId))) return &a;
        }
        if (outside) {
            const std::uint32_t ref = SpeakerRefOf(sid);
            if (ref && FindActor(ref, *outside) && !outside->dead) return outside;
        }
    }
    std::string nameLow = Lower(name);
    if (!nameLow.empty()) {
        const ActorInfo* exactOnly = nullptr;
        int exactCount = 0;
        for (const ActorInfo& a : pool) {
            std::string disp = Lower(DisplayActorName(a));
            std::string raw = Lower(a.name);
            if (nameLow == disp || nameLow == raw) {
                exactOnly = &a;
                ++exactCount;
            }
        }
        if (exactCount == 1) return exactOnly;
        if (exactCount > 1 && sid.empty()) {
            Log("Speaker ambiguous: %d loaded actors share the name '%s'; attach speaker_id",
                exactCount, name.c_str());
            return nullptr;
        }
        for (const ActorInfo& a : pool) {
            std::string disp = Lower(DisplayActorName(a));
            std::string raw = Lower(a.name);
            if (nameLow == disp || nameLow == raw) return &a;
            // With a speaker id the name is only a fallback: never let one person's generic name ("Megaton Settler"
            // inside "Ken Tucker (Megaton Settler)") hand the line to a different settler.
            if (!sid.empty() && disp == raw) continue;
            if ((!disp.empty() && (nameLow.find(disp) != std::string::npos || disp.find(nameLow) != std::string::npos)) ||
                (sid.empty() && !raw.empty() && (nameLow.find(raw) != std::string::npos || raw.find(nameLow) != std::string::npos)))
                return &a;
        }
    }
    return nullptr;
}

// Is this world-talk line heard? A conversation is heard where it happens: when the speaker has their back to the
// player (no line of sight their way) but someone standing with them is heard, the speaker is heard too.
bool LineHeard(std::uint32_t speakerRef, Hearing& why) {
    ActorInfo now;
    if (!FindActor(speakerRef, now) || !now.ref) {
        why = Hearing::OtherPlace;
        return false;
    }
    why = PlayerHears(now.ref, kOutOfHearingUnits);
    if (why == Hearing::Heard) return true;
    if (why != Hearing::Blocked) return false;
    for (const ActorInfo& m : g_sceneGroup) {
        if (m.refId == speakerRef) continue;
        ActorInfo cur;
        if (!FindActor(m.refId, cur) || !cur.ref) continue;
        float apart = kTogetherUnits + 1.0f;
        try {
            apart = ActorDistance(now.ref, cur.ref);
        } catch (...) {
        }
        if (apart <= kTogetherUnits && PlayerHears(cur.ref, kOutOfHearingUnits) == Hearing::Heard) return true;
    }
    return false;
}

// Only conversations the player can hear: someone in the group with no wall or floor between them and the player.
bool GroupHeard(const std::vector<ActorInfo>& group) {
    for (const ActorInfo& a : group)
        if (a.ref && PlayerHears(a.ref, kOverhearUnits) == Hearing::Heard) return true;
    return false;
}

// Returns the ref id of the actor who will say the line (0: nobody found, or the line was dropped).
// worldTalk (barks, scenes): a line whose speaker is not loaded near the player is dropped. It used to play as a
// flat desktop WAV, so people in another cell were heard as if standing next to the player.
std::uint32_t QueueSentence(const JsonValue& s, const std::string& fallbackSpeaker, const std::vector<ActorInfo>& pool, bool toPlayer,
                            bool worldTalk = false, std::uint32_t sceneRequest = 0) {
    LineSpec line;
    line.speaker = s["speaker"].Str(fallbackSpeaker);
    if (line.speaker == "Narrator" || line.speaker == "Scene") line.speaker.clear();
    line.text = s["text"].Str();
    line.audioFile = s["audio_file"].Str();
    line.seconds = s["audio_duration"].Num();
    line.toPlayer = toPlayer;
    line.playerTurn = toPlayer;
    line.worldTalk = worldTalk;
    line.sceneRequest = sceneRequest;
    line.lineKey = s["line_key"].Str();
    ActorInfo outside, current;
    const std::string requestedSpeaker = line.speaker.empty() ? fallbackSpeaker : line.speaker;
    const std::string requestedSpeakerId = s["speaker_id"].Str();
    const ActorInfo* who = line.speaker.empty() ? nullptr : SpeakerFor(line.speaker, requestedSpeakerId, pool, &outside);
    if (worldTalk && !requestedSpeakerId.empty() && who) {
        const std::string exact = Lower(requestedSpeakerId);
        const std::string ref = Lower(FormIdHex(who->refId));
        const std::string qualified = Lower(FormIdHex(who->baseId)) + "#" + ref;
        if (exact != ref && exact != qualified) who = nullptr;
    }
    if (!who && toPlayer && !worldTalk && CurrentTarget(current)) who = &current;
    if (s["invited_companion"].Truthy() && who && !sceneRequest) {
        const std::string expected = Lower(requestedSpeakerId);
        if (Lower(FormIdHex(who->refId)) != expected || who->dead) {
            ReportLine(line.lineKey, LineFate::Dropped);
            return 0;
        }
    }
    if (who && worldTalk && sceneRequest) {
        Hearing why = Hearing::Heard;
        if (SceneLineFate(who->refId, sceneRequest, why) == LineFate::Dropped) {
            Log("Scene speaker mismatch: AI named %s (%s), which is not a valid scene participant; dropping",
                requestedSpeaker.c_str(), requestedSpeakerId.c_str());
            who = nullptr;
        }
    }
    if (!who && worldTalk && sceneRequest) {
        Log("Scene line dropped: AI speaker %s (%s) had no valid living participant",
            requestedSpeaker.c_str(), requestedSpeakerId.c_str());
        HudMessage("Conversation dropped: the AI could not match its speaker to a living participant.", 4.0f);
        ReportLine(line.lineKey, LineFate::Dropped);
        return 0;
    }
    if (!line.speaker.empty()) {
        if (who) {
            if (!CanActorSpeak(*who)) {
                Log("Voice: %s skipped; creature speech is off", who->name.c_str());
                ReportLine(line.lineKey, LineFate::Dropped);
                return 0;
            }
            if (worldTalk && !who->voiceTypeId) {
                // Still speak: subtitle / silent line. Templated robots (eyebots) used to hard-drop here.
                Log("Voice route missing: %s (%08X) has no voice type; playing without NPC voice clip",
                    DisplayActorName(*who).c_str(), who->refId);
            }
            line.speakerRefId = who->refId;
            line.voiceTypeId = who->voiceTypeId;
            if (s["speaker"].Str().empty()) line.speaker = DisplayActorName(*who);
        }
    }
    if (worldTalk && line.speakerRefId) {
        Hearing why = Hearing::Heard;
        // Check before queueing; WorldLineFate checks again immediately before playback.
        if (SceneLineFate(line.speakerRefId, line.sceneRequest, why) == LineFate::Dropped) {
            Log("World talk line dropped: %s is not in the active scene (%s)", line.speaker.c_str(), HearingText(why));
            ReportLine(line.lineKey, LineFate::Dropped);
            return 0;
        }
    }
    if (worldTalk && !line.speaker.empty() && !line.speakerRefId) {
        Log("World talk line dropped: %s has no loaded scene participant (speaker_id=%s)", line.speaker.c_str(),
            requestedSpeakerId.c_str());
        HudMessage("Conversation dropped: the AI named no loaded scene participant.", 4.0f);
        ReportLine(line.lineKey, LineFate::Dropped);
        return 0;
    }
    // Valid text from a living world speaker may play subtitle-only.
    if (worldTalk && line.audioFile.empty()) {
        Log("World talk subtitle-only: %s", line.speaker.c_str());
    }
    if (!line.speaker.empty() && !line.speakerRefId && !line.audioFile.empty())
        Log("Response diagnostic: speaker unresolved name=%s; solution=verify speaker_id/name against nearby actors before NPC voice routing", line.speaker.c_str());
    QueueLine(line);
    return line.speakerRefId;
}

// The AI's scene director may cast other people than the group the game gathered and held (Megaton 2026-12-07:
// the game gathered two settlers, the director cast Ken Tucker and Jenny Stahl). Each speaker joins the scene
// with their first line, so later lines can still resolve them after a director recast.
void AdoptSceneSpeaker(Pending kind, std::uint32_t refId) {
    if (!refId || !IsGroupScene(kind)) return;
    if (std::find(g_sceneHeard.begin(), g_sceneHeard.end(), refId) == g_sceneHeard.end()) g_sceneHeard.push_back(refId);
    for (const ActorInfo& a : g_sceneGroup)
        if (a.refId == refId) return;
    ActorInfo who;
    if (!FindActor(refId, who)) return;
    std::vector<ActorInfo> cast;
    for (const ActorInfo& a : g_sceneGroup) {
        if (std::find(g_sceneHeard.begin(), g_sceneHeard.end(), a.refId) != g_sceneHeard.end())
            cast.push_back(a);
    }
    cast.push_back(who);
    Log("Scene cast by the AI: %s joins (group %u -> %u)", DisplayActorName(who).c_str(),
        static_cast<unsigned>(g_sceneGroup.size()), static_cast<unsigned>(cast.size()));
    g_sceneGroup = std::move(cast);
}

std::vector<ActorInfo> SpeakerPool(Pending kind) {
    std::vector<ActorInfo> pool = g_sceneGroup;
    std::set<std::uint32_t> seen;
    for (const ActorInfo& a : pool) seen.insert(a.refId);
    ActorInfo t;
    if (CurrentTarget(t) && seen.insert(t.refId).second) pool.push_back(t);
    if (g_barkRef && FindActor(g_barkRef, t) && seen.insert(t.refId).second) pool.push_back(t);
    if (kind == Pending::Listen || kind == Pending::Radiant || kind == Pending::Dialogue) {
        for (const ActorInfo& a : NearbyActors(kind == Pending::Dialogue ? 650.0f : 2200.0f, 48)) {
            if (!a.dead && CanActorSpeak(a) && seen.insert(a.refId).second) pool.push_back(a);
        }
    }
    return pool;
}

void ApplyListenDirectorResult(const JsonValue& v, const std::vector<ActorInfo>& pool) {
    if (v["bark"].Truthy()) {
        if (g_sceneGroup.size() >= 2) {
            Log("Scene director chose a solo bark for a forced group; keeping the gathered cast and treating it as group dialogue");
            return;
        }
        g_sceneGroup.clear();
        g_sceneRound = 0;
        return;
    }
    if (v["scene_action"].Str() == "switch_group" && v["active_speaker_ids"].Size() >= 2) {
        std::vector<ActorInfo> switched;
        std::set<std::uint32_t> seen;
        for (const JsonValue& sidVal : v["active_speaker_ids"].items) {
            const ActorInfo* who = SpeakerFor("", sidVal.Str(), pool);
            if (who && !who->dead && seen.insert(who->refId).second) switched.push_back(*who);
        }
        if (switched.size() >= 2) g_sceneGroup = std::move(switched);
    }
    if (!v["scene_round"].IsNull()) g_sceneRound = static_cast<int>(v["scene_round"].Num(g_sceneRound));
}

// A refused radiant scene ends here without scheduling another round. retry_after says when to ask again.
void WorldTalkRefused(Pending kind, const JsonValue& v) {
    const double retry = v["retry_after"].Num(0.0);
    if (kind == Pending::Radiant) {
        g_sceneGroup.clear();
        g_radiantRounds = 0;
        ReleaseGather();
    }
    if (kind == Pending::Bark) {
        // Do not burn the full post-success cooldown on a skipped/NO_BARK reply — retry soon.
        if (g_barkRef) g_barkCooldown[g_barkRef] = 0;
        const std::uint64_t now = NowMs();
        const std::uint64_t wait = retry > 0.0
                                       ? static_cast<std::uint64_t>(retry * 1000.0)
                                       : kBarkRetryMs;
        g_nextBarkAt = now + (std::min)(wait, kBarkRetryMs * 2);
    }
    Log("World talk skipped kind=%d reason=%s retry=%.0fs", static_cast<int>(kind), v["reason"].Str().c_str(), retry);
}

void HandleWorldFrame(const IpcFrame& f) {
    if (g_sideAbandoned) {
        DropFrameLines(f.json);
        if (f.last) {
            g_sideId = 0;
            g_sideStreamed = false;
            g_sideAbandoned = false;
        }
        return;
    }
    if (!f.error.empty() || f.json.empty()) {
        if (f.last) {
            if (!f.error.empty())
                Log("World talk failed req=%u kind=%d: %s; solution=check the AI daemon and configured model, then leave Listen-in enabled to retry",
                    f.requestId, static_cast<int>(g_sideKind), f.error.c_str());
            else
                Log("World talk failed req=%u kind=%d: daemon returned an empty final frame; solution=check the AI daemon log and model response",
                    f.requestId, static_cast<int>(g_sideKind));
        }
        if (f.last) {
            g_sideId = 0;
            g_sideStreamed = false;
        }
        return;
    }
    JsonValue v;
    if (!ParseJson(f.json, v)) {
        if (f.last) {
            g_sideId = 0;
            g_sideStreamed = false;
        }
        return;
    }
    const Pending kind = g_sideKind;
    if (v["status"].Str() == "skipped") {
        WorldTalkRefused(kind, v);
        if (f.last) {
            g_sideId = 0;
            g_sideStreamed = false;
        }
        return;
    }
    std::vector<ActorInfo> pool = SpeakerPool(kind);
    const std::string speaker = v["display_name"].Str();
    if (IsGroupScene(kind) && v["bark"].Truthy() && g_sceneGroup.size() >= 2)
        Log("AI proposed a solo bark for forced scene req=%u; coercing it to group dialogue", f.requestId);
    const std::uint32_t sceneRequest = IsGroupScene(kind) ? f.requestId : 0;
    if (!v["sentence"].IsNull()) {
        g_sideStreamed = true;
        AdoptSceneSpeaker(kind, QueueSentence(v["sentence"], speaker, pool, false, IsSceneKind(kind), sceneRequest));
    }
    if (!f.last) return;
    // Streamed lines were already queued. The final frame repeats them in
    // "lines", and playing that list makes the NPC say the scene twice.
    if (!g_sideStreamed) {
        const JsonValue& lineList = v["sentences"].Size() > 0 ? v["sentences"] : v["lines"];
        for (const JsonValue& s : lineList.items)
            AdoptSceneSpeaker(kind, QueueSentence(s, speaker, pool, false, IsSceneKind(kind), sceneRequest));
        if (lineList.Size() == 0 && !v["reply"].Str().empty()) {
            JsonValue one;
            one.type = JsonValue::Type::Object;
            one.fields["speaker"] = v["display_name"];
            one.fields["text"] = v["reply"];
            one.fields["audio_file"] = v["audio_file"];
            one.fields["audio_duration"] = v["audio_duration"];
            one.fields["line_key"] = v["line_key"];
            QueueSentence(one, speaker, pool, false, IsSceneKind(kind), sceneRequest);
        }
    }
    if (kind == Pending::Bark) ApplyActions(v["actions"], g_barkRef);
    g_sideId = 0;
    g_sideStreamed = false;
    Log("World talk finished kind=%d", static_cast<int>(kind));
}

void HandleFrame(const IpcFrame& f) {
    if (f.requestId == g_sideId) {
        HandleWorldFrame(f);
        return;
    }
    if (f.requestId != g_requestId) {
        Log("IPC diagnostic: stale frame request=%u active=%u; solution=discard stale response and wait for the active request",
            f.requestId, g_requestId);
        DropFrameLines(f.json);
        return;
    }
    if (g_pending == Pending::None) {
        Log("IPC diagnostic: late frame request=%u arrived after cancellation; solution=discard the frame and keep presentation stopped",
            f.requestId);
        DropFrameLines(f.json);
        return;
    }
    Pending kind = g_pending;
    Log("IPC frame received kind=%d request=%u last=%d bytes=%u", static_cast<int>(kind), f.requestId,
        f.last ? 1 : 0, static_cast<unsigned>(f.json.size()));
    // A player turn pauses queued ambient lines. An already-running group scene remains active alongside it.
    if (!f.error.empty()) {
        Log("IPC error kind=%d req=%u: %s; solution=keep the game open and retry after the daemon reports ready",
            static_cast<int>(kind), f.requestId, f.error.c_str());
        g_pending = Pending::None;
        g_listenMode = false;
        if (kind == Pending::Mic) {
            // Do not leave F7 looking active after Whisper/IPC rejected the
            // listen request. The player can make one explicit retry once the
            // service is ready instead of being stranded in a false hands-free
            // state.
            g_micMode = false;
            g_listenAfterReply = false;
            HudMessage("Microphone unavailable; press F7 to retry.", 4.0f);
        } else {
            HudMessage("AI: " + f.error, 4.0f);
            if (g_micMode) g_listenAfterReply = true;
        }
        return;
    }
    if (f.json.empty()) return;
    JsonValue v;
    if (!ParseJson(f.json, v)) {
        Log("IPC diagnostic: invalid JSON frame request=%u; solution=inspect daemon framing before changing game logic",
            f.requestId);
        g_pending = Pending::None;
        g_listenMode = false;
        if (kind == Pending::Mic) {
            g_micMode = false;
            g_listenAfterReply = false;
            HudMessage("Microphone response invalid; press F7 to retry.", 4.0f);
        } else {
            HudMessage("AI returned an invalid response; try again.", 4.0f);
            if (g_micMode) g_listenAfterReply = true;
        }
        return;
    }
    if (!v["progress"].IsNull()) {
        // "hearing", "transcribing", "player_line", "voicing", ...: shown in the corner, nothing else to do.
        g_progressStage = v["progress"]["stage"].Str();
        g_progressDetail = v["progress"]["detail"].Str();
        g_progressRequest = f.requestId;
        if (!f.last) return;
    }
    if (IsSceneKind(kind) && v["status"].Str() == "error") {
        // The daemon could not write this scene (no dialogue, every line rejected, a World Engine failure): say so.
        WorldTalkRefused(kind, v);
        const std::string detail = v["error"].Str();
        HudMessage(detail.empty() ? "Nearby dialogue failed." : "Nearby dialogue: " + detail, 4.0f);
        g_pending = Pending::None;
        return;
    }
    if (kind == Pending::Mic) {
        std::string said = v["transcript"].Str();
        g_pending = Pending::None;
        ActorInfo target;
        if (said.empty()) {
            Log("Mic diagnostic: capture completed without a transcript reason=%s", v["reason"].Str().c_str());
            // Silence just listens again (the corner keeps saying "Listening"); speech with no words is told.
            if (v["reason"].Str() == "unclear") HudMessage("Didn't catch that - say it again.", 2.5f);
            if (g_micMode) g_listenAfterReply = true;
            return;
        }
        Log("Mic diagnostic: transcript captured; player subtitle suppressed by design");
        // Scenes keep running alongside the open mic, so the player may be cutting into one.
        const bool joining = g_gather.active || g_radiantRounds > 0 || g_sideId != 0 || g_sceneGroup.size() >= 2;
        const std::string heard = joining ? "The player just spoke during your conversation: " + said : said;
        ActorInfo front;
        if (PersonInFront(front) && (!CurrentTarget(target) || target.refId != front.refId)) {
            SendDialogue(front, heard);
            if (g_micMode) g_listenAfterReply = true;
            return;
        }
        if (g_micTargetMode == "look") {
            TESObjectREFR* cross = CrosshairRef();
            ActorInfo lookTarget;
            if (cross && IsLivingActor(cross) && Describe(cross, lookTarget) && CanConverse(lookTarget) &&
                lookTarget.distance <= 450.0f) {
                SendDialogue(lookTarget, heard);
                return;
            }
        }
        if (CurrentTarget(target) && CanConverse(target)) SendDialogue(target, heard);
        else if (LastSpeakerRefId() && FindActor(LastSpeakerRefId(), target) && !target.dead && target.distance <= 900.0f &&
                 CanConverse(target)) {
            // Joining an overheard scene: answer whoever spoke last (the mic no longer picks them when F7 is pressed).
            SendDialogue(target, heard);
        } else {
            TESObjectREFR* nearest = NearestActor(450.0f);
            if (nearest && Describe(nearest, target) && CanConverse(target)) {
                SendDialogue(target, heard);
            } else {
                Log("Mic diagnostic: transcript captured but no living actor is targeted; solution=face or move within range of the intended actor");
                HudMessage("Nobody is listening.", 2.0f);
            }
        }
        return;
    }
    if (v["status"].Str() == "skipped") {
        g_pending = Pending::None;
        if (IsSceneKind(kind)) WorldTalkRefused(kind, v);
        return;
    }
    if (kind == Pending::PlayerSpeak) {
        if (!f.last) return;
        g_pending = Pending::None;
        const std::string pName = PlayerName();
        auto advertised = std::move(g_autoTalkCast);
        g_autoTalkCast.clear();
        if (!advertised.empty() && !v["auto_talk_legacy_local"].Truthy()) {
            const JsonValue& rows = v["auto_talk_lines"];
            const auto failed = [&](const char* why) {
                Log("Auto Talk batch dropped before queueing: %s", why);
                DropFrameLines(f.json);
                const std::string notice = v["notice"].Str();
                HudMessage(notice.empty() ? std::string("Auto Talk failed: ") + why : notice, 4.0f);
            };
            if (v["status"].Str() != "ok" || advertised.size() != 2 || rows.Size() != 6) {
                failed("expected one validated six-turn cloud batch"); return;
            }
            ActorInfo participants[2];
            for (int k=0;k<2;++k) {
                if (!FindActor(advertised[k].first, participants[k]) ||
                        participants[k].baseId != advertised[k].second ||
                        !CanConverse(participants[k]) ||
                        PlayerHears(participants[k].ref, 1500.0f) != Hearing::Heard) {
                    failed("advertised actor left the live audible cast"); return;
                }
            }
            // Validate the entire order and exact references before queueing any line.
            std::vector<LineSpec> accepted;
            const std::string firstKey=rows.items[0]["line_key"].Str();
            const auto slash=firstKey.rfind('/');
            if (slash==std::string::npos || firstKey.rfind(g_requestKey+"~",0)!=0) {
                failed("missing exact scene receipt key"); return;
            }
            const std::string scenePrefix=firstKey.substr(0,slash);
            for (std::size_t i=0;i<6;++i) {
                const JsonValue& row=rows.items[i];
                const bool playerTurn=(i%3)==0;
                const int k=static_cast<int>(i%3)-1;
                const std::string expected=playerTurn ? "player" : Lower(FormIdHex(advertised[k].first));
                if (Lower(row["speaker_id"].Str()) != expected ||
                        row["is_player"].Truthy() != playerTurn || row["text"].Str().empty() ||
                        row["line_key"].Str()!=scenePrefix+"/"+std::to_string(i)) {
                    failed("invalid speaker identity, role or text"); return;
                }
                LineSpec line;
                line.speaker=playerTurn ? pName : DisplayActorName(participants[k]);
                line.text=row["text"].Str();
                line.audioFile=row["audio_file"].Str();
                line.seconds=row["audio_duration"].Num();
                line.playerTurn=true;
                line.toPlayer=!playerTurn;
                if (!playerTurn) {
                    line.speakerRefId=participants[k].refId;
                    line.voiceTypeId=participants[k].voiceTypeId;
                }
                line.sceneRequest=f.requestId;
                line.lineKey=row["line_key"].Str();
                line.autoCastA=advertised[0].first; line.autoBaseA=advertised[0].second;
                line.autoCastB=advertised[1].first; line.autoBaseB=advertised[1].second;
                accepted.push_back(std::move(line));
            }
            for (const LineSpec& line : accepted) QueueLine(line);
            Log("Auto Talk batch queued: six exact speaker turns request=%u", f.requestId);
            if (g_micMode) g_listenAfterReply = true;
            return;
        }
        const bool selfLine = v["display_name"].Str() == pName;
        std::string playerText = v["player_text"].Str();
        if (playerText.empty() && selfLine) playerText = v["reply"].Str();
        if (!playerText.empty()) {
            LineSpec me;
            me.speaker = pName;
            me.text = playerText;
            me.audioFile = v["player_audio_file"].Str(selfLine ? v["audio_file"].Str() : std::string());
            me.seconds = v["player_audio_duration"].Num(selfLine ? v["audio_duration"].Num() : 0.0);
            me.toPlayer = false;
        me.playerTurn = true;
            QueueLine(me);
        }
        const std::string answerer = v["display_name"].Str();
        if (!selfLine && !answerer.empty() && !v["reply"].Str().empty()) {
            std::vector<ActorInfo> pool = NearbyActors(2200.0f, 48);
            const ActorInfo* match = SpeakerFor(answerer, v["speaker_id"].Str(), pool);
            if (match) {
                const ActorInfo who = *match;
                if (g_targetRef != who.refId) {
                    Stage(g_targetRef, false);
                    Stage(who.refId, true);
                }
                if (g_targetRef != who.refId || !(who.refId)) { g_tradeRef = 0; g_requested.clear(); g_offered.clear(); }
                g_targetRef = who.refId;
                g_targetName = DisplayActorName(who);
                g_targetVoice = who.voiceTypeId;
                g_listenMode = false;
                g_sceneGroup.clear();
            }
            JsonValue one;
            one.type = JsonValue::Type::Object;
            one.fields["speaker"] = v["display_name"];
            one.fields["speaker_id"] = v["speaker_id"];
            one.fields["text"] = v["reply"];
            one.fields["audio_file"] = v["audio_file"];
            one.fields["audio_duration"] = v["audio_duration"];
            QueueSentence(one, answerer, pool, true);
        }
        if (g_micMode) g_listenAfterReply = true;
        return;
    }
    bool conversation = (kind == Pending::Dialogue);
    std::string speaker = v["display_name"].Str(conversation ? g_targetName : "");
    std::vector<ActorInfo> pool = SpeakerPool(kind);
    if (kind == Pending::Listen && f.last) ApplyListenDirectorResult(v, pool);
    if (IsGroupScene(kind) && v["bark"].Truthy() && g_sceneGroup.size() >= 2)
        Log("AI proposed a solo bark for forced scene req=%u; coercing it to group dialogue", f.requestId);
    const std::uint32_t sceneRequest = IsGroupScene(kind) ? f.requestId : 0;
    if (!v["sentence"].IsNull()) {
        AdoptSceneSpeaker(kind, QueueSentence(v["sentence"], speaker, pool, conversation, IsSceneKind(kind), sceneRequest));
        g_streamedSentences = true;
    }
    if (!f.last) return;
    if (!g_streamedSentences) {
        const JsonValue& lineList = v["sentences"].Size() > 0 ? v["sentences"] : v["lines"];
        for (const JsonValue& s : lineList.items)
            AdoptSceneSpeaker(kind, QueueSentence(s, speaker, pool, conversation, IsSceneKind(kind), sceneRequest));
        if (lineList.Size() == 0 && !v["reply"].Str().empty()) {
            JsonValue one;
            one.type = JsonValue::Type::Object;
            one.fields["speaker"] = !v["speaker"].IsNull() ? v["speaker"] : v["display_name"];
            one.fields["speaker_id"] = v["speaker_id"];
            one.fields["text"] = v["reply"];
            one.fields["audio_file"] = v["audio_file"];
            one.fields["audio_duration"] = v["audio_duration"];
            one.fields["line_key"] = v["line_key"];
            QueueSentence(one, speaker, pool, conversation, IsSceneKind(kind), sceneRequest);
        }
    }
    g_pending = Pending::None;
    if (conversation) {
        g_offered.clear();
        g_requested.clear();
        ReadItems(v["offered_items"], g_offered);
        ReadItems(v["requested_items"], g_requested);
        g_tradeRef = 0;
        ActorInfo tradeActor;
        if ((!g_offered.empty() || !g_requested.empty()) && CurrentTarget(tradeActor) && tradeActor.ref)
            g_tradeRef = tradeActor.refId;
        if (!g_tradeRef) {
            g_offered.clear();
            g_requested.clear();
        }

        if (!g_offered.empty() || !g_requested.empty())
            HudMessage(std::string(g_requested.empty() ? "Offered: " : "Requested: ") + ItemNames(g_requested.empty() ? g_offered : g_requested) +
                           "  [Y] accept  [N] decline", 6.0f);
        ApplyActions(v["actions"], g_targetRef);
        if (g_micMode) g_listenAfterReply = true;
    } else if (kind == Pending::Bark) {
        ApplyActions(v["actions"], g_barkRef);
    }
}

void PollPendingWebChat() {
    if (!g_textInputEnabled) return;
    std::uint64_t now = NowMs();
    if (now - g_lastWebChatPollMs < 200) return;
    g_lastWebChatPollMs = now;
    if (g_pending == Pending::Dialogue || g_pending == Pending::PlayerSpeak || g_pending == Pending::Describe) return;
    std::string path = GameRoot() + "Data\\FOSE\\Plugins\\Sentient\\pending_chat.json";
    if (GetFileAttributesA(path.c_str()) == INVALID_FILE_ATTRIBUTES) return;
    std::string raw;
    {
        std::ifstream in(path);
        if (!in) return;
        std::stringstream ss;
        ss << in.rdbuf();
        raw = ss.str();
    }
    DeleteFileA(path.c_str());
    JsonValue v;
    if (!ParseJson(raw, v)) return;
    std::string text = v["text"].Str();
    if (text.empty()) return;
    if (g_pending != Pending::None) {
        if (g_pending == Pending::Mic) IpcSend(BasePayload("cancel_microphone_listen") + "}");
        CancelActive();
        g_pending = Pending::None;
        g_listenMode = false;
        g_streamedSentences = false;
        StopAllLines();
    }
    ActorInfo target;
    bool hasTarget = CurrentTarget(target);
    if (!hasTarget) {
        TESObjectREFR* cross = CrosshairRef();
        hasTarget = cross && IsLivingActor(cross) && Describe(cross, target) && !target.dead &&
                    target.distance <= 450.0f && CanActorSpeak(target);
    }
    if (!hasTarget) {
        TESObjectREFR* nearest = NearestActor(650.0f);
        hasTarget = nearest && Describe(nearest, target) && !target.dead && CanActorSpeak(target);
    }
    if (hasTarget) {
        SendDialogue(target, text);
    } else {
        HudMessage("Nobody close enough to hear your message.", 2.0f);
    }
}

bool TryAmbientBark(bool ignoreCooldown) {
    // Prefer the nearest speakable (NPC or creature). A ready human pair blocks barks elsewhere;
    // do not require "exactly one actor in the cell" — that skipped eyebots next to the player.
    if (NearbyPairBlocksBarks()) return false;
    TESObjectREFR* player = Player();
    if (!player) return false;
    std::uint64_t now = NowMs();
    const ActorInfo* chosen = nullptr;
    bool sees = false;
    std::vector<ActorInfo> nearby = NearbyActors(kBarkUnits, 32);
    for (const ActorInfo& a : nearby) {
        if (a.dead || a.distance > kBarkUnits || !CanActorSpeak(a) ||
            (!ignoreCooldown && now < g_barkCooldown[a.refId])) continue;
        // SamePlace preferred; floating robots sometimes have a flaky parentCell — still allow when close.
        if (!SamePlace(a.ref, player) && a.distance > kEarshotUnits) continue;
        bool seesPlayer = a.distance <= kEarshotUnits && Detects(a.ref, player);  // cached detection, no raycast
        if (!chosen || (seesPlayer && !sees) || (seesPlayer == sees && a.distance < chosen->distance)) {
            chosen = &a;
            sees = seesPlayer;
        }
    }
    if (!chosen) {
        Log("Ambient bark: no speakable candidate within %.0f (pairBlocks=%d)", kBarkUnits,
            NearbyPairBlocksBarks() ? 1 : 0);
        return false;
    }
    g_barkRef = chosen->refId;
    std::string mode = sees ? "pass_by" : "self";
    const bool barkCombat = (chosen->ref && InCombat(chosen->ref)) || InCombat(player);
    if (!DispatchWorld(Pending::Bark, BasePayload("ambient_bark") + ",\"npc\":" + JsonStr(chosen->name) + ",\"npc_id\":" + JsonStr(FormIdHex(chosen->baseId)) +
                             ",\"instance_id\":" + JsonStr(FormIdHex(chosen->refId)) +
                             ",\"entity_type\":" + JsonStr(chosen->creature ? "Creature" : "NPC") + ",\"bark_mode\":" + JsonStr(mode) +
                             ",\"distance_to_player\":" + std::to_string(static_cast<int>(chosen->distance)) +
                             ",\"los_to_player\":" + (Detects(chosen->ref, player) ? "true" : "false") +
                             ",\"detected_player\":" + (PrivacyDetected(*chosen, player) ? "true" : "false") +
                             ",\"privacy_tier\":" + JsonStr(PrivacyTier(*chosen, player)) +
                             ",\"in_combat\":" + (barkCombat ? "true" : "false") +
                             ",\"target_data\":" + TargetDataJson(*chosen) + ",\"player_data\":" + PlayerDataJson() +
                             ",\"nearby_entities\":" + NearbyJson(1500.0f) + "}"))
        return false;
    // Stamp cooldown only after a successful dispatch so a failed send does not burn ~2 minutes.
    g_barkCooldown[chosen->refId] = now + kBarkCooldownMs;
    return true;
}

// Half-second timer for overheard-scene continuation, ambient barks, and radiant conversations.
void SceneTick() {
    if (g_gather.active) {
        if (IsPlayerTurn(g_pending)) return;
        FreeCombatLocomotion();  // mid-gather hostilities: drop WalkTo / holds, keep speech free
        if (!g_gather.active) return;
        TickGather(NowMs());
        return;
    }
    const bool playerReply = g_pending == Pending::Dialogue || g_pending == Pending::PlayerSpeak || g_pending == Pending::Describe;
    if (g_radiantRounds > 0 && !playerReply && !LinesPlaying() && !g_sideId) {
        if (g_sceneGroup.size() < 2) {
            g_radiantRounds = 0;
            ReleaseGather();
        } else {
            std::vector<ActorInfo> still;
            for (const ActorInfo& member : g_sceneGroup) {
                ActorInfo cur;
                if (FindActor(member.refId, cur) && cur.ref && !cur.dead && CanActorSpeak(cur)) still.push_back(cur);
            }
            if (CircleGroupTogether(still)) BeginRadiant(still, true);
            else {
                g_radiantRounds = 0;
                ReleaseGather();
                ShowGroupError("Conversation ended: the NPCs are no longer together");
            }
        }
        return;
    }
    if (playerReply) return;
    // A solo bark in flight used to block SceneTick entirely, so a human pair that became
    // Together while the bark LLM ran waited for the bark to finish (Springvale raiders
    // 2026-12-08). Preempt bark for a ready MeetingGroup — same urgency as the cut bark timers.
    // Combat: never cancel a bark already asked for; fighters stand near each other constantly.
    if (g_listenMode && g_pending == Pending::Bark && !g_sideId && !LinesPlaying() && !AnyNearbyCombat()) {
        const std::uint64_t probe = NowMs();
        auto readyForPair = CollectCandidateGroups(probe);
        readyForPair.erase(std::remove_if(readyForPair.begin(), readyForPair.end(),
                                          [](const std::vector<ActorInfo>& g) { return !MeetingGroupReady(g); }),
                           readyForPair.end());
        if (!readyForPair.empty()) {
            Log("Listen: preempting in-flight bark for ready pair (%zu group(s))", readyForPair.size());
            CancelActive();
            g_pending = Pending::None;
        }
    }
    if (g_pending != Pending::None && g_pending != Pending::Mic) return;
    if (g_sideId) return;
    std::uint64_t now = NowMs();
    if (g_listenMode) {
        if (LinesPlaying()) return;
        if (g_sceneRound > 0) {
            // Natural finish/continue is handled in CheckSceneCircle; here just breathe before the next cast.
            const bool combat = AnyNearbyCombat() || g_stickyListenCombat;
            const std::uint64_t gap = now + (combat ? Secs(6, 10) : Secs(2, 4));
            if (g_nextSceneAt < gap) g_nextSceneAt = gap;
            g_sceneGroup.clear();
            g_sceneRound = 0;
            return;
        }
        if (now < g_nextSceneAt) return;
        // Human circles when ready; otherwise solo bark (eyebots/creatures never join gather pairs).
        // Do not keep hammering listen_to_conversation when the only neighbor is a robot.
        // MeetingGroupReady (170) used to be required here. People standing in the same room
        // (within 700) then blocked barks and never reached SendScene, so nobody talked.
        // SendScene still starts in place when they are already within 170, and walks them
        // over when they are only in the same room.
        auto roomGroups = CollectCandidateGroups(now);
        if (!roomGroups.empty() || NearbyPairBlocksBarks()) {
            SendScene(Pending::Listen, "listen_to_conversation", false);
            return;
        }
        const bool soloBark = !NearbyPairBlocksBarks() && HasSingleNearbyBarkCandidate();
        if (soloBark) {
            if (now >= g_nextBarkAt) {
                // Short poll if nothing fired; kBarkCooldownMs still blocks re-bark after success.
                // Use ignoreCooldown=false so a played bark is not re-fired every kBarkRetryMs.
                g_nextBarkAt = now + kBarkRetryMs;
                if (!TryAmbientBark(false))
                    Log("Ambient bark: nearest speakable ready but dispatch failed (solo listen path)");
            }
            return;
        }
        if (now >= g_nextBarkAt) {
            g_nextBarkAt = now + kBarkRetryMs;
            if (TryAmbientBark(false)) return;
            Log("Listen idle: no human pair and no bark candidate");
        }
        return;
    }
    if (LinesPlaying()) return;
    if (now >= g_nextBarkAt) {
        g_nextBarkAt = now + kBarkRetryMs;
        if (TryAmbientBark(false)) return;
    }
}

void ConversationWatch() {
    if (!g_targetRef) return;
    ActorInfo t;
    if (!FindActor(g_targetRef, t) || t.dead || t.distance > 1400.0f) EndConversation(true);
}

void SyncEnvironment() {
    IpcSend(BasePayload("sync_environment") + ",\"player_data\":" + PlayerDataJson() + ",\"nearby_entities\":" + NearbyJson(1500.0f) +
           ",\"cell_objects\":" + CellObjectsJson(1500.0f) + "}");
}

void OnCellChanged() {
    g_groupErrorUntil = 0;
    // Walking across the open world into a named part of it is not leaving: a conversation the player walks away from
    // goes on, and the game's own 3D sound makes it quiet with distance (2026-12-07). A door, or another worldspace,
    // leaves the people talking behind.
    const void* place = PlayerPlacePtr();
    if (place && g_place && place == g_place) {
        Log("Cell changed within the same worldspace: conversations go on");
        return;
    }
    if (g_circle.request) DropSceneLines(g_circle.request);
    ReleaseGather();
    ReleaseHeldActors();
    AbandonWorldTalk("the player left");
    // A bark or scene asked for before the door is about people the player has left, on either slot (Megaton
    // 2026-12-07: Jenny Stahl's bark, asked for outside, played in The Brass Lantern through the desktop).
    const bool worldTalkPending = IsSceneKind(g_pending);
    if (worldTalkPending) Log("World talk req=%u dropped: the player left", g_requestId);
    if (g_targetRef || g_listenMode || !g_sceneGroup.empty() || worldTalkPending) EndConversation(true);
    g_sceneRound = 0;
    // Listen-in is the player's own switch: leaving a cell mid-conversation must not turn it off (it did, and
    // with it off the next cell change no longer cancelled world talk in flight).
    g_listenMode = g_listenWanted;
    std::uint64_t now = NowMs();
    g_nextBarkAt = now + kBarkFirstReadyMs;
}

// "icon:<name>|<label>" for the corner indicator (see presentation.cpp for the icons).
// While sneaking: icon only — any label fights the vanilla HIDDEN/DETECTED band.
// presentation.cpp StatusIconLabel also blanks labels while sneaking (defense in depth).
std::string Indicator(const char* icon, const std::string& label) {
    if (Sneaking(Player())) return std::string("icon:") + icon + "|";
    return std::string("icon:") + icon + "|" + label;
}

// Reads ai_health.json every 2 s. Changes are told once in the message corner; the persistent corner
// indicator shows what is still wrong.
void PollAiHealth() {
    const std::uint64_t now = NowMs();
    if (now < g_nextHealthPollMs) return;
    g_nextHealthPollMs = now + 2000;
    std::string raw;
    {
        std::ifstream in(GameRoot() + "Data\\FOSE\\Plugins\\Sentient\\ai_health.json");
        if (!in) {
            g_health.fresh = false;
            return;
        }
        std::stringstream ss;
        ss << in.rdbuf();
        raw = ss.str();
    }
    JsonValue v;
    if (!ParseJson(raw, v)) return;  // caught mid-write; the next poll reads it
    const double age = static_cast<double>(std::time(nullptr)) - v["updated"].Num();
    AiHealth h;
    h.fresh = age >= -5.0 && age <= 15.0;
    h.model = v["model"].Str();
    h.voice = v["voice"].Str();
    h.mic = v["mic"].Str();
    if (h.fresh && g_health.fresh) {
        if (h.model != g_health.model) {
            if (h.model == "ready") HudMessage("AI model ready.", 2.5f);
            else if (h.model == "down") HudMessage("AI model stopped answering - NPC replies are paused.", 4.0f);
        }
        if (h.voice != g_health.voice) {
            if (h.voice == "ready") HudMessage("NPC voices ready.", 2.5f);
            else if (h.voice == "down") HudMessage("NPC voices offline - lines show as subtitles.", 4.0f);
        }
        if (h.mic != g_health.mic && g_micMode) {
            if (h.mic == "ready") HudMessage("Speech recognition ready.", 2.5f);
            else if (h.mic == "down") HudMessage("Speech recognition offline - the mic cannot hear you.", 4.0f);
        }
    }
    if (h.fresh && !g_health.fresh) Log("AI health: model=%s voice=%s mic=%s", h.model.c_str(), h.voice.c_str(), h.mic.c_str());
    g_health = h;
    // Background AI work (the player character's personality growing, ...) is told once, while still fresh.
    const double eventId = v["event_id"].Num();
    if (eventId > 0.0 && eventId != g_seenEventId) {
        const double eventAge = static_cast<double>(std::time(nullptr)) - v["event_time"].Num();
        if (g_seenEventId >= 0.0 || eventAge <= 30.0) {
            if (eventAge <= 60.0 && !v["event"].Str().empty()) HudMessage(v["event"].Str(), 3.0f);
        }
        g_seenEventId = eventId;
    } else if (g_seenEventId < 0.0) {
        g_seenEventId = 0.0;
    }
}

// The label for the step the AI reported last for the request in flight ("" before the first report).
std::string ProgressIndicator(Pending kind) {
    if (g_progressRequest != g_requestId || g_progressStage.empty()) return std::string();
    const std::string& st = g_progressStage;
    const std::string& who = g_progressDetail;
    if (st == "hearing") return Indicator("hear", "Hearing you...");
    if (st == "transcribing") return Indicator("think", "Understanding what you said...");
    if (st == "player_line") return Indicator("think", "Writing your line...");
    if (st == "voicing_player") return Indicator("talk", "Voicing your line...");
    if (st == "npc_answer") return Indicator("think", who.empty() ? std::string("Waiting for an answer...") : who + " is answering...");
    if (st == "voicing_npc" || st == "voicing")
        return Indicator("talk", who.empty() ? std::string("Voicing the reply...") : "Voicing " + who + "...");
    (void)kind;
    return std::string();
}

void RefreshHudStatus(bool menuMode) {
    // A loading screen and a pause menu both report menu mode. Clearing the indicator there
    // blanked Listen-in in the middle of play whenever that flag flickered, and writing the
    // HUD during the load callback is what replaced the loading movie with a black screen.
    if (menuMode) return;
    PollAiHealth();
    if (NowMs() < g_groupErrorUntil && !IsPlayerTurn(g_pending) && !g_targetRef) {
        SetHudStatus(Indicator("error", GroupErrorHudLabel(g_groupError)));
        return;
    }
    if (!g_requested.empty() || !g_offered.empty()) {
        const bool req = !g_requested.empty();
        const std::string offer = std::string(req ? "[Request] " : "[Offer] ") +
                                  ItemNames(req ? g_requested : g_offered) + "  —  [" + KeyLabel('Y') +
                                  (req ? "] Give   [" : "] Accept   [") + KeyLabel('N') +
                                  (req ? "] Refuse" : "] Decline");
        // Below-subtitle status when standing. While sneaking, icon-only — leave HIDDEN/DETECTED alone.
        SetHudStatus(Sneaking(Player()) ? Indicator("talk", offer) : offer);
        return;
    }
    // Nothing works without the AI program: say so before anything else.
    if (IpcAiReachable() == 0 && !g_health.fresh) {
        SetHudStatus(Indicator("error", "AI offline - waiting for Sentient to start"));
        return;
    }
    if (g_health.fresh && g_health.model == "down") {
        SetHudStatus(Indicator("error", "AI model not answering - NPC replies paused"));
        return;
    }
    const std::string step = ProgressIndicator(g_pending);
    if (IsPlayerTurn(g_pending)) {
        if (!step.empty()) {
            SetHudStatus(step);
        } else if (g_pending == Pending::PlayerSpeak) {
            SetHudStatus(Indicator("think", "Writing your line..."));
        } else if (g_pending == Pending::Describe) {
            SetHudStatus(Indicator("think", "Looking around..."));
        } else {
            SetHudStatus(Indicator("think", (g_targetName.empty() ? std::string("They are") : g_targetName + " is") + " thinking..."));
        }
        return;
    }
    if (LinesPlaying()) {
        const std::string who = CurrentLineSpeaker();
        if (CurrentLineSilent() && g_health.fresh && (g_health.voice == "starting" || g_health.voice == "down")) {
            SetHudStatus(Indicator("wait", g_health.voice == "starting" ? "Voices warming up - subtitles only" : "Voices offline - subtitles only"));
        } else if (g_targetRef) {
            SetHudStatus(Indicator("talk", who.empty() ? "Talking with " + g_targetName : who + " is speaking"));
        } else {
            SetHudStatus(Indicator("listen", who.empty() ? std::string("Overhearing") : who));
        }
        return;
    }
    if (g_pending == Pending::Mic) {
        if (!step.empty()) {
            SetHudStatus(step);
        } else if (g_health.fresh && g_health.mic == "starting") {
            SetHudStatus(Indicator("wait", "Speech recognition starting..."));
        } else if (g_health.fresh && g_health.mic == "down") {
            SetHudStatus(Indicator("error", "Speech recognition offline"));
        } else {
            SetHudStatus(g_micReadyIcon ? Indicator("mic", g_targetRef ? "Listening - speak to " + g_targetName : std::string("Listening - speak now"))
                                        : std::string());
        }
        return;
    }
    if (g_pending == Pending::Listen) {
        SetHudStatus(Indicator("listen", "Listening"));
        return;
    }
    if (IsSceneKind(g_pending) || g_sideId != 0) {
        SetHudStatus(Indicator("listen", "Listening"));
        return;
    }
    if (g_gather.active) {
        SetHudStatus(Indicator("listen", "Gathering"));
        return;
    }
    if (g_micMode && g_listenAfterReply) {
        SetHudStatus(Indicator("mic", "Mic on - listening next"));
        return;
    }
    if (g_targetRef) {
        SetHudStatus(g_micMode ? Indicator("mic", "Mic on - talking with " + g_targetName) : Indicator("talk", "Talking with " + g_targetName));
        return;
    }
    if (g_listenMode) {
        SetHudStatus(Indicator("listen", "Listen-in"));
        return;
    }
    if (g_health.fresh && g_health.model == "starting") {
        SetHudStatus(Indicator("wait", "AI model loading..."));
        return;
    }
    if (g_health.fresh && g_health.voice == "starting") {
        SetHudStatus(Indicator("wait", "NPC voices warming up..."));
        return;
    }
    if (g_micMode && g_health.fresh && g_health.mic == "starting") {
        SetHudStatus(Indicator("wait", "Speech recognition starting..."));
        return;
    }
    SetHudStatus("");
}

bool CanTrack(const ActorInfo& actor) {
    return actor.ref && !actor.dead && !actor.creature && !Sleeping(actor.ref) && !InCombat(actor.ref);
}

bool CanTrackPartner(const ActorInfo& speaker, const ActorInfo& partner) {
    // FO3 performs a real LOS check only in a shared interior. Outside the helper is distance-only.
    return CanTrack(partner) && SameInteriorCell(speaker.ref, partner.ref) &&
           ActorDistance(speaker.ref, partner.ref) <= kTogetherUnits &&
           WithinHeadTurn(speaker.ref, partner.ref) && WithinHeadTurn(partner.ref, speaker.ref) &&
           HasLineOfSight(speaker.ref, partner.ref) && HasLineOfSight(partner.ref, speaker.ref);
}
}  // namespace

LineFate WorldLineFate(std::uint32_t refId, std::uint32_t sceneRequest) {
    // Dispatch already gated solo barks. Playback-time pair drops silence combat lines whose text already hit
    // the feed; peaceful idle still yields to a ready pair.
    if (!sceneRequest && NearbyPairBlocksBarks() && !AnyNearbyCombat()) {
        Log("Solo bark dropped at playback: nearby NPCs are together");
        return LineFate::Dropped;
    }
    if (sceneRequest && sceneRequest != g_circle.request) {
        Log("World talk line dropped at playback: stale scene req=%u active=%u", sceneRequest, g_circle.request);
        return LineFate::Dropped;
    }
    Hearing why = Hearing::Heard;
    const LineFate fate = SceneLineFate(refId, sceneRequest, why);
    if (fate == LineFate::Dropped) Log("World talk line dropped at playback: ref=%08X (%s)", refId, HearingText(why));
    return fate;
}

void BeginLineLook(std::uint32_t refId, bool toPlayer, std::uint32_t sceneRequest) {
    if (!refId || IsMenuMode() || (!toPlayer && !sceneRequest)) return;
    ActorInfo speaker;
    if (!FindActor(refId, speaker) || !CanTrack(speaker)) return;
    if (UsingFurniture(speaker.ref)) return;   // seated NPCs stay as they sit; only standing NPCs turn (user 2026-12-15)
    if (toPlayer) {
        if (refId != g_targetRef || !WithinHeadTurn(speaker.ref, Player())) return;
        if (Run(Ref(refId) + "Look 00000014")) g_lineLook = {refId, 0, 0, NowMs() + 250};
        return;
    }
    if (sceneRequest != g_sceneRequest || std::none_of(g_sceneGroup.begin(), g_sceneGroup.end(), [refId](const ActorInfo& a) {
            return a.refId == refId;
        })) return;
    const std::uint32_t previous = LastSpeakerRefId();
    std::uint32_t partnerRef = 0;
    float nearest = kTogetherUnits + 1.0f;
    for (const ActorInfo& member : g_sceneGroup) {
        if (member.refId == refId) continue;
        ActorInfo partner;
        if (!FindActor(member.refId, partner) || !CanTrackPartner(speaker, partner) || UsingFurniture(partner.ref)) continue;
        const float distance = ActorDistance(speaker.ref, partner.ref);
        if (partner.refId == previous || distance < nearest) {
            partnerRef = partner.refId;
            nearest = distance;
        }
        if (partner.refId == previous) break;
    }
    if (!partnerRef || !Run(Ref(refId) + "Look " + FormIdHex(partnerRef))) return;
    if (!Run(Ref(partnerRef) + "Look " + FormIdHex(refId))) {
        Run(Ref(refId) + "StopLook");
        return;
    }
    g_lineLook = {refId, partnerRef, sceneRequest, NowMs() + 250};
}

void EndLineLook(bool touchWorld) {
    const LineLook previous = g_lineLook;
    g_lineLook = {};
    if (!touchWorld || !previous.speaker) return;
    // StopLook copies the Look target into the engine's default head-track slot, where it stayed: heads turned
    // sideways as each line ended (the user, 2026-12-07). Each StopLook is followed by letting go of every target.
    // Anyone the conversation still holds keeps looking until it lets them go (LetGoOfLook).
    for (std::uint32_t id : {previous.speaker, previous.partner}) {
        if (!id) continue;
        if (HeldByUs(id)) {
            g_keptLook.insert(id);
            continue;
        }
        ActorInfo actor;
        if (FindActor(id, actor)) {
            Run(Ref(id) + "StopLook");
            ClampActorHeadTrack(actor.ref, true);
        }
    }
}

void TickLineLook() {
    const auto now = NowMs();
    if (!g_lineLook.speaker || now < g_lineLook.nextCheck) return;
    g_lineLook.nextCheck = now + 250;
    ActorInfo speaker, partner;
    if (!FindActor(g_lineLook.speaker, speaker) || !CanTrack(speaker)) {
        EndLineLook(true);
        return;
    }
    if (g_lineLook.partner) {
        if (g_lineLook.request != g_sceneRequest || !FindActor(g_lineLook.partner, partner) || !CanTrackPartner(speaker, partner))
            EndLineLook(true);
    } else if (g_lineLook.speaker != g_targetRef || !WithinHeadTurn(speaker.ref, Player())) {
        EndLineLook(true);
    }
}

void ControllerInit(ConsoleRunner runner) {
    g_console = runner;
    LoadConfig();
    AutoLaunchDaemonIfMissing();
    NpcVoiceInit(runner != nullptr);
    SetLineReporter(ReportLine);
    WorldEventSink sink;
    sink.record = [](const std::string& text) {
        IpcSend("{\"command\":\"record_event\",\"world_id\":" + JsonStr(g_worldId) + ",\"event\":" + JsonStr(text) + "}");
    };
    sink.recordDialogue = [](const DialogMenuLine& d) {
        IpcSend(BasePayload("record_dialogue") + ",\"npc\":" + JsonStr(d.speakerName) +
                ",\"npc_id\":" + JsonStr(FormIdHex(d.speakerBaseId)) +
                ",\"instance_id\":" + JsonStr(FormIdHex(d.speakerRefId)) +
                ",\"prompt\":" + JsonStr(d.prompt) + ",\"reply\":" + JsonStr(d.response) + "}");
    };
    sink.syncEnvironment = SyncEnvironment;
    sink.syncPose = [](const std::string& actorsJson) {
        IpcSendLatest("player_pose", BasePayload("player_pose") + ",\"pose\":" + PlayerPoseJson() + ",\"actors\":" + actorsJson + "}");
    };
    sink.onCellChanged = OnCellChanged;
    WorldEventsInit(sink);
    std::uint64_t now = NowMs();
    g_nextBarkAt = now + kBarkFirstReadyMs;
}

// Loading gate. FOSE's load callback fires at the start of a load, before the world exists, and the main loop keeps
// ticking through the main menu and loading screens. Touch nothing in the world (no reads, no script lines) until
// the player has been in a cell, out of menus, for 1.5 s; then send any pending load snapshot.
bool g_worldReady = false;
bool g_loadSnapshotPending = false;
std::string g_pendingCheckpoint;
std::uint64_t g_readySince = 0;

std::uint64_t g_nextHeartbeat = 0;
bool g_tokenHook=false, g_tokenNeedsInit=false, g_tokenReady=false;
bool g_tokenRotate=false, g_receiptPending=false, g_receiptAmbiguous=false;
char g_receiptName[260]={};
std::string g_tokenCurrent;
const char* kTokenGlobals[]={"SentMemTokenA","SentMemTokenB","SentMemTokenC"};
std::string ReadSaveToken() {
    std::uint32_t slot=0;
    if (!FindGlobalValue("SentSlot",&slot) || (slot&0xFFFFFFu)!=0x800u) return {};
    unsigned v[3]={};
    for (unsigned i=0;i<3;++i) {
        std::uint32_t id=0;
        float* f=FindGlobalValue(kTokenGlobals[i],&id);
        if (!f || id!=((slot&0xFF000000u)|(0x833u+i)) ||
            !std::isfinite(*f) || *f<1.0f || *f>16777215.0f || floorf(*f)!=*f) return {};
        v[i]=static_cast<unsigned>(*f);
    }
    char out[64]={}; snprintf(out,sizeof(out),"world_FO3Token_%06X%06X%06X",v[0],v[1],v[2]);
    return out;
}
void RotateSaveToken() {
    g_tokenReady=false; g_tokenRotate=false;
    std::uint32_t slot=0;
    if (!FindGlobalValue("SentSlot",&slot) || (slot&0xFFFFFFu)!=0x800u) { Log("Native token activation failed: SentSlot missing/id=%08X",slot); return; }
    for (unsigned i=0;i<3;++i) { std::uint32_t id=0; float* f=FindGlobalValue(kTokenGlobals[i],&id); Log("Native token activation: %s id=%08X expected=%08X",kTokenGlobals[i],id,(slot&0xFF000000u)|(0x833u+i)); if (!f || id!=((slot&0xFF000000u)|(0x833u+i))) return; }
    std::random_device rd;
    unsigned vals[3]={};
    for (unsigned i=0;i<3;++i) {
        vals[i]=1+rd()%16777215u;
        if (!Run(std::string("set ")+kTokenGlobals[i]+" to "+std::to_string(vals[i]))) return;
    }
    char expected[64]={}; snprintf(expected,sizeof(expected),"world_FO3Token_%06X%06X%06X",vals[0],vals[1],vals[2]);
    g_tokenCurrent=ReadSaveToken(); g_tokenReady=(g_tokenCurrent==expected);
    Log("Native token armed=%d token=%s",g_tokenReady?1:0,g_tokenCurrent.c_str());
}
bool ControllerNativeSaveReceipts() { return g_tokenHook; }
void ControllerSetSaveReceiptHook(bool active) {
    g_tokenHook=active; g_tokenNeedsInit=active; g_loadSnapshotPending=active;
}
void ControllerOnEngineSaveReceipt(const char* name) {
    if (!g_tokenHook) return;
    if (g_receiptPending) { g_receiptAmbiguous=true; return; }
    g_receiptPending=true;
    if (!name) { g_receiptAmbiguous=true; return; }
    unsigned i=0;
    for (; i+1<sizeof(g_receiptName) && name[i]; ++i) {
        if (static_cast<unsigned char>(name[i])<32) { g_receiptAmbiguous=true; return; }
        g_receiptName[i]=name[i];
    }
    if (i==0 || i+1==sizeof(g_receiptName)) { g_receiptAmbiguous=true; return; }
    g_receiptName[i]=0;
}
void ProcessNativeSaveReceipt() {
    if (!g_receiptPending) return;
    bool ambiguous=g_receiptAmbiguous;
    g_receiptPending=g_receiptAmbiguous=false;
    std::string token=ReadSaveToken(), name=g_receiptName;
    bool eligible=!ambiguous && g_tokenReady && token==g_tokenCurrent && g_worldReady &&
      !g_tokenNeedsInit && Player() && PlayerCellPtr() && g_pending==Pending::None &&
      !LinesPlaying() && ControllerHeldActors().empty() && ControllerWalkingActors().empty() && !name.empty();
    g_tokenReady=false; g_tokenRotate=true;
    if (!eligible) { Log("Native save receipt rejected: ambiguous or unsettled token/world"); return; }
    std::string next=token+"_session_"+Timestamp()+"_"+std::to_string(++g_saveSeq);
    IpcSend("{\"command\":\"save_game\",\"world_id\":"+JsonStr(token)+",\"parent_world_id\":"+JsonStr(g_worldId)+
        ",\"new_session_id\":"+JsonStr(next)+",\"save_id\":"+JsonStr(token)+",\"native_save_completion\":\"fo3_1_7_0_3\",\"native_save_name\":"+JsonStr(name)+
        ",\"active_cell\":"+JsonStr(CellName())+",\"weather\":"+JsonStr(WeatherText())+",\"game_time\":"+JsonStr(GameTimeText())+
        ",\"player_data\":"+PlayerDataJson()+",\"nearby_entities\":"+NearbyJson(1500.0f)+"}");
    Log("Native save completion %s token=%s session=%s",name.c_str(),token.c_str(),next.c_str());
    g_worldId=next;
}
void ResetNativeTokenForLoad() {
    if (!g_tokenHook) return;
    g_tokenReady=false; g_tokenNeedsInit=true; g_tokenRotate=false;
    g_receiptPending=g_receiptAmbiguous=false;
}


bool WorldSettled() {
    if (!Player() || !PlayerCellPtr() || IsMenuMode()) {
        g_readySince = 0;
        return false;
    }
    std::uint64_t now = NowMs();
    if (!g_readySince) g_readySince = now;
    return now - g_readySince >= 1500;
}

void SendLoadSnapshot() {
    std::string ts = Timestamp();
    std::string base = g_pendingCheckpoint.empty() ? "world_" + SafeId(PlayerName()) + "_" + ts : g_pendingCheckpoint;
    g_worldId = base + "_session_" + ts + "_" + std::to_string(++g_saveSeq);
    IpcSend("{\"command\":\"load_game\",\"world_id\":" + JsonStr(g_worldId) + ",\"parent_world_id\":" + JsonStr(base) + ",\"save_id\":" +
            JsonStr(base) + ",\"active_cell\":" + JsonStr(CellName()) + ",\"weather\":" + JsonStr(WeatherText()) + ",\"game_time\":" + JsonStr(GameTimeText()) +
            ",\"player_data\":" + PlayerDataJson() + ",\"nearby_entities\":" + NearbyJson(1500.0f) + "}");
    Log("Loaded checkpoint %s -> session %s", base.c_str(), g_worldId.c_str());
}

void ControllerFrame() {
    {
        // Vanilla greetings, idle chatter and random NPC talk stay muted only while Sentient is talking:
        // a direct conversation, a listen-in or radiant scene, a line playing, or a reply on its way.
        // An idle open mic that is only waiting for the player does not count.
        static bool s_prepared = false;
        if (g_worldReady && !s_prepared) { s_prepared = true; sentient_chatter::Prepare(&Log); }
        const bool sentientTalking = g_targetRef != 0 || g_sceneGroup.size() >= 2 || LinesPlaying() ||
                                     (g_pending != Pending::None && g_pending != Pending::Mic);
        sentient_chatter::SetMuted(g_worldReady && sentientTalking, &Log);
    }
    FlushLineReports();
    const bool micEdge = MicRisingEdge();
    std::uint64_t now = NowMs();
    if (now >= g_nextHeartbeat) {
        g_nextHeartbeat = now + 10000;
        Log("Heartbeat: world %s", g_worldReady ? "ready" : "not ready (loading or menu)");
    }
    if (!g_worldReady) {
        if (!WorldSettled()) return;
        g_worldReady = true;
        g_nextBarkAt = now + kBarkFirstReadyMs;
        Log("World ready: plugin active in %s", CellName().c_str());
        if (g_tokenHook && g_tokenNeedsInit) {
            std::string persisted=ReadSaveToken();
            if (g_pendingCheckpoint.empty() && !persisted.empty()) g_pendingCheckpoint=persisted;
            Log("Settled native load token=%s",persisted.c_str());
        }
        if (g_loadSnapshotPending) {
            g_loadSnapshotPending = false;
            SendLoadSnapshot();
        }
        if (g_tokenHook && g_tokenNeedsInit) { g_tokenNeedsInit=false; RotateSaveToken(); }
    }
    if (g_tokenHook) {
        ProcessNativeSaveReceipt();
        if (g_tokenRotate && Player() && PlayerCellPtr()) RotateSaveToken();
    }
    if (!PlayerCellPtr()) {  // cell transition: pause again until the world settles
        g_worldReady = false;
        g_readySince = 0;
        return;
    }
    RefreshGameplayConfig();
    bool menu = IsMenuMode();
    // A new cell ends the scene before a frame or line of the old cell is handled this frame.
    WorldEventsPollCell(menu);
    if (const void* place = PlayerPlacePtr()) g_place = place;
    IpcFrame f;
    while (IpcPoll(f)) HandleFrame(f);
    bool focus = GameHasFocus();
    RefreshHudStatus(menu);
    SetLinesPaused(IsPlayerTurn(g_pending));
    PresentationTick();
    WorldEventsTick(menu, focus);
    if (!Player()) return;
    if (!menu) {
        PollPendingWebChat();
        TESObjectREFR* look = CrosshairRef();
        ActorInfo lookInfo;
        if (look && IsLivingActor(look) && Describe(look, lookInfo) && lookInfo.refId != g_nameplateRef) {
            g_nameplateRef = lookInfo.refId;
            if (g_showActiveNpcName && CanActorSpeak(lookInfo)) HudMessage(DisplayActorName(lookInfo), 2.5f);
        } else if (!look) {
            g_nameplateRef = 0;
        }
        ConversationWatch();
        if (g_listenAfterReply && g_micMode && g_pending == Pending::None && !LinesPlaying()) {
            g_listenAfterReply = false;
            StartMicListen();
        }
        ReleaseConversationActorsTick(NowMs());
        // No world talk before the load snapshot names the world: a scene started while a save was still loading
        // went out as world "default", and the AI filed it, its names and its memories under world_Traveler
        // (2026-12-07: one Primm resident was "Norm Ingram" in the lines and "Vic Quinlan" everywhere else).
        if (g_worldReady) {
            SceneCircleTick();
            SceneTick();
            ConversationHeadsTick(NowMs());
        }
    }
    if (!focus || menu) {
        for (auto& kv : g_keyDown) kv.second = true;  // swallow keys held while a menu was open
        return;
    }
    if (Pressed('K')) OnTalk();
    if (micEdge) OnMic();
    if (Pressed('L')) OnListen();
    if (Pressed('O')) OnPlayerSpeak();
    if (Pressed('D')) OnDescribe();  // optional narrator key (HOTKEY_NARRATE), unbound by default
    if (Pressed('Y')) OnAcceptOrDecline(true);
    if (Pressed('N')) OnAcceptOrDecline(false);
}

std::string ControllerOnSave() {
    ++g_saveSeq;
    std::string ts = Timestamp();
    std::string frozen = "world_" + SafeId(PlayerName()) + "_" + ts + "_" + std::to_string(g_saveSeq);
    std::string next = frozen + "_session_" + ts;
    IpcSend("{\"command\":\"save_game\",\"world_id\":" + JsonStr(frozen) + ",\"parent_world_id\":" + JsonStr(g_worldId) +
            ",\"new_session_id\":" + JsonStr(next) + ",\"save_id\":" + JsonStr(frozen) + ",\"active_cell\":" + JsonStr(CellName()) +
            ",\"weather\":" + JsonStr(WeatherText()) + ",\"game_time\":" + JsonStr(GameTimeText()) + ",\"player_data\":" + PlayerDataJson() +
            ",\"nearby_entities\":" + NearbyJson(1500.0f) + "}");
    Log("Save checkpoint %s (continuing on %s)", frozen.c_str(), next.c_str());
    g_worldId = next;
    return frozen;
}

std::vector<std::uint32_t> ControllerHeldActors() {
    std::set<std::uint32_t> ids = g_pendingHoldRelease;
    ids.insert(g_heldActors.begin(), g_heldActors.end());
    if (g_directHold) ids.insert(g_directHold);
    return {ids.begin(), ids.end()};
}

std::vector<std::uint32_t> ControllerWalkingActors() {
    std::vector<std::uint32_t> ids(g_releaseTravel.begin(), g_releaseTravel.end());
    for (const GatherWalker& walker : g_gather.walkers)
        if (walker.issued) ids.push_back(walker.id);
    return ids;
}

void ControllerReleaseTravelAfterLoad(const std::vector<std::uint32_t>& ids) {
    g_releaseTravel.clear();
    g_releaseTravel.insert(ids.begin(), ids.end());
    g_nextReleaseCheck = 0;
}

void ControllerReleaseAfterLoad(const std::vector<std::uint32_t>& ids) {
    g_pendingHoldRelease = std::set<std::uint32_t>(ids.begin(), ids.end());
    g_nextReleaseCheck = 0;
    if (!ids.empty()) Log("The save had %u NPC(s) held by a conversation: releasing them once they are near",
                          static_cast<unsigned>(ids.size()));
}

void ControllerOnLoad(const std::string& savedCheckpointId) {
    g_lastFailedGatherPair = 0;
    g_groupErrorUntil = 0;
    ResetSceneCircle();
    g_sceneRestUntil.clear();
    g_stickyListenCast.clear();
    g_stickyListenUntil = 0;
    g_stickyListenCombat = false;
    g_nextSceneAt = 0;
    // Called at the START of loading a save: reset our own state only; the snapshot waits for the loading gate.
    Log("Save loading: plugin paused until the world is ready");
    g_heldActors.clear();  // no script lines while loading; the save itself says who is held (ControllerReleaseAfterLoad)
    g_turnTo.clear();
    g_keptLook.clear();
    AbandonWorldTalk("the player left");
    EndConversation(true, false);
    WorldEventsReset();
    g_worldReady = false;
    g_readySince = 0;
    ResetNativeTokenForLoad();
    g_pendingCheckpoint = savedCheckpointId;
    g_loadSnapshotPending = true;
}

void ControllerOnNewGame() {
    g_releaseTravel.clear();
    g_heldActors.clear();
    g_pendingHoldRelease.clear();
    g_lastFailedGatherPair = 0;
    g_groupErrorUntil = 0;
    ResetSceneCircle();
    g_sceneRestUntil.clear();
    g_stickyListenCast.clear();
    g_stickyListenUntil = 0;
    g_stickyListenCombat = false;
    g_nextSceneAt = 0;
    Log("New game or save without plugin data: plugin paused until the world is ready");
    AbandonWorldTalk("the player left");
    EndConversation(true, false);
    g_turnTo.clear();
    g_keptLook.clear();
    WorldEventsReset();
    g_worldReady = false;
    g_readySince = 0;
    g_worldId = "world_new_" + Timestamp();
    if (g_tokenHook) { ResetNativeTokenForLoad(); g_pendingCheckpoint.clear(); g_loadSnapshotPending=true; }
}

}  // namespace fo3ai


