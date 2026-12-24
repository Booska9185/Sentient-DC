// Fallout3AIChat - FOSE plugin entry. Connects Fallout 3 1.7.0.3 to the Sentient daemon (main.py).

#include <cstdarg>
#include <cstdio>
#include <mutex>
#include <string>
#include <cstring>

#include "GameForms.h"
#include "GameObjects.h"
#include "PluginAPI.h"

#include "common.h"
#include "controller.h"
#include "ipc_client.h"

namespace fo3ai {

namespace {

std::mutex g_logLock;
PluginHandle g_handle = static_cast<PluginHandle>(kPluginHandle_Invalid);
FOSESerializationInterface* g_serial = nullptr;
bool g_hooked = false;
bool g_scriptRunner = false;
std::uintptr_t g_mainLoopTarget = addr::kMainLoopTarget;
constexpr UInt32 kRecordWorld = 'WRLD';
constexpr UInt32 kOpcodeBase = 0x2E00;  // co-save id only (see FOSEPlugin_Load)
constexpr UInt32 kRecordWalk = 'WALK';
constexpr UInt32 kRecordHeld = 'HELD';  // NPCs a conversation held when the game was saved

// thiscall engine functions, called through __fastcall with an unused EDX (same registers and stack cleanup).
using ThisCall0 = void(__fastcall*)(void* self, void* edx);
using ThisCallText = void(__fastcall*)(void* self, void* edx, const char* text);
using ThisCallRun = void(__fastcall*)(void* self, void* edx, void* context, UInt32 type, TESObjectREFR* ref);
using GetSingletonFn = void* (*)();

// First bytes of every engine function RunLine calls, read from Fallout3.exe 1.7.0.3. Checked on the first
// frame, after FOSE has applied its own patches; any difference disables the runner.
bool ScriptRunnerMatches() {
    struct Check {
        std::uintptr_t addr;
        unsigned char bytes[6];
    };
    static const Check kChecks[] = {
        {addr::kConsoleSingleton, {0xA1, 0x18, 0x5D, 0x07, 0x01, 0x85}},
        {addr::kScriptCtor, {0x56, 0x8B, 0xF1, 0xE8, 0x78, 0xF1}},
        {addr::kFormMarkTemporary, {0x56, 0x8B, 0xF1, 0xE8, 0xE8, 0xFE}},
        {addr::kScriptSetText, {0x55, 0x8B, 0xE9, 0x8B, 0x45, 0x2C}},
        {addr::kScriptRun, {0x6A, 0xFF, 0x68, 0xF8, 0x73, 0xC2}},
        {addr::kScriptDtor, {0x6A, 0xFF, 0x68, 0x0E, 0x69, 0xC3}},
    };
    for (const Check& c : kChecks) {
        const auto* live = reinterpret_cast<const unsigned char*>(c.addr);
        for (std::size_t i = 0; i < sizeof(c.bytes); ++i) {
            if (live[i] != c.bytes[i]) {
                Log("Script runner: %08X differs at byte %u (%02X, expected %02X)", static_cast<unsigned>(c.addr),
                    static_cast<unsigned>(i), live[i], c.bytes[i]);
                return false;
            }
        }
    }
    return true;
}

// Runs one script line the way the in-game console does: a temporary Script on the stack, its text set,
// compiled and run in the console's script context, then destroyed. Main thread only.
bool RunLine(const char* line, TESObjectREFR* target) {
    if (!g_scriptRunner || !line || !*line) return false;
    void* console = reinterpret_cast<GetSingletonFn>(addr::kConsoleSingleton)();
    if (!console) return false;
    void* context = *static_cast<void**>(console);
    if (!context) return false;
    alignas(8) unsigned char storage[sizeof(Script)] = {};
    auto* script = reinterpret_cast<Script*>(storage);
    reinterpret_cast<ThisCall0>(addr::kScriptCtor)(script, nullptr);
    reinterpret_cast<ThisCall0>(addr::kFormMarkTemporary)(script, nullptr);
    reinterpret_cast<ThisCallText>(addr::kScriptSetText)(script, nullptr, line);
    auto* interfaceManager = *reinterpret_cast<unsigned char**>(addr::kInterfaceManagerPtr);
    TESObjectREFR* ref = target;
    if (!ref && interfaceManager)
        ref = *reinterpret_cast<TESObjectREFR**>(interfaceManager + addr::kScriptRunRefOffset);
    reinterpret_cast<ThisCallRun>(addr::kScriptRun)(script, nullptr, context, 1, ref);
    // FO3's Script::Run returns void. It executes console bytecode only when compilation produced it.
    const bool compiled = script->info.dataLength != 0;
    reinterpret_cast<ThisCall0>(addr::kScriptDtor)(script, nullptr);
    return compiled;
}


constexpr std::uintptr_t kSaveSite=0x006CEB73;
std::uintptr_t g_saveReturn=0x006CEB78;
void __stdcall EngineSaveReceipt(const char* name) {
    try { ControllerOnEngineSaveReceipt(name); } catch (...) {}
}
__declspec(naked) void SaveReceiptHook() {
    __asm {
        pushad
        pushfd
        push ecx
        call EngineSaveReceipt
        popfd
        popad
        push 00E0E5E8h
        jmp g_saveReturn
    }
}
bool InstallSaveReceiptHook() {
    static const unsigned char original[]={0x8D,0x8C,0x24,0xBC,0,0,0,0x51,0x68,0xE8,0xE5,0xE0,0,0x52,0x89,0x44,0x24,0x5C,0xE8};
    auto* site=reinterpret_cast<unsigned char*>(kSaveSite);
    if (memcmp(site-8,original,sizeof(original))!=0 ||
        strcmp(reinterpret_cast<const char*>(0x00E0E5E8),"---Finished saving game: %s")!=0) return false;
    DWORD old=0;
    if (!VirtualProtect(site,5,PAGE_EXECUTE_READWRITE,&old)) return false;
    unsigned char bytes[5]={0xE9};
    std::int32_t rel=static_cast<std::int32_t>(reinterpret_cast<std::uintptr_t>(&SaveReceiptHook)-(kSaveSite+5));
    memcpy(bytes+1,&rel,4);
    memcpy(site,bytes,5);
    DWORD unused=0;
    VirtualProtect(site,5,old,&unused);
    FlushInstructionCache(GetCurrentProcess(),site,5);
    return true;
}
void OnFrame() {
    static bool initialized = false;
    if (!initialized) {
        initialized = true;
        g_scriptRunner = ScriptRunnerMatches();
        Log(g_scriptRunner ? "Script runner ready (the game's own console executor): actions and NPC voice enabled"
                           : "Script runner disabled: actions and NPC voice off");
        IpcStart();
        ControllerInit(g_scriptRunner ? RunLine : nullptr);
        bool tokenHook=g_scriptRunner && InstallSaveReceiptHook();
        ControllerSetSaveReceiptHook(tokenHook);
        Log("Native save-completion token hook: %s",tokenHook?"exact original bytes verified":"disabled; unsupported or already hooked");
        Log("First frame: IPC worker started");
    }
    try {
        ControllerFrame();
    } catch (...) {
        Log("ControllerFrame faulted");
    }
}

__declspec(naked) void MainLoopHook() {
    __asm {
        pushad
        pushfd
        call OnFrame
        popfd
        popad
        jmp g_mainLoopTarget
    }
}

bool InstallMainLoopHook() {
    auto* site = reinterpret_cast<unsigned char*>(addr::kMainLoopCallSite);
    if (site[0] != 0xE8) return false;
    std::int32_t rel = *reinterpret_cast<std::int32_t*>(site + 1);
    if (addr::kMainLoopCallSite + 5 + rel != addr::kMainLoopTarget) return false;  // not the 1.7.0.3 layout
    DWORD old = 0;
    if (!VirtualProtect(site, 5, PAGE_EXECUTE_READWRITE, &old)) return false;
    *reinterpret_cast<std::int32_t*>(site + 1) =
        static_cast<std::int32_t>(reinterpret_cast<std::uintptr_t>(&MainLoopHook) - (addr::kMainLoopCallSite + 5));
    VirtualProtect(site, 5, old, &old);
    FlushInstructionCache(GetCurrentProcess(), site, 5);
    return true;
}

// Every vanilla head mesh names the E mouth morph "Ee", but the engine's FaceGen name table asks for "Eee"
// (whole-name _stricmp), so the E shape never loads, in vanilla dialogue or ours. Pointing that one entry
// at "Ee" before any head loads lets the engine's own .lip playback use the morph the meshes already have.
const char kEeMorphName[] = "Ee";

bool FixFaceGenEeeName() {
    auto** slot = reinterpret_cast<const char**>(addr::kFaceGenEeeSlot);
    const char* cur = *slot;
    if (reinterpret_cast<std::uintptr_t>(cur) != addr::kFaceGenEeeName ||
        cur[0] != 'E' || cur[1] != 'e' || cur[2] != 'e' || cur[3] != '\0') {
        return false;  // not the vanilla 1.7.0.3 table
    }
    DWORD old = 0;
    if (!VirtualProtect(slot, sizeof(*slot), PAGE_READWRITE, &old)) return false;
    *slot = kEeMorphName;
    VirtualProtect(slot, sizeof(*slot), old, &old);
    return true;
}

void SaveCallback(void*) {
    if (ControllerNativeSaveReceipts()) return; // exact engine completion owns this checkpoint
    std::string checkpoint = ControllerOnSave();
    if (g_serial) g_serial->WriteRecord(kRecordWorld, 1, checkpoint.data(), static_cast<UInt32>(checkpoint.size()));
    const std::vector<std::uint32_t> held = ControllerHeldActors();
    if (g_serial && !held.empty())
        g_serial->WriteRecord(kRecordHeld, 1, held.data(), static_cast<UInt32>(held.size() * sizeof(std::uint32_t)));
    const auto walking = ControllerWalkingActors();
    if (g_serial && !walking.empty())
        g_serial->WriteRecord(kRecordWalk, 1, walking.data(), static_cast<UInt32>(walking.size() * sizeof(std::uint32_t)));
}

void LoadCallback(void*) {
    std::string checkpoint;
    std::vector<std::uint32_t> held, walking;
    UInt32 type = 0, version = 0, length = 0;
    while (g_serial && g_serial->GetNextRecordInfo(&type, &version, &length)) {
        if (type == kRecordWorld && length > 0 && length < 512) {
            std::string buf(length, '\0');
            g_serial->ReadRecordData(&buf[0], length);
            checkpoint = buf;
        } else if ((type == kRecordHeld || type == kRecordWalk) && length > 0 && length <= 1024 && length % sizeof(std::uint32_t) == 0) {
            std::vector<std::uint32_t> saved(length / sizeof(std::uint32_t));
            g_serial->ReadRecordData(saved.data(), length);
            for (std::uint32_t id : saved) {
                UInt32 now = 0;
                if (g_serial->ResolveRefID(id, &now) && now) (type == kRecordHeld ? held : walking).push_back(now);
            }
        }
    }
    ControllerOnLoad(checkpoint);
    ControllerReleaseAfterLoad(held);
    ControllerReleaseTravelAfterLoad(walking);
}

void NewGameCallback(void*) { ControllerOnNewGame(); }

}  // namespace

void Log(const char* fmt, ...) {
    char msg[1024];
    va_list args;
    va_start(args, fmt);
    vsnprintf(msg, sizeof(msg), fmt, args);
    va_end(args);
    std::lock_guard<std::mutex> lk(g_logLock);
    // In the game folder, not under Data\: through MO2's virtual Data folder the log writes were silently lost.
    std::string path = GameRoot() + "Fallout3AIChat.log";
    // One game session per log: the previous session moves to Fallout3AIChat.log.old, so the log never grows
    // without bound and the newest run is the whole file.
    static bool s_rotated = false;
    if (!s_rotated) {
        s_rotated = true;
        MoveFileExA(path.c_str(), (path + ".old").c_str(), MOVEFILE_REPLACE_EXISTING);
    }
    FILE* f = nullptr;
    if (fopen_s(&f, path.c_str(), "a") == 0 && f) {
        SYSTEMTIME st;
        GetLocalTime(&st);
        fprintf(f, "%04d-%02d-%02d %02d:%02d:%02d.%03d %s\n", st.wYear, st.wMonth, st.wDay, st.wHour, st.wMinute,
                st.wSecond, st.wMilliseconds, msg);
        fclose(f);
    }
}

std::string GameRoot() {
    static std::string root;
    if (root.empty()) {
        char path[MAX_PATH] = {};
        GetModuleFileNameA(nullptr, path, MAX_PATH);
        std::string p = path;
        root = p.substr(0, p.find_last_of("\\/") + 1);
    }
    return root;
}

std::uint64_t NowMs() {
    static std::uint64_t high = 0;
    static DWORD last = 0;
    DWORD now = GetTickCount();
    if (now < last) high += 0x100000000ULL;  // 49.7-day wrap
    last = now;
    return high + now;
}

}  // namespace fo3ai

extern "C" {

__declspec(dllexport) bool FOSEPlugin_Query(const FOSEInterface* fose, PluginInfo* info) {
    info->infoVersion = PluginInfo::kInfoVersion;
    info->name = "Fallout3AIChat";
    info->version = 1;
    if (fose->isEditor) return false;
    if (fose->runtimeVersion != fo3ai::kRuntime1703) {
        fo3ai::Log("Refusing to load: runtime %08X is not Fallout 3 1.7.0.3 (%08X)", fose->runtimeVersion, fo3ai::kRuntime1703);
        return false;
    }
    return true;
}

__declspec(dllexport) bool FOSEPlugin_Load(const FOSEInterface* fose) {
    using namespace fo3ai;
    Log("Fallout3AIChat loading (FOSE %08X, runtime %08X)", fose->foseVersion, fose->runtimeVersion);
    g_handle = fose->GetPluginHandle();
    // FOSE files a plugin's co-save data under its opcode base and skips the save callback of a plugin with none,
    // so without this no save ever kept its Sentient world and every load counted as a new game (new names, no
    // memories). No commands are registered: it is only an id.
    fose->SetOpcodeBase(kOpcodeBase);
    g_serial = static_cast<FOSESerializationInterface*>(fose->QueryInterface(kInterface_Serialization));
    if (g_serial) {
        g_serial->SetSaveCallback(g_handle, SaveCallback);
        g_serial->SetLoadCallback(g_handle, LoadCallback);
        g_serial->SetNewGameCallback(g_handle, NewGameCallback);
    } else {
        Log("Serialization interface unavailable: memories will not follow saves");
    }
    // On: point the FaceGen name table at the meshes' "Ee" morph so channel 5 can move a mouth.
    // voice_adapter.py looks for "FaceGen E morph fixed" to stop remapping the E channel.
    // The 2026-11-24 streak/terrain crash is the reason this stayed off; it is back on so the
    // engine loads the shape the heads already have. Lip weights are still clamped in fo3_lip.py.
    constexpr bool kFixFaceGenE = true;
    if constexpr (kFixFaceGenE) {
        Log(FixFaceGenEeeName() ? "FaceGen E morph fixed: engine now loads the meshes' \"Ee\" morph"
                                : "FaceGen E morph entry did not match 1.7.0.3; left unchanged");
    } else {
        Log("FaceGen E morph fix off (E shape comes from the .lip remap)");
    }
    g_hooked = InstallMainLoopHook();
    Log(g_hooked ? "Main loop hook installed at 0x006EEC86" : "Main loop call site did not match 1.7.0.3; plugin idle");
    return g_hooked;
}

}  // extern "C"


