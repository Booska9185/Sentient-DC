#pragma once
// Fallout3AIChat - shared declarations. Fallout3.exe 1.7.0.3 (FOSE runtime 0x01070030) only.
// Every engine address below was verified against the 1.7.0.3 decompile in decompiled\.
// The plugin refuses to patch anything if the bytes it expects differ.

#include <windows.h>
#include <cstdint>
#include <string>

namespace fo3ai {

constexpr std::uint32_t kRuntime1703 = 0x01070030;

namespace addr {
constexpr std::uintptr_t kPlayerPtr = 0x0107A104;           // PlayerCharacter**
constexpr std::uintptr_t kInterfaceManagerPtr = 0x01075B24; // InterfaceManager**; crosshairRef at +0x0FC
constexpr std::uintptr_t kQueueUIMessage = 0x0061B850;      // vault-boy toast; dialogue uses the HUD subtitle tiles below
// HUDMainMenu* written by Fallout3.exe 1.7.0.3 at 0x0064ECB0 after hud_main_menu.xml returns type 0x3EC.
// Subtitles rect is index 0x4F (byte 0x13C); its justify_center_text child is index 0x26 (byte 0x98).
// The function-index name on 0x0064ECB0 is a medium cross-game label. The tile stores are in this build.
// Gateway snapshot 9741783d3124032638bb0cda marks the fallout3 profile unapproved, so these stay local evidence.
constexpr std::uintptr_t kHUDMainMenuPtr = 0x010762B4;
constexpr std::uintptr_t kGetTileMenuByType = 0x00BEAF00;   // TileMenu* (__cdecl*)(int menuType) (0x00BEAF00)
constexpr std::uintptr_t kTileGetFloatValue = 0x00BECF40;   // float (__thiscall*)(Tile*, UInt32 valueID) (0x00BECF40)
constexpr std::uintptr_t kTileGetStringValue = 0x00BECF60;  // const char* (__thiscall*)(Tile*, UInt32 valueID) (0x00BECF60)
constexpr std::uintptr_t kTileSetFloatValue = 0x00BEE190;   // FOSE 1.7 GameTiles.h kTile_SetFloatAddr
constexpr std::uintptr_t kTileSetStringValue = 0x00BF11A0;  // FOSE 1.7 GameTiles.h kTile_SetStringAddr
constexpr std::uintptr_t kMenuAddTileFromTemplate = 0x00BFD250; // Tile* (__thiscall*)(Menu*, Tile* parent, const char* tmpl, UInt32)
constexpr std::uint32_t kTileValueX = 0x0FA1;
constexpr std::uint32_t kTileValueY = 0x0FA2;
constexpr std::uint32_t kTileValueVisible = 0x0FA3;
constexpr std::uint32_t kTileValueAlpha = 0x0FA9;           // 0.0f .. 255.0f in Fallout 3 UI tiles
constexpr std::uint32_t kTileValueWidth = 0x0FB1;
constexpr std::uint32_t kTileValueWrapWidth = 0x0FBA;
constexpr std::uint32_t kTileValueHeight = 0x0FB0;     // FOSE GameTiles.h trait id
constexpr std::uint32_t kTileValueString = 0x0FC4;
constexpr std::uint32_t kTileValueFilename = 0x0FCC;   // FOSE GameTiles.h trait id
constexpr std::uint32_t kTileValueSystemColor = 0x0FF4;
constexpr std::uint32_t kTileValueBrightness = 0x0FF5;
constexpr std::size_t kHudTileSubtitleText = 0x98;
constexpr std::size_t kHudTileSubtitleRect = 0x13C;
// DialogMenu singleton & active topic written in DialogMenu::HandleClick (0x0063EF10) and SetResponse (0x0063E730).
constexpr std::uintptr_t kDialogMenuPtr = 0x01076138;       // DialogMenu*; +0x38 = speaker text Tile*, +0x80 = speaker TESObjectREFR*
constexpr std::uintptr_t kDialogActiveTopicPtr = 0x01076140;// TESTopic* (TESForm*) selected by the player
// OSInputGlobals** for 1.7. fo3_names.csv row is high; the same gateway snapshot is review_required
// only because the profile is unapproved. Current DI keys are 256 bytes at +0x18F8 (bit 0x80 = down),
// cleared with the previous-state bytes in the input init. keyBinds[0x1C] is at +0x1B94 (FOSE 1.7 layout).
constexpr std::uintptr_t kOSInputGlobals = 0x011795C4;
constexpr std::size_t kCurrKeyStates = 0x18F8;
constexpr std::size_t kKeyBinds = 0x1B94;
constexpr std::size_t kMaxControlBinds = 0x1C;
constexpr std::uintptr_t kIsMenuMode = 0x00619160;          // UInt8(void); what the MenuMode script command reads
constexpr std::uintptr_t kEvalGetActorValue = 0x0050EF90;   // Cmd_GetActorValue_Eval(ref, av, unused, double*)
constexpr std::uintptr_t kEvalGetDisposition = 0x00510960;  // bool(TESObjectREFR*, TESObjectREFR* target, void*, double* out)
constexpr std::uintptr_t kDynamicCast = 0x00C0050A;         // void*(void*, UInt32, const void* fromRtti, const void* toRtti, UInt32)
constexpr std::uintptr_t kRttiTESForm = 0x00F46078;
constexpr std::uintptr_t kRttiTESFullName = 0x00F46134;
constexpr std::uintptr_t kMainLoopCallSite = 0x006EEC86;    // E8 call to the per-frame update in WinMain's loop
constexpr std::uintptr_t kMainLoopTarget = 0x006EDBE0;      // per-frame update (Alt+Tab check, then the frame)
constexpr std::uintptr_t kTESPtr = 0x0107A0D8;              // TES** (+0x08 = GridCellArray*, +0x34 = interior cell)
constexpr std::uintptr_t kSkyPtr = 0x01072F90;              // Sky*; +0x10 = current TESWeather*
// ProcessManager at 0x0107C0A0: the actors the engine runs AI for, all fully loaded and attached. High process is
// objects.data[beginOffsets[0] .. endOffsets[0]), the same range Cmd_KillAllActors_Execute (0x00531A10) walks.
constexpr std::uintptr_t kProcessObjects = 0x0107C0A8;      // MobileObject** (objects.data)
constexpr std::uintptr_t kProcessHighBegin = 0x0107C0B4;    // UInt32 beginOffsets[0]
constexpr std::uintptr_t kProcessHighEnd = 0x0107C0C4;      // UInt32 endOffsets[0]
// How the in-game console runs a typed line (its input handler 0x0062B620 makes exactly these calls). FOSE 1.2.2
// has no console interface ("not yet supported" in its source), so the plugin runs script lines this way.
constexpr std::uintptr_t kConsoleSingleton = 0x0062B5D0;    // ConsoleManager*(); +0x00 = its script context
constexpr std::uintptr_t kScriptCtor = 0x00517010;          // Script::Script() (thiscall); a Script is 0x54 bytes
constexpr std::uintptr_t kFormMarkTemporary = 0x004553B0;   // TESForm::MarkAsTemporary() (thiscall)
constexpr std::uintptr_t kScriptSetText = 0x00517450;       // Script::SetText(const char*) (thiscall)
constexpr std::uintptr_t kScriptRun = 0x00518D30;           // Script::Run(context, 1 = console, TESObjectREFR*) (thiscall)
constexpr std::size_t kScriptRunRefOffset = 0xF0;           // Console_RunScriptLine passes *(g_interfaceManager + 0xF0)
constexpr std::uintptr_t kScriptDtor = 0x00519960;          // Script::~Script() (thiscall)
constexpr std::uintptr_t kFaceGenEeeSlot = 0x00F65AB4;      // FaceGen name table 0x00F65A08, entry 43 (phoneme 5)
constexpr std::uintptr_t kFaceGenEeeName = 0x00DFBC58;      // its vanilla value: "Eee"
}  // namespace addr

constexpr std::uint32_t kAVHealth = 16;
constexpr std::uint32_t kAVKarma = 23;

void Log(const char* fmt, ...);
std::string GameRoot();          // folder containing Fallout3.exe, with trailing backslash
std::uint64_t NowMs();

}  // namespace fo3ai
