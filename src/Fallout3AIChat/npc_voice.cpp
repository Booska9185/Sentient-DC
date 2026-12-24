#include <chrono>
#include "npc_voice.h"

#include <atomic>
#include <condition_variable>
#include <cstdio>
#include <cstring>
#include <deque>
#include <fstream>
#include <map>
#include <mutex>
#include <sstream>
#include <thread>

#include "GameObjects.h"
#include "common.h"
#include "game_state.h"
#include "json_lite.h"

namespace fo3ai {

namespace {

constexpr std::uint32_t kSlotCount = 16;
constexpr std::uint32_t kLocalInfoBase = 0x000810;  // Sentient.esp INFO records 0x..000810 - 0x..00081F
// How long the worker waits for a stable daemon .ogg/.lip pair before failing the ticket.
constexpr int kSourcePairWaitMs = 8000;

struct Job {
    std::uint32_t ticket = 0;
    std::uint32_t slot = 0;
    std::string srcBase;   // absolute path without extension
    std::string destDir;   // absolute voice-type folder with trailing backslash
    std::uint32_t modIndex = 0;
};

// Fallout 3's Cmd_SpeakSound_Execute (0x0053B7C0) calls the Actor vtable slot
// at 0x284 with this exact argument shape. The decompiled Actor method at that
// slot is the native speech/lip loader; it derives the .lip path from the OGG
// path and queues the actor's engine-owned playback and lip task.
struct SpeechLoadState {
    std::uint32_t value = 0xFFFFFFFFu;
    std::uint32_t flags = 0;
    std::uint32_t aux = 0;
};

using NativeSpeechLoadFn = void(__thiscall*)(
    void*, char*, SpeechLoadState*, std::uint32_t, std::uint32_t,
    std::uint32_t, std::uint32_t, std::uint32_t, std::uint32_t,
    std::uint32_t, std::uint32_t, std::uint32_t, std::uint32_t,
    std::uint32_t);
using HighProcessSpeechFn = void(__thiscall*)(void*, std::uint32_t);
using HighProcessSpeechFloatFn = void(__thiscall*)(void*, float);

constexpr std::size_t kActorSpeechLoadVtableSlot = 0x284 / sizeof(std::uintptr_t);
// Fallout3.exe 1.7.0.3 Actor::DoSpeechLoadLipFiles reads this byte from entry
// [esp+0x28] (stack argument 9). The branch at 0x0070EF95 takes the positioned
// path when the byte is 0 and the volume-only path when it is not.
constexpr std::uint32_t kSpeechMode3D = 0;
constexpr std::size_t kEngineSpeechPathLimit = 0x200;
constexpr std::size_t kHighProcessSpeechStartVtableSlot = 0x30C / sizeof(std::uintptr_t);
constexpr std::size_t kHighProcessSpeechFinishVtableSlot = 0x314 / sizeof(std::uintptr_t);
constexpr std::uintptr_t kLookupFormById = 0x00455190;

bool g_consoleAvailable = false;
std::map<std::string, std::string> g_voiceTypeEdid;        // 8-hex voice type form id -> editor id
std::map<std::string, std::string> g_voiceTypeByLocalOffset;  // 24-bit local form id -> unique editor id (DLC load-order fallback)
float* g_slotGlobal = nullptr;
std::uint32_t g_espModIndex = 0;
bool g_checked = false;
std::uint32_t g_nextTicket = 1;
std::uint32_t g_slotCursor = 0;
long long g_slotBusyUntilTick[kSlotCount] = {};

std::mutex g_lock;
std::condition_variable g_wake;
std::deque<Job> g_jobs;
std::map<std::uint32_t, SlotState> g_states;
std::map<std::uint32_t, std::uint32_t> g_ticketSlot;
std::map<std::uint32_t, Job> g_ticketJobs;
std::atomic<bool> g_running{false};

bool CopyOne(const std::string& from, const std::string& to) {
    if (CopyFileA(from.c_str(), to.c_str(), FALSE) != 0) return true;
    const DWORD error = GetLastError();
    Log("NPC voice: copy failed err=%lu from=%s to=%s", static_cast<unsigned long>(error), from.c_str(), to.c_str());
    return false;
}

void EnsureDir(const std::string& dir) {
    // Do not call CreateDirectoryA for the drive root (`C:\`).  Windows
    // reports that as ERROR_ACCESS_DENIED even though the root already exists,
    // which used to produce a false error for every generated voice ticket.
    if (dir.empty()) return;
    size_t start = 0;
    if (dir.size() >= 3 && dir[1] == ':' && dir[2] == '\\') start = 3;
    std::string partial = dir.substr(0, start);
    for (size_t i = start; i < dir.size(); ++i) {
        partial += dir[i];
        if (dir[i] != '\\') continue;
        while (partial.size() > start && partial.back() == '\\') partial.pop_back();
        if (!partial.empty() && !CreateDirectoryA(partial.c_str(), nullptr)) {
            const DWORD error = GetLastError();
            if (error != ERROR_ALREADY_EXISTS)
                Log("NPC voice: create directory failed err=%lu path=%s", static_cast<unsigned long>(error), partial.c_str());
        }
        partial += '\\';
    }
}

std::uint64_t FileBytes(const std::string& path) {
    WIN32_FILE_ATTRIBUTE_DATA data{};
    if (!GetFileAttributesExA(path.c_str(), GetFileExInfoStandard, &data)) return 0;
    ULARGE_INTEGER size{};
    size.LowPart = data.nFileSizeLow;
    size.HighPart = data.nFileSizeHigh;
    return size.QuadPart;
}

bool FileMatches(const std::string& path, std::uint64_t expectedBytes) {
    return expectedBytes > 0 && FileBytes(path) == expectedBytes;
}

void Work(const Job& job) {
    EnsureDir(job.destDir);
    // The current runtime evidence shows Sentient.esp at a non-zero load
    // index, while existing files use the local form ID. Publish both forms
    // until the FO3 voice resolver is independently verified.
    char local[16], runtime[16];
    std::snprintf(local, sizeof(local), "%08X", (kLocalInfoBase + job.slot) & 0x00FFFFFFu);
    std::snprintf(runtime, sizeof(runtime), "%08X", (job.modIndex << 24) | (kLocalInfoBase + job.slot));
    // Require the pair to keep the same, non-zero sizes for three polls before
    // handing it to the game; existence alone can expose a half-written file.
    std::uint64_t lastOggBytes = 0;
    std::uint64_t lastLipBytes = 0;
    int stablePolls = 0;
    bool sawOgg = false;
    bool sawLip = false;
    for (int waited = 0; waited < kSourcePairWaitMs; waited += 50) {
        WIN32_FILE_ATTRIBUTE_DATA ogg{}, lip{};
        const bool hasOgg = GetFileAttributesExA((job.srcBase + ".ogg").c_str(), GetFileExInfoStandard, &ogg) != 0;
        const bool hasLip = GetFileAttributesExA((job.srcBase + ".lip").c_str(), GetFileExInfoStandard, &lip) != 0;
        sawOgg = sawOgg || hasOgg;
        sawLip = sawLip || hasLip;
        if (hasOgg && hasLip) {
            ULARGE_INTEGER oggSize{};
            oggSize.LowPart = ogg.nFileSizeLow;
            oggSize.HighPart = ogg.nFileSizeHigh;
            ULARGE_INTEGER lipSize{};
            lipSize.LowPart = lip.nFileSizeLow;
            lipSize.HighPart = lip.nFileSizeHigh;
            const std::uint64_t oggBytes = oggSize.QuadPart;
            const std::uint64_t lipBytes = lipSize.QuadPart;
            if (oggBytes > 0 && lipBytes > 0) {
                if (oggBytes == lastOggBytes && lipBytes == lastLipBytes) ++stablePolls;
                else stablePolls = 1;
                lastOggBytes = oggBytes;
                lastLipBytes = lipBytes;
                if (stablePolls >= 3) {
                    Log("NPC voice: source pair ready ticket=%u ogg=%llu lip=%llu waited=%dms", job.ticket,
                        static_cast<unsigned long long>(oggBytes), static_cast<unsigned long long>(lipBytes), waited);
                    break;
                }
            } else {
                stablePolls = 0;
            }
        } else {
            stablePolls = 0;
            lastOggBytes = 0;
            lastLipBytes = 0;
        }
        Sleep(50);
    }
    if (stablePolls < 3) {
        Log("NPC voice ERROR: source pair not ready ticket=%u waited=%dms ogg=%s lip=%s; failing without Speakers-first race",
            job.ticket, kSourcePairWaitMs, sawOgg ? "seen" : "missing", sawLip ? "seen" : "missing");
        std::lock_guard<std::mutex> lk(g_lock);
        g_states[job.ticket] = SlotState::Failed;
        return;
    }
    bool ok = true;
    bool runtimeOk = true;
    Log("NPC voice: copying ticket=%u dir=%s", job.ticket, job.destDir.c_str());
    for (const char* ext : {".ogg", ".lip"}) {
        std::string src = job.srcBase + ext;
        if (GetFileAttributesA(src.c_str()) == INVALID_FILE_ATTRIBUTES) {
            ok = false;
            Log("NPC voice: missing %s", src.c_str());
            break;
        }
        const std::uint64_t sourceBytes = FileBytes(src);
        if (!sourceBytes) {
            Log("NPC voice ERROR: source file is empty ticket=%u path=%s", job.ticket, src.c_str());
            ok = false;
            continue;
        }
        // FO3 installations can resolve either the topic-only or the
        // quest-prefixed response name. Refresh both so an old generated line
        // cannot win while the new subtitle is already visible.
        for (const char* prefix : {"SentTopic_", "SentQ_SentTopic_"}) {
            const std::string localPath = job.destDir + prefix + local + "_1" + ext;
            const bool localCopied = CopyOne(src, localPath);
            ok = localCopied && FileMatches(localPath, sourceBytes) && ok;
            if (!localCopied || !FileMatches(localPath, sourceBytes))
                Log("NPC voice ERROR: local runtime file verification failed path=%s", localPath.c_str());
            if (job.modIndex) {
                const std::string runtimePath = job.destDir + prefix + runtime + "_1" + ext;
                const bool runtimeCopied = CopyOne(src, runtimePath);
                runtimeOk = runtimeCopied && FileMatches(runtimePath, sourceBytes) && runtimeOk;
                if (!runtimeCopied || !FileMatches(runtimePath, sourceBytes))
                    Log("NPC voice ERROR: loaded-form runtime file verification failed path=%s", runtimePath.c_str());
            }
        }
    }
    const bool ready = ok && (!job.modIndex || runtimeOk);
    Log("NPC voice: copy result ticket=%u local=%d runtime=%d ready=%d", job.ticket, ok ? 1 : 0, runtimeOk ? 1 : 0, ready ? 1 : 0);
    std::lock_guard<std::mutex> lk(g_lock);
    g_states[job.ticket] = ready ? SlotState::Ready : SlotState::Failed;
}

void WorkerMain() {
    while (g_running) {
        Job job;
        {
            std::unique_lock<std::mutex> lk(g_lock);
            g_wake.wait(lk, [] { return !g_jobs.empty() || !g_running; });
            if (!g_running) break;
            job = g_jobs.front();
            g_jobs.pop_front();
        }
        try {
            Work(job);
        } catch (...) {
            std::lock_guard<std::mutex> lk(g_lock);
            g_states[job.ticket] = SlotState::Failed;
        }
    }
}

void LoadVoiceTypes() {
    std::ifstream in(GameRoot() + "sentient_data\\esm_voice_types.json");
    if (!in) return;
    std::stringstream ss;
    ss << in.rdbuf();
    JsonValue v;
    if (!ParseJson(ss.str(), v)) return;
    std::map<std::string, int> localCounts;
    for (const auto& kv : v.fields) {
        std::string key = kv.first;
        for (char& c : key) c = static_cast<char>(toupper(static_cast<unsigned char>(c)));
        std::string edid = kv.second.Str();
        g_voiceTypeEdid[key] = edid;
        if (key.size() == 8) {
            std::string local = "00" + key.substr(2);
            ++localCounts[local];
            if (localCounts[local] == 1) g_voiceTypeByLocalOffset[local] = edid;
            else g_voiceTypeByLocalOffset.erase(local);
        }
    }
}

bool NativeSpeechLoad(const Job& job, std::uint32_t speakerRefId) {
    using LookupFormByIdFn = TESForm* (*)(std::uint32_t);
    auto lookup = reinterpret_cast<LookupFormByIdFn>(kLookupFormById);
    TESForm* form = nullptr;
    try {
        form = lookup(speakerRefId);
    } catch (...) {
        Log("NPC voice ERROR: FO3 LookupFormByID faulted ref=%08X", speakerRefId);
        return false;
    }
    if (!form || IsBadReadPtr(form, sizeof(TESObjectREFR)) ||
        (form->typeID != kFormType_ACHR && form->typeID != kFormType_ACRE)) {
        Log("NPC voice ERROR: native speech target is not a loaded FO3 actor ref=%08X", speakerRefId);
        return false;
    }

    auto* actor = reinterpret_cast<Actor*>(form);
    if (IsBadReadPtr(actor, sizeof(MobileObject)) || !actor->unk60 || IsBadReadPtr(actor->unk60, 8)) {
        Log("NPC voice ERROR: native speech target has no active FO3 high process ref=%08X", speakerRefId);
        return false;
    }
    if (!UsingFurniture(actor)) NpcVoiceCutDialogue(speakerRefId);

    char local[16], runtime[16];
    std::snprintf(local, sizeof(local), "%08X", kLocalInfoBase + job.slot);
    std::snprintf(runtime, sizeof(runtime), "%08X", (job.modIndex << 24) | (kLocalInfoBase + job.slot));

    std::string nativePath = job.destDir + "SentQ_SentTopic_" + runtime + "_1.ogg";
    if (!FileBytes(nativePath)) nativePath = job.destDir + "SentQ_SentTopic_" + local + "_1.ogg";
    if (!FileBytes(nativePath)) nativePath = job.destDir + "SentTopic_" + runtime + "_1.ogg";
    if (!FileBytes(nativePath)) nativePath = job.destDir + "SentTopic_" + local + "_1.ogg";
    if (!FileBytes(nativePath)) {
        Log("NPC voice ERROR: native speech OGG is absent ref=%08X", speakerRefId);
        return false;
    }
    {
        std::string lipPath = nativePath;
        const std::size_t dot = lipPath.find_last_of('.');
        if (dot != std::string::npos) lipPath.replace(dot, std::string::npos, ".lip");
        else lipPath += ".lip";
        if (!FileBytes(lipPath)) {
            Log("NPC voice ERROR: native speech LIP is absent ref=%08X path=%s", speakerRefId, lipPath.c_str());
            return false;
        }
    }

    const std::string root = GameRoot();
    if (nativePath.rfind(root, 0) == 0) nativePath.erase(0, root.size());
    for (char& c : nativePath) if (c == '/') c = '\\';
    // The loader's strcpy_s uses a 512-byte limit. A longer or empty path is the
    // invalid-parameter abort (plugin fast-fail 0xC0000409). Keep the Data\ prefix;
    // the engine's own dialogue path does too.
    if (nativePath.empty() || nativePath.size() >= kEngineSpeechPathLimit) {
        Log("NPC voice ERROR: speech path rejected len=%u limit=%u ref=%08X",
            static_cast<unsigned>(nativePath.size()), static_cast<unsigned>(kEngineSpeechPathLimit), speakerRefId);
        return false;
    }

    auto* actorVtable = *reinterpret_cast<std::uintptr_t**>(actor);
    if (!actorVtable || IsBadReadPtr(actorVtable + kActorSpeechLoadVtableSlot, sizeof(std::uintptr_t))) {
        Log("NPC voice ERROR: FO3 actor speech vtable is unreadable ref=%08X", speakerRefId);
        return false;
    }
    auto* processVtable = *reinterpret_cast<std::uintptr_t**>(actor->unk60);
    if (!processVtable ||
        IsBadReadPtr(processVtable + kHighProcessSpeechStartVtableSlot, sizeof(std::uintptr_t)) ||
        IsBadReadPtr(processVtable + kHighProcessSpeechFinishVtableSlot, sizeof(std::uintptr_t))) {
        Log("NPC voice ERROR: FO3 high-process speech vtable is unreadable ref=%08X", speakerRefId);
        return false;
    }

    // Own buffer, not the std::string storage. The loader only needs a readable
    // path, and a fixed 512-byte slot cannot walk off a short heap allocation.
    char pathBuf[kEngineSpeechPathLimit] = {};
    std::memcpy(pathBuf, nativePath.c_str(), nativePath.size());
    alignas(16) unsigned char stateBytes[64] = {};
    auto* state = reinterpret_cast<SpeechLoadState*>(stateBytes);
    state->value = 0xFFFFFFFFu;
    try {
        auto load = reinterpret_cast<NativeSpeechLoadFn>(actorVtable[kActorSpeechLoadVtableSlot]);
        load(actor, pathBuf, state, 0, 50, 0, 0, 0, 0, 0, kSpeechMode3D, 0, 1, 1);
    } catch (...) {
        Log("NPC voice ERROR: native FO3 speech/lip loader faulted ref=%08X path=%s", speakerRefId, nativePath.c_str());
        return false;
    }

    // Cmd_SpeakSound pops the float the loader leaves on the x87 stack and passes
    // it to high-process +0x314. Leaving it there overflows the 8-deep FPU stack.
    float spoken = 0.f;
    try {
        __asm { fstp dword ptr [spoken] }
        auto processStart = reinterpret_cast<HighProcessSpeechFn>(processVtable[kHighProcessSpeechStartVtableSlot]);
        auto processFinish = reinterpret_cast<HighProcessSpeechFloatFn>(processVtable[kHighProcessSpeechFinishVtableSlot]);
        processStart(actor->unk60, 1);
        processFinish(actor->unk60, spoken);
    } catch (...) {
        Log("NPC voice ERROR: high-process speech follow-up faulted ref=%08X", speakerRefId);
    }
    const bool assigned = state->value != 0xFFFFFFFFu;
    Log("NPC voice: native FO3 speech/lip loader returned ref=%08X handle=%08X mode=3d assigned=%s ogg=%s",
        speakerRefId, state->value, assigned ? "yes" : "no", nativePath.c_str());
    return assigned;
}

}  // namespace

void NpcVoiceInit(bool consoleAvailable) {
    g_consoleAvailable = consoleAvailable;
    LoadVoiceTypes();
    // Detached, like the IPC workers: a running thread left in a global std::thread aborts the game when it quits.
    if (!g_running.exchange(true)) std::thread(WorkerMain).detach();
    Log("NPC voice: %u voice types known, console %s", static_cast<unsigned>(g_voiceTypeEdid.size()),
        g_consoleAvailable ? "ok" : "missing");
}

void NpcVoiceStop() {
    if (!g_running.exchange(false)) return;
    g_wake.notify_all();
}

bool NpcVoiceAvailable() {
    if (!g_consoleAvailable) return false;
    if (!g_slotGlobal) {
        std::uint32_t fid = 0;
        g_slotGlobal = FindGlobalValue("SentSlot", &fid);
        if (g_slotGlobal) {
            g_espModIndex = fid >> 24;
            Log("NPC voice: Sentient.esp found at load index %02X; native speech dispatch enabled", g_espModIndex);
        } else if (!g_checked) {
            Log("NPC voice: Sentient.esp is not active; voices play through the speakers");
        }
        g_checked = true;
    }
    return g_slotGlobal != nullptr;
}

std::uint32_t NpcVoicePrepare(const std::string& audioFileRel, std::uint32_t voiceTypeId) {
    if (audioFileRel.empty() || !voiceTypeId || !NpcVoiceAvailable()) return 0;
    std::string edid;
    auto it = g_voiceTypeEdid.find(FormIdHex(voiceTypeId));
    if (it != g_voiceTypeEdid.end() && !it->second.empty()) {
        edid = it->second;
    } else {
        auto itLocal = g_voiceTypeByLocalOffset.find(FormIdHex(voiceTypeId & 0x00FFFFFF));
        if (itLocal != g_voiceTypeByLocalOffset.end()) edid = itLocal->second;
    }
    if (edid.empty()) return 0;
    std::string rel = audioFileRel;
    for (char& c : rel) c = (c == '/') ? '\\' : c;
    size_t dot = rel.find_last_of('.');
    if (dot != std::string::npos) rel = rel.substr(0, dot);
    Job job;
    job.ticket = g_nextTicket++;
    {
        std::lock_guard<std::mutex> lk(g_lock);
        const long long nowTick = std::chrono::duration_cast<std::chrono::milliseconds>(std::chrono::steady_clock::now().time_since_epoch()).count();
        std::uint32_t chosen = g_slotCursor % kSlotCount;
        for (std::uint32_t probe = 0; probe < kSlotCount; ++probe) {
            const std::uint32_t cand = (g_slotCursor + probe) % kSlotCount;
            if (nowTick >= g_slotBusyUntilTick[cand]) { chosen = cand; break; }
        }
        g_slotCursor = (chosen + 1) % kSlotCount;
        g_slotBusyUntilTick[chosen] = nowTick + 25000LL;
        job.slot = chosen;
    }
    job.srcBase = GameRoot() + "Data\\" + rel;
    job.destDir = GameRoot() + "Data\\Sound\\Voice\\Sentient.esp\\" + edid + "\\";
    job.modIndex = g_espModIndex;
    Log("NPC voice: prepared ticket=%u source=%s voice_type=%s dest=%s", job.ticket, job.srcBase.c_str(), edid.c_str(), job.destDir.c_str());
    {
        std::lock_guard<std::mutex> lk(g_lock);
        g_states[job.ticket] = SlotState::Pending;
        g_ticketSlot[job.ticket] = job.slot;
        g_ticketJobs[job.ticket] = job;
        g_jobs.push_back(job);
        if (g_states.size() > 256) g_states.erase(g_states.begin());
        if (g_ticketSlot.size() > 256) g_ticketSlot.erase(g_ticketSlot.begin());
        if (g_ticketJobs.size() > 256) g_ticketJobs.erase(g_ticketJobs.begin());
    }
    g_wake.notify_one();
    return job.ticket;
}

SlotState NpcVoiceState(std::uint32_t ticket) {
    std::lock_guard<std::mutex> lk(g_lock);
    auto it = g_states.find(ticket);
    return it == g_states.end() ? SlotState::Failed : it->second;
}

void NpcVoiceFail(std::uint32_t ticket, const char* reason) {
    if (!ticket) return;
    std::lock_guard<std::mutex> lk(g_lock);
    auto it = g_states.find(ticket);
    if (it == g_states.end() || it->second != SlotState::Pending) return;
    it->second = SlotState::Failed;
    Log("NPC voice: ticket=%u marked Failed (%s)", ticket, reason ? reason : "unspecified");
}

void NpcVoiceCutDialogue(std::uint32_t speakerRefId) {
    if (!speakerRefId) return;
    using LookupFormByIdFn = TESForm* (*)(std::uint32_t);
    auto lookup = reinterpret_cast<LookupFormByIdFn>(kLookupFormById);
    TESForm* form = nullptr;
    try {
        form = lookup(speakerRefId);
    } catch (...) {
        return;
    }
    if (!form || IsBadReadPtr(form, sizeof(TESObjectREFR))) return;
    if (form->typeID != kFormType_ACHR && form->typeID != kFormType_ACRE) return;
    auto* actor = reinterpret_cast<Actor*>(form);
    if (IsBadReadPtr(actor, sizeof(MobileObject)) || !actor->unk60) return;
    auto* table = *reinterpret_cast<std::uintptr_t**>(actor);
    constexpr std::size_t kStopDialogueSlot = 0x288 / sizeof(std::uintptr_t);
    if (!table || IsBadReadPtr(table + kStopDialogueSlot, sizeof(std::uintptr_t))) return;
    using StopFn = void(__thiscall*)(Actor*);
    try {
        reinterpret_cast<StopFn>(table[kStopDialogueSlot])(actor);
        Log("NPC voice: stopped vanilla dialogue ref=%08X", speakerRefId);
    } catch (...) {
        Log("NPC voice: StopDialogue faulted ref=%08X", speakerRefId);
    }
}

bool NpcVoiceSpeak(std::uint32_t ticket, std::uint32_t speakerRefId, bool toPlayer) {
    if (!g_slotGlobal || !g_consoleAvailable || !speakerRefId) return false;
    std::uint32_t slot = 0;
    Job job;
    {
        std::lock_guard<std::mutex> lk(g_lock);
        auto it = g_ticketSlot.find(ticket);
        if (it == g_ticketSlot.end()) return false;
        slot = it->second;
        auto jobIt = g_ticketJobs.find(ticket);
        if (jobIt == g_ticketJobs.end()) {
            Log("NPC voice ERROR: ticket=%u has no job record", ticket);
            return false;
        }
        job = jobIt->second;
    }
    char local[16], runtime[16];
    std::snprintf(local, sizeof(local), "%08X", kLocalInfoBase + job.slot);
    std::snprintf(runtime, sizeof(runtime), "%08X", (job.modIndex << 24) | (kLocalInfoBase + job.slot));
    // NativeSpeechLoad only needs one complete pair. Requiring every name form used to fail
    // Ready tickets into Speakers-instead-of-mouth even when a valid OGG/LIP existed.
    bool havePair = false;
    for (const char* prefix : {"SentQ_SentTopic_", "SentTopic_"}) {
        const std::string oggLocal = job.destDir + prefix + local + "_1.ogg";
        const std::string lipLocal = job.destDir + prefix + local + "_1.lip";
        if (FileBytes(oggLocal) && FileBytes(lipLocal)) {
            havePair = true;
            break;
        }
        if (job.modIndex) {
            const std::string oggRuntime = job.destDir + prefix + runtime + "_1.ogg";
            const std::string lipRuntime = job.destDir + prefix + runtime + "_1.lip";
            if (FileBytes(oggRuntime) && FileBytes(lipRuntime)) {
                havePair = true;
                break;
            }
        }
    }
    if (!havePair) {
        Log("NPC voice ERROR: no verified OGG/LIP pair before native load ticket=%u dir=%s", ticket, job.destDir.c_str());
        return false;
    }
    try {
        *g_slotGlobal = static_cast<float>(slot);
    } catch (...) {
        return false;
    }
    const bool native = NativeSpeechLoad(job, speakerRefId);
    Log(native ? "NPC voice: native FO3 OGG/LIP calls returned ticket=%u" :
                 "NPC voice ERROR: native FO3 OGG/LIP dispatch failed ticket=%u", ticket);
    return native;
}

}  // namespace fo3ai
