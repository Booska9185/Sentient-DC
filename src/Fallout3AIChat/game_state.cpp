#include "game_state.h"

#include <algorithm>
#include <cctype>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <fstream>
#include <map>
#include <set>
#include <sstream>

#include "GameForms.h"
#include "GameObjects.h"
#include "GameInterface.h"
#include "GameData.h"
#include "GameExtraData.h"
#include "GameMenus.h"

#include "common.h"
#include "json_lite.h"

namespace fo3ai {

namespace {
void AppendLiveCombatJson(std::string& j, TESObjectREFR* ref, bool isTeammate, double disposition);
}

namespace {

using DynamicCastFn = void* (*)(void*, UInt32, const void*, const void*, UInt32);
using MenuModeFn = UInt8 (*)();
using EvalAVFn = bool (*)(TESObjectREFR*, UInt32, void*, double*);
using EvalDispFn = bool (*)(TESObjectREFR*, TESObjectREFR*, void*, double*);
using Eval4Fn = bool (*)(TESObjectREFR*, void*, void*, double*);

constexpr std::uintptr_t kEvalMenuMode = 0x0050EE80;
constexpr std::uintptr_t kEvalIsInCombat = 0x005154E0;
constexpr std::uintptr_t kEvalIsWeaponOut = 0x00510E50;
constexpr std::uintptr_t kEvalIsSneaking = 0x00515270;
constexpr std::uintptr_t kEvalIsTalking = 0x00511490;
// Cmd_GetSleeping_Eval, Fallout3.exe 1.7.0.3, high confidence, reviewed (knowledge query 0x0050F930).
constexpr std::uintptr_t kEvalGetSleeping = 0x0050F930;
// Fallout3.exe 1.7.0.3 command table evaluator slots (GetSitting 0x109F, GetRestrained 0x10F4).
constexpr std::uintptr_t kEvalGetSitting = 0x0050F9D0;
constexpr std::uintptr_t kEvalGetRestrained = 0x00514CA0;
constexpr std::uintptr_t kEvalGetLevel = 0x00510AB0;
constexpr std::uintptr_t kEvalGetCurrentTime = 0x0050F250;
constexpr std::uintptr_t kEvalGetStage = 0x0050FC80;
constexpr std::uintptr_t kEvalHasPerk = 0x00513450;
constexpr std::uintptr_t kEvalGetPlayerTeammate = 0x005135E0;
constexpr std::uintptr_t kDataHandlerPtr = 0x0106CDCC;

struct ActorValueField {
    const char* name;
    UInt32 value;
};

// FOSE EActorVals codes, not Fallout3.esm AVIF form IDs.
constexpr ActorValueField kPlayerAttributes[] = {
    {"Strength", 5}, {"Perception", 6}, {"Endurance", 7}, {"Charisma", 8},
    {"Intelligence", 9}, {"Agility", 10}, {"Luck", 11},
};
constexpr ActorValueField kPlayerSkills[] = {
    {"Barter", 32}, {"Big Guns", 33}, {"Energy Weapons", 34}, {"Explosives", 35},
    {"Lockpick", 36}, {"Medicine", 37}, {"Melee Weapons", 38}, {"Repair", 39},
    {"Science", 40}, {"Small Guns", 41}, {"Sneak", 42}, {"Speech", 43},
    {"Throwing", 44}, {"Unarmed", 45},
};
constexpr ActorValueField kPlayerStats[] = {
    {"action_points", 12}, {"carry_weight", 13}, {"critical_chance", 14}, {"heal_rate", 15},
    {"melee_damage", 17}, {"damage_resistance", 18}, {"poison_resistance", 19},
    {"radiation_resistance", 20}, {"speed_multiplier", 21}, {"fatigue", 22}, {"experience", 24},
    {"head_condition", 25}, {"torso_condition", 26}, {"left_arm_condition", 27},
    {"right_arm_condition", 28}, {"left_leg_condition", 29}, {"right_leg_condition", 30},
    {"brain_condition", 31}, {"inventory_weight", 46}, {"detect_life_range", 51},
    {"fire_resistance", 52}, {"radiation", 54}, {"unarmed_damage", 56},
    {"energy_resistance", 60}, {"emp_resistance", 61}, {"crippled_limbs_ignored", 72},
};

std::map<std::string, std::string> g_itemFormByEdid;  // lowercase editor id -> 8-hex form id
std::map<std::string, std::string> g_itemEdidByHex;   // 8-hex uppercase form id -> editor id
std::map<std::string, std::string> g_voiceEdidByHex;  // 8-hex uppercase voice type id -> lowercase editor id
std::map<std::string, std::string> g_voiceEdidByLocal;// 00XXXXXX local voice type id -> lowercase editor id
std::string g_creatureSpeechMode = "all";

std::string SafeString(const char* text) {
    std::string out;
    try {
        if (text && !IsBadReadPtr(text, 1)) {
            for (int i = 0; i < 256 && text[i]; ++i) out += text[i];
        }
    } catch (...) {
        out.clear();
    }
    return out;
}

std::string ToLowerAscii(std::string s) {
    for (char& c : s) c = static_cast<char>(tolower(static_cast<unsigned char>(c)));
    return s;
}

const char* FullNameRaw(TESForm* form) {
    if (!form) return nullptr;
    try {
        auto cast = reinterpret_cast<DynamicCastFn>(addr::kDynamicCast);
        auto* full = static_cast<TESFullName*>(cast(form, 0, reinterpret_cast<const void*>(addr::kRttiTESForm),
                                                     reinterpret_cast<const void*>(addr::kRttiTESFullName), 0));
        return full ? full->name.m_data : nullptr;
    } catch (...) {
        return nullptr;
    }
}

std::string FullName(TESForm* form) { return SafeString(FullNameRaw(form)); }

double Eval(std::uintptr_t fn, TESObjectREFR* ref, void* arg, double fallback = 0.0) {
    double out = fallback;
    if (!ref) return fallback;
    try {
        reinterpret_cast<Eval4Fn>(fn)(ref, arg, &out, &out);
    } catch (...) {
        out = fallback;
    }
    return out;
}

double EvalActorValue(TESObjectREFR* ref, UInt32 av) {
    double out = 0.0;
    try {
        // Cmd_GetActorValue_Eval is (ref, av, unused, double*). The store is [esp+0x14] after the
        // actor-value getter returns with ret 4. Passing the result as the third argument left health
        // at 0 and wrote it through whatever was left on the stack.
        reinterpret_cast<EvalAVFn>(addr::kEvalGetActorValue)(ref, av, nullptr, &out);
    } catch (...) {
        out = 0.0;
    }
    return out;
}

bool TryEvalActorValue(TESObjectREFR* ref, UInt32 av, double& out) {
    if (!ref) return false;
    double value = 0.0;
    try {
        if (!reinterpret_cast<EvalAVFn>(addr::kEvalGetActorValue)(ref, av, nullptr, &value)) return false;
    } catch (...) {
        return false;
    }
    if (!std::isfinite(value)) return false;
    out = value;
    return true;
}

double EvalDisposition(TESObjectREFR* ref, TESObjectREFR* target) {
    double out = -1.0;
    try {
        reinterpret_cast<EvalDispFn>(addr::kEvalGetDisposition)(ref, target, nullptr, &out);
    } catch (...) {
        out = -1.0;
    }
    return out;
}

bool IsCarryableItemType(UInt8 t) {
    return t == kFormType_Weapon || t == kFormType_Armor || t == kFormType_Clothing || t == kFormType_Misc || t == kFormType_Book ||
           t == kFormType_Ammo || t == kFormType_AlchemyItem || t == kFormType_Key || t == kFormType_Note || t == kFormType_Ingredient;
}

// The item's real category, taken from its form type (the panel shelves by this, never by guessing from the name).
const char* ItemCategory(UInt8 t) {
    if (t == kFormType_Weapon) return "weapon";
    if (t == kFormType_Armor || t == kFormType_Clothing) return "apparel";
    if (t == kFormType_AlchemyItem || t == kFormType_Ingredient) return "aid";
    if (t == kFormType_Ammo) return "ammo";
    if (t == kFormType_Book) return "book";
    if (t == kFormType_Note) return "note";
    if (t == kFormType_Key) return "key";
    return "misc";
}

// Walk guards only: they stop a corrupt (looping) engine list from hanging the game. They are far above any real
// inventory, so every item the actor carries is read. They are not a limit on what is sent.
constexpr int kListWalkGuard = 1 << 20;

std::string BipedSlotName(TESForm* form) {
    if (!form) return "";
    try {
        if (form->typeID == kFormType_Weapon) return "weapon";
        UInt32 mask = 0;
        if (form->typeID == kFormType_Armor) mask = static_cast<TESObjectARMO*>(form)->bipedModel.partMask;
        else if (form->typeID == kFormType_Clothing) mask = static_cast<TESObjectCLOT*>(form)->bipedModel.partMask;
        else return "";
        if (mask & TESBipedModelForm::eSlot_PipBoy) return "pipboy";
        if (mask & TESBipedModelForm::eSlot_UpperBody) return "body";
        if (mask & (TESBipedModelForm::eSlot_Head | TESBipedModelForm::eSlot_Hair | TESBipedModelForm::eSlot_Hat |
                    TESBipedModelForm::eSlot_Headband))
            return "head";
        if (mask & (TESBipedModelForm::eSlot_Eyeglasses | TESBipedModelForm::eSlot_Mask)) return "face";
        if (mask & (TESBipedModelForm::eSlot_LeftHand | TESBipedModelForm::eSlot_RightHand)) return "hands";
        return "apparel";
    } catch (...) {
        return "";
    }
}

bool ExtraListHasWorn(const ExtraDataList* edl) {
    if (!edl) return false;
    try {
        BSExtraData* cur = edl->m_data;
        for (int n = 0; cur && n < 32; ++n, cur = cur->next) {
            if (cur->type == kExtraData_Worn || cur->type == kExtraData_WornLeft) return true;
        }
    } catch (...) {
    }
    return false;
}

BSExtraData* FindExtraByType(const ExtraDataList& list, UInt8 xType) {
    try {
        BSExtraData* cur = list.m_data;
        for (int n = 0; cur && n < 64; ++n, cur = cur->next) {
            if (cur->type == xType) return cur;
        }
    } catch (...) {
    }
    return nullptr;
}

struct FacEntry {
    TESFaction* faction = nullptr;
    int rank = 0;
};

// The ref's factions and its rank in each: the base form's list, then ExtraFactionChanges (rank < 0 = removed).
std::vector<FacEntry> CollectFactions(TESObjectREFR* ref) {
    std::vector<FacEntry> list;
    if (!ref) return list;
    try {
        auto upsert = [&](TESFaction* fac, SInt8 rank) {
            if (!fac || fac->typeID != kFormType_Faction) return;
            for (auto it = list.begin(); it != list.end(); ++it) {
                if (it->faction == fac) {
                    if (rank < 0) list.erase(it);
                    else it->rank = rank;
                    return;
                }
            }
            if (rank >= 0) list.push_back({fac, static_cast<int>(rank)});
        };
        TESForm* base = ref->baseForm;
        if (base && (base->typeID == kFormType_NPC || base->typeID == kFormType_Creature)) {
            auto* ab = static_cast<TESActorBase*>(base);
            int n = 0;
            for (auto it = ab->baseData.factionList.Begin(); !it.End() && n < 32; ++it, ++n) {
                TESActorBaseData::FactionListData* fd = it.Get();
                if (fd && fd->faction) upsert(fd->faction, static_cast<SInt8>(fd->rank));
            }
        }
        if (BSExtraData* ex = FindExtraByType(ref->extraDataList, kExtraData_FactionChanges)) {
            auto* changes = *reinterpret_cast<tList<TESActorBaseData::FactionListData>* const*>(
                reinterpret_cast<std::uintptr_t>(ex) + 0x0C);
            if (changes) {
                int n = 0;
                for (auto it = changes->Begin(); !it.End() && n < 32; ++it, ++n) {
                    TESActorBaseData::FactionListData* fd = it.Get();
                    if (fd && fd->faction) upsert(fd->faction, static_cast<SInt8>(fd->rank));
                }
            }
        }
    } catch (...) {
        list.clear();
    }
    return list;
}

std::string ReadFactionsJson(TESObjectREFR* ref, bool isPlayer, bool female, std::string& primaryOut) {
    primaryOut.clear();
    if (!ref) return "[]";
    std::vector<FacEntry> list = CollectFactions(ref);
    std::string out = "[";
    bool first = true;
    for (const FacEntry& fe : list) {
        try {
            TESFaction* fac = fe.faction;
            // Hidden factions are engine bookkeeping ("MS13 Can be Mezzed with
            // Mesmetron", crime tracking). Spoken aloud, NPCs treat them as gangs.
            if ((fac->factionFlags & TESFaction::kFlag_HiddenFromPC) != 0) continue;
            std::string facName = SafeString(fac->fullName.name.m_data);
            if (facName.empty()) continue;
            std::string rankName;
            int idx = 0;
            for (auto rit = fac->ranks.Begin(); !rit.End() && idx <= fe.rank && idx < 32; ++rit, ++idx) {
                if (idx == fe.rank) {
                    TESFaction::Rank* r = rit.Get();
                    if (r) {
                        if (female) rankName = SafeString(r->femaleName.m_data);
                        if (rankName.empty()) rankName = SafeString(r->name.m_data);
                    }
                    break;
                }
            }
            if (rankName.empty()) rankName = "Member";
            if (primaryOut.empty()) primaryOut = facName + " (" + rankName + ")";
            std::string fhex = FormIdHex(fac->refID);
            if (!first) out += ",";
            first = false;
            out += "{\"id\":" + JsonStr(fhex) + ",\"factionId\":" + JsonStr("0x" + fhex) + ",\"name\":" + JsonStr(facName) +
                   ",\"rank\":" + std::to_string(fe.rank) + ",\"rank_name\":" + JsonStr(rankName) + "}";
        } catch (...) {
        }
    }
    return out + "]";
}

BGSVoiceType* VoiceFromBaseData(TESActorBaseData& data) {
    BGSVoiceType* vt = nullptr;
    try {
        vt = data.GetVoiceType();
    } catch (...) {
        vt = nullptr;
    }
    if (!vt) {
        try {
            vt = data.voiceType;
        } catch (...) {
            vt = nullptr;
        }
    }
    return vt;
}

// Templated creatures often leave voiceType null on the instance and store it on creatureTemplate.
BGSVoiceType* VoiceFromCreature(TESCreature* cre) {
    for (int depth = 0; cre && depth < 8; ++depth) {
        if (BGSVoiceType* vt = VoiceFromBaseData(cre->baseData)) return vt;
        try {
            cre = cre->creatureTemplate;
        } catch (...) {
            break;
        }
    }
    return nullptr;
}

// Last-chance route for robots that still have no VTYP after template walk (e.g. odd levelled eyebots).
std::uint32_t GuessCreatureVoiceTypeId(const std::string& name, const std::string& race) {
    const std::string blob = ToLowerAscii(name + " " + race);
    struct Hint {
        const char* needle;
        std::uint32_t formId;
    };
    static const Hint kHints[] = {
        {"eyebot", 0x00040D41u},       // RobotEyebot
        {"ed-e", 0x00040D41u},
        {"ede", 0x00040D41u},
        {"mister handy", 0x00019FDCu},
        {"mr. handy", 0x00019FDCu},
        {"mr handy", 0x00019FDCu},
        {"mister gutsy", 0x00019FDDu},
        {"mr. gutsy", 0x00019FDDu},
        {"protectron", 0x00019FDAu},
        {"sentry", 0x00019FDBu},
        {"robobrain", 0x00019FDEu},
        {"liberty prime", 0x00078DFFu},
    };
    for (const Hint& h : kHints) {
        if (blob.find(h.needle) != std::string::npos) return h.formId;
    }
    return 0;
}

void ReadNpcData(TESForm* base, ActorInfo& out) {
    try {
        if (base->typeID == kFormType_NPC) {
            auto* npc = static_cast<TESNPC*>(base);
            out.female = (npc->baseData.flags & TESActorBaseData::kFlags_Female) != 0;
            out.race = FullName(reinterpret_cast<TESForm*>(npc->race.race));
            out.className = FullName(reinterpret_cast<TESForm*>(static_cast<std::uintptr_t>(npc->classID)));
            BGSVoiceType* vt = VoiceFromBaseData(npc->baseData);
            out.voiceTypeId = vt ? vt->refID : 0;
        } else if (base->typeID == kFormType_Creature) {
            auto* cre = static_cast<TESCreature*>(base);
            BGSVoiceType* vt = VoiceFromCreature(cre);
            out.voiceTypeId = vt ? vt->refID : 0;
            out.creature = true;
            if (!out.voiceTypeId) out.voiceTypeId = GuessCreatureVoiceTypeId(out.name, out.race);
        }
    } catch (...) {
    }
}

float DistanceTo(TESObjectREFR* a, TESObjectREFR* b) {
    if (!a || !b) return 0.0f;
    float dx = a->posX - b->posX, dy = a->posY - b->posY, dz = a->posZ - b->posZ;
    return std::sqrt(dx * dx + dy * dy + dz * dz);
}

std::string Num(double v) {
    char buf[32];
    std::snprintf(buf, sizeof(buf), "%.0f", v);
    return buf;
}

std::string ActorValuesJson(TESObjectREFR* ref, const ActorValueField* fields, std::size_t count) {
    static std::set<UInt32> loggedUnavailable;
    std::string json = "{";
    bool first = true;
    for (std::size_t i = 0; i < count; ++i) {
        double current = 0.0;
        if (!TryEvalActorValue(ref, fields[i].value, current)) {
            if (loggedUnavailable.insert(fields[i].value).second)
                Log("Unable to read player actor value %s (%u)", fields[i].name, fields[i].value);
            continue;
        }
        if (!first) json += ",";
        first = false;
        json += JsonStr(fields[i].name) + ":" + Num(current);
    }
    return json + "}";
}

// Every item the actor carries. No cap: the panel shows the whole inventory, and the prompt builders choose
// how much of it they put in front of the model.
std::string InventoryJson(const std::vector<InvItem>& items) {
    std::string j = "[";
    bool first = true;
    for (const InvItem& it : items) {
        if (!first) j += ",";
        first = false;
        j += "{\"id\":" + JsonStr(it.id) + ",\"recordId\":" + JsonStr(it.id) + ",\"formId\":" + JsonStr("0x" + FormIdHex(it.formId)) +
             ",\"name\":" + JsonStr(it.name) + ",\"type\":" + JsonStr(it.type) + ",\"count\":" + std::to_string(it.count) +
             ",\"quantity\":" + std::to_string(it.count) + ",\"equipped\":" + (it.equipped ? "true" : "false") + "}";
    }
    return j + "]";
}

std::string EquipmentJson(const std::vector<InvItem>& items) {
    std::string j = "[";
    bool first = true;
    for (const InvItem& it : items) {
        if (!it.equipped) continue;
        if (!first) j += ",";
        first = false;
        j += "{\"id\":" + JsonStr(it.id) + ",\"formId\":" + JsonStr("0x" + FormIdHex(it.formId)) + ",\"name\":" + JsonStr(it.name) +
             ",\"equipmentSlot\":" + JsonStr(it.slot) + "}";
    }
    return j + "]";
}

// Explicit combat grounding fields from the worn weapon (name + FO3 eWeaponType label). Never invents.
std::string EquippedWeaponFieldsJson(const std::vector<InvItem>& items) {
    for (const InvItem& it : items) {
        if (!it.equipped || it.type != "weapon" || it.name.empty()) continue;
        std::string out = ",\"equipped_weapon\":" + JsonStr(it.name) + ",\"equipped_weapon_id\":" + JsonStr(it.id);
        try {
            using LookupFormByIdFn = TESForm* (*)(std::uint32_t);
            TESForm* form = reinterpret_cast<LookupFormByIdFn>(0x00455190)(it.formId);
            if (form && form->typeID == kFormType_Weapon) {
                const auto* weap = static_cast<const TESObjectWEAP*>(form);
                const int code = static_cast<int>(weap->eWeaponType);
                const char* label = "unknown";
                switch (code) {
                    case TESObjectWEAP::kWeapType_HandToHandMelee: label = "unarmed_melee"; break;
                    case TESObjectWEAP::kWeapType_OneHandMelee:
                    case TESObjectWEAP::kWeapType_TwoHandMelee: label = "melee"; break;
                    case TESObjectWEAP::kWeapType_OneHandPistol:
                    case TESObjectWEAP::kWeapType_TwoHandRifle:
                    case TESObjectWEAP::kWeapType_TwoHandAutomatic: label = "ballistic"; break;
                    case TESObjectWEAP::kWeapType_OneHandPistolEnergy:
                    case TESObjectWEAP::kWeapType_TwoHandRifleEnergy: label = "energy"; break;
                    case TESObjectWEAP::kWeapType_TwoHandHandle: label = "heavy"; break;
                    case TESObjectWEAP::kWeapType_TwoHandLauncher: label = "launcher"; break;
                    case TESObjectWEAP::kWeapType_OneHandGrenade:
                    case TESObjectWEAP::kWeapType_OneHandMine:
                    case TESObjectWEAP::kWeapType_OneHandLunchboxMine: label = "explosive"; break;
                    default: break;
                }
                out += ",\"equipped_weapon_type\":" + JsonStr(label);
                out += ",\"equipped_weapon_type_code\":" + std::to_string(code);
            }
        } catch (...) {
        }
        return out;
    }
    return "";
}

std::string ActorJson(const ActorInfo& a, bool withPosition) {
    std::string j = "{\"id\":" + JsonStr(FormIdHex(a.baseId)) + ",\"refId\":" + JsonStr(FormIdHex(a.refId)) +
                    ",\"instance_id\":" + JsonStr(FormIdHex(a.refId)) + ",\"formId\":" + JsonStr("0x" + FormIdHex(a.baseId)) +
                    ",\"name\":" + JsonStr(a.name) +
                    ",\"type\":" + JsonStr(a.dead ? (a.creature ? "Dead Creature" : "Dead NPC") : (a.creature ? "Creature" : "NPC")) +
                    ",\"entityType\":" + JsonStr(a.creature ? "creature" : "npc") +
                    ",\"race\":" + JsonStr(a.race) + ",\"gender\":" + JsonStr(a.creature ? "" : (a.female ? "female" : "male")) +
                    ",\"class\":" + JsonStr(a.className) + ",\"faction\":" + JsonStr(a.primaryFaction) +
                    ",\"level\":" + std::to_string(a.level) + ",\"voice_type\":" + JsonStr(a.voiceTypeId ? FormIdHex(a.voiceTypeId) : "") +
                    ",\"stats\":{\"health\":{\"current\":" + Num(a.health) + "}}" +
                    ",\"isDead\":" + (a.dead ? "true" : "false") +
                    ",\"is_dead\":" + (a.dead ? "true" : "false") +
                    ",\"is_teammate\":" + (a.isTeammate ? "true" : "false");
    if (a.disposition >= 0) j += ",\"disposition\":" + Num(a.disposition);
    if (withPosition && a.ref) {
        j += ",\"position\":{\"x\":" + Num(a.ref->posX) + ",\"y\":" + Num(a.ref->posY) + ",\"z\":" + Num(a.ref->posZ) + "}";
        j += ",\"distance\":" + Num(a.distance) + ",\"proximity\":" + JsonStr(a.distance < 300 ? "close" : "vicinity");
        AppendLiveCombatJson(j, a.ref, a.isTeammate, a.disposition);
    }
    return j + "}";
}


}  // namespace

std::uint32_t FindFaction(TESObjectREFR* ref, const std::string& key, std::string& nameOut, int& rankOut) {
    rankOut = -1;
    std::string want = ToLowerAscii(key);
    if (want.rfind("0x", 0) == 0) want = want.substr(2);
    bool isHex = !want.empty() && want.size() <= 8 && want.find_first_not_of("0123456789abcdef") == std::string::npos;
    std::uint32_t wantId = isHex ? static_cast<std::uint32_t>(std::strtoul(want.c_str(), nullptr, 16)) : 0;
    for (const FacEntry& fe : CollectFactions(ref)) {
        try {
            std::string name = SafeString(fe.faction->fullName.name.m_data);
            if ((isHex && fe.faction->refID == wantId) || (!name.empty() && ToLowerAscii(name) == want)) {
                nameOut = name.empty() ? FormIdHex(fe.faction->refID) : name;
                rankOut = fe.rank;
                return fe.faction->refID;
            }
        } catch (...) {
        }
    }
    return 0;
}

std::string WeatherText() {
    // Fallout 3 weathers have no display names, so only editor IDs that state the weather are mapped
    // (from decompiled\esm\records.csv WTHR; the other 28 vanilla weathers report nothing rather than a guess).
    // Fallout3.esm entries match the full FormID; DLC entries match the low 24 bits, since their load-order byte varies.
    struct Weather {
        std::uint32_t id;
        bool base;
        const char* word;
    };
    static const Weather kWeathers[] = {
        {0x0001E3F0, true, "overcast"},  // GNRRoofOvercast01
        {0x0001D776, true, "cloudy"},  // MegatonCloudy01
        {0x00017906, true, "cloudy"},  // SuburbanCloudy
        {0x0002BF97, true, "clear"},  // TranquilityClear
        {0x000154E5, true, "overcast"},  // UrbanOvercast
        {0x00022BD5, true, "overcast"},  // UrbanOvercast01Intro01
        {0x00064609, true, "clear"},  // WastelandClear
        {0x00054E12, true, "clear"},  // WastelandClearMegaton
        {0x000B419E, true, "clear"},  // WastelandClearNoLighting
        {0x00059869, true, "cloudy"},  // gUrbanCloudy01
        {0x0005CF9C, true, "clear"},  // gWastelandClear01
        {0x0005C8BD, true, "cloudy"},  // gWastelandCloudy
        {0x000022E4, false, "clear"},  // DLC02AnchWthrClear01 (Anchorage.esm)
        {0x000097E9, false, "pre-dawn"},  // DLC02AnchWthrPreDawn (Anchorage.esm)
        {0x0000C3F0, false, "pre-dawn"},  // DLC02AnchWthrPreDawn02 (Anchorage.esm)
        {0x00005589, false, "dark"},  // DLC03CitadelDarkOutWthr (BrokenSteel.esm)
        {0x00002868, false, "dark"},  // DLC03CitadelDarkWthr (BrokenSteel.esm)
    };
    try {
        // Sky::GetSingleton (0x0043C230) keeps Sky at 0x01072F90; Sky+0x10 is the current weather, the same field
        // Cmd_GetIsCurrentWeather_Eval (0x00514A90) compares against.
        auto* sky = *reinterpret_cast<const std::uint8_t* const*>(addr::kSkyPtr);
        if (!sky) return "";
        auto* weather = *reinterpret_cast<TESForm* const*>(sky + 0x10);
        if (!weather || weather->typeID != kFormType_Weather) return "";
        std::uint32_t id = weather->refID;
        for (const Weather& w : kWeathers) {
            if (w.base ? id == w.id : ((id >> 24) != 0 && (id & 0x00FFFFFFU) == w.id)) return w.word;
        }
    } catch (...) {
    }
    return "";
}

void GameStateInit() {
    if (g_itemFormByEdid.empty()) {
        std::ifstream items(GameRoot() + "sentient_data\\esm_item_ids.json");
        if (items) {
            std::stringstream ss;
            ss << items.rdbuf();
            JsonValue v;
            if (ParseJson(ss.str(), v)) {
                for (const auto& kv : v.fields) {
                    std::string edid = kv.second.Str();
                    std::string hex = kv.first;
                    for (char& c : hex) c = static_cast<char>(toupper(static_cast<unsigned char>(c)));
                    if (!edid.empty() && !hex.empty()) {
                        g_itemFormByEdid[ToLowerAscii(edid)] = ToLowerAscii(hex);
                        g_itemEdidByHex[hex] = edid;
                    }
                }
            }
        }
    }
    if (g_voiceEdidByHex.empty()) {
        std::ifstream voices(GameRoot() + "sentient_data\\esm_voice_types.json");
        if (voices) {
            std::stringstream ss;
            ss << voices.rdbuf();
            JsonValue v;
            if (ParseJson(ss.str(), v)) {
                for (const auto& kv : v.fields) {
                    std::string hex = kv.first;
                    for (char& c : hex) c = static_cast<char>(toupper(static_cast<unsigned char>(c)));
                    std::string edidLow = ToLowerAscii(kv.second.Str());
                    if (!hex.empty() && !edidLow.empty()) {
                        g_voiceEdidByHex[hex] = edidLow;
                        if (hex.size() == 8) g_voiceEdidByLocal["00" + hex.substr(2)] = edidLow;
                    }
                }
            }
        }
    }
}

void SetCreatureSpeechMode(const std::string& mode) {
    std::string low = ToLowerAscii(mode);
    if (low == "all" || low == "sentient" || low == "none") g_creatureSpeechMode = low;
}

std::string LookupItemFormId(const std::string& idOrHex) {
    std::string low = ToLowerAscii(idOrHex);
    if (low == "caps001" || low == "gold_001") return "0000000f";
    if (low.rfind("0x", 0) == 0) low = low.substr(2);
    bool hex = !low.empty() && low.size() <= 8 && low.find_first_not_of("0123456789abcdef") == std::string::npos;
    if (hex) return low;
    auto it = g_itemFormByEdid.find(low);
    return it == g_itemFormByEdid.end() ? "" : it->second;
}

std::string LookupItemEditorId(std::uint32_t formId) {
    std::string hex = FormIdHex(formId);
    auto it = g_itemEdidByHex.find(hex);
    if (it != g_itemEdidByHex.end() && !it->second.empty()) return it->second;
    std::string localHex = FormIdHex(formId & 0x00FFFFFFU);
    auto itLocal = g_itemEdidByHex.find(localHex);
    if (itLocal != g_itemEdidByHex.end() && !itLocal->second.empty()) return itLocal->second;
    return hex;
}

std::string FormIdHex(std::uint32_t id) {
    char buf[16];
    std::snprintf(buf, sizeof(buf), "%08X", id);
    return buf;
}

TESObjectREFR* Player() {
    try {
        return *reinterpret_cast<TESObjectREFR**>(addr::kPlayerPtr);
    } catch (...) {
        return nullptr;
    }
}

TESObjectREFR* CrosshairRef() {
    try {
        auto* im = *reinterpret_cast<InterfaceManager**>(addr::kInterfaceManagerPtr);
        return im ? im->crosshairRef : nullptr;
    } catch (...) {
        return nullptr;
    }
}

bool IsMenuMode() {
    try {
        return reinterpret_cast<MenuModeFn>(addr::kIsMenuMode)() != 0;
    } catch (...) {
        return true;
    }
}

bool IsMenuOpen(std::uint32_t menuType) {
    double out = 0.0;
    try {
        reinterpret_cast<Eval4Fn>(kEvalMenuMode)(nullptr, reinterpret_cast<void*>(static_cast<std::uintptr_t>(menuType)), &out, &out);
    } catch (...) {
        return false;
    }
    return out != 0.0;
}

bool IsLivingActor(TESObjectREFR* ref) {
    if (!ref || ref == Player()) return false;
    try {
        if (ref->typeID != kFormType_ACHR && ref->typeID != kFormType_ACRE) return false;
    } catch (...) {
        return false;
    }
    return EvalActorValue(ref, kAVHealth) > 0.0;
}

bool Describe(TESObjectREFR* ref, ActorInfo& out) {
    out = ActorInfo{};
    if (!ref) return false;
    TESForm* base = nullptr;
    try {
        out.ref = ref;
        out.refId = ref->refID;
        out.x = ref->posX;
        out.y = ref->posY;
        out.z = ref->posZ;
        base = ref->baseForm;
        out.baseId = base ? base->refID : 0;
    } catch (...) {
        return false;
    }
    if (!base) return false;
    out.name = FullName(base);
    ReadNpcData(base, out);
    if (out.name.empty()) out.name = out.creature ? "Creature" : "Wastelander";
    out.health = EvalActorValue(ref, kAVHealth);
    out.dead = out.health <= 0.0;
    out.isTeammate = !out.dead && ref != Player() && Eval(kEvalGetPlayerTeammate, ref, nullptr) > 0.5;
    out.disposition = EvalDisposition(ref, Player());
    out.distance = DistanceTo(ref, Player());
    out.level = (std::max)(1, static_cast<int>(Eval(kEvalGetLevel, ref, nullptr)));
    ReadFactionsJson(ref, ref == Player(), out.female, out.primaryFaction);
    return true;
}

std::vector<InvItem> ActorItems(TESObjectREFR* ref) {
    std::vector<InvItem> out;
    if (!ref) return out;
    std::map<TESForm*, int> baseCounts;
    std::set<TESForm*> visited;
    try {
        TESForm* base = ref->baseForm;
        if (base && (base->typeID == kFormType_NPC || base->typeID == kFormType_Creature)) {
            auto* ab = static_cast<TESActorBase*>(base);
            int n = 0;
            for (auto it = ab->container.formCountList.Begin(); !it.End() && n < kListWalkGuard; ++it, ++n) {
                TESContainer::FormCount* fc = it.Get();
                if (fc && fc->form && fc->count > 0 && IsCarryableItemType(fc->form->typeID)) baseCounts[fc->form] += fc->count;
            }
        }
        auto appendItem = [&](TESForm* form, int count, bool equipped) {
            if (!form || count <= 0 || !IsCarryableItemType(form->typeID)) return;
            std::string name = FullName(form);
            if (name.empty() && (form->refID & 0x00FFFFFFU) == 0x0000000FU) name = "Bottle Caps";
            if (name.empty()) return;
            InvItem item;
            item.formId = form->refID;
            item.id = LookupItemEditorId(form->refID);
            item.name = name;
            item.count = count;
            item.equipped = equipped;
            item.type = ItemCategory(form->typeID);
            if (equipped) item.slot = BipedSlotName(form);
            out.push_back(std::move(item));
        };
        if (BSExtraData* ex = FindExtraByType(ref->extraDataList, kExtraData_ContainerChanges)) {
            auto* ecc = static_cast<ExtraContainerChanges*>(ex);
            if (ecc->data && ecc->data->objList) {
                int n = 0;
                for (auto it = ecc->data->objList->Begin(); !it.End() && n < kListWalkGuard; ++it, ++n) {
                    ExtraContainerChanges::EntryData* entry = it.Get();
                    if (!entry || !entry->type) continue;
                    visited.insert(entry->type);
                    int baseCount = 0;
                    if (auto bi = baseCounts.find(entry->type); bi != baseCounts.end()) baseCount = bi->second;
                    bool worn = false;
                    if (entry->extendData) {
                        int k = 0;
                        for (auto eit = entry->extendData->Begin(); !eit.End() && k < kListWalkGuard; ++eit, ++k) {
                            if (ExtraListHasWorn(eit.Get())) {
                                worn = true;
                                break;
                            }
                        }
                    }
                    int total = (baseCount == 0 && entry->countDelta == 0) ? 1 : (baseCount + entry->countDelta);
                    appendItem(entry->type, total, worn);
                }
            }
        }
        for (const auto& kv : baseCounts) {
            if (kv.second > 0 && visited.find(kv.first) == visited.end()) appendItem(kv.first, kv.second, false);
        }
    } catch (...) {
    }
    std::sort(out.begin(), out.end(), [](const InvItem& a, const InvItem& b) {
        bool aCaps = (a.formId & 0x00FFFFFFU) == 0x0000000FU;
        bool bCaps = (b.formId & 0x00FFFFFFU) == 0x0000000FU;
        if (aCaps != bCaps) return aCaps;
        if (a.equipped != b.equipped) return a.equipped;
        return a.formId < b.formId;
    });
    return out;
}

std::vector<ActorInfo> LoadedActors() {
    std::vector<ActorInfo> out;
    TESObjectREFR* player = Player();
    if (!player) return out;
    try {
        // Only the engine's own high-process actors (fully loaded, attached, AI running).
        auto* objects = *reinterpret_cast<TESObjectREFR* const* const*>(addr::kProcessObjects);
        std::uint32_t begin = *reinterpret_cast<const std::uint32_t*>(addr::kProcessHighBegin);
        std::uint32_t end = *reinterpret_cast<const std::uint32_t*>(addr::kProcessHighEnd);
        if (objects && begin <= end && end <= 4096) {
            for (std::uint32_t i = begin; i < end; ++i) {
                TESObjectREFR* ref = objects[i];
                if (!ref || ref == player) continue;
                if (ref->typeID != kFormType_ACHR && ref->typeID != kFormType_ACRE) continue;
                ActorInfo info;
                if (Describe(ref, info) && !info.dead) out.push_back(std::move(info));
            }
        }
    } catch (...) {
    }
    std::sort(out.begin(), out.end(), [](const ActorInfo& a, const ActorInfo& b) { return a.distance < b.distance; });
    return out;
}

std::vector<ActorInfo> NearbyActors(float radius, std::size_t limit) {
    std::vector<ActorInfo> out = LoadedActors();
    out.erase(std::remove_if(out.begin(), out.end(), [radius](const ActorInfo& actor) {
        return actor.distance > radius;
    }), out.end());
    if (limit && out.size() > limit) out.resize(limit);
    return out;
}

std::vector<ActorInfo> NearbyActors(float radius) {
    return NearbyActors(radius, 0);
}

std::vector<ActorInfo> NearbyCorpses(float radius, std::size_t limit) {
    std::vector<ActorInfo> out;
    TESObjectREFR* player = Player();
    if (!player) return out;
    try {
        auto* objects = *reinterpret_cast<TESObjectREFR* const* const*>(addr::kProcessObjects);
        std::uint32_t begin = *reinterpret_cast<const std::uint32_t*>(addr::kProcessHighBegin);
        std::uint32_t end = *reinterpret_cast<const std::uint32_t*>(addr::kProcessHighEnd);
        if (objects && begin <= end && end <= 4096) {
            for (std::uint32_t i = begin; i < end; ++i) {
                TESObjectREFR* ref = objects[i];
                if (!ref || ref == player) continue;
                if (ref->typeID != kFormType_ACHR && ref->typeID != kFormType_ACRE) continue;
                if (DistanceTo(ref, player) > radius) continue;
                ActorInfo info;
                if (Describe(ref, info) && info.dead) out.push_back(std::move(info));
            }
        }
    } catch (...) {
    }
    std::sort(out.begin(), out.end(), [](const ActorInfo& a, const ActorInfo& b) { return a.distance < b.distance; });
    if (out.size() > limit) out.resize(limit);
    return out;
}

bool CanActorSpeak(const ActorInfo& actor) {
    if (!actor.creature) return true;
    if (g_creatureSpeechMode == "none") return false;
    if (g_creatureSpeechMode == "all") return true;
    std::string vtLow;
    if (actor.voiceTypeId) {
        auto it = g_voiceEdidByHex.find(FormIdHex(actor.voiceTypeId));
        if (it != g_voiceEdidByHex.end()) vtLow = it->second;
        else {
            auto itLoc = g_voiceEdidByLocal.find(FormIdHex(actor.voiceTypeId & 0x00FFFFFFU));
            if (itLoc != g_voiceEdidByLocal.end()) vtLow = itLoc->second;
        }
    }
    auto hasAny = [](const std::string& hay, std::initializer_list<const char*> needles) {
        for (const char* n : needles) {
            if (hay.find(n) != std::string::npos) return true;
        }
        return false;
    };
    if (!vtLow.empty()) {
        if (hasAny(vtLow, {"turret", "feral", "centaur", "giantant", "radroach", "molerat", "bloatfly",
                           "radscorpion", "yaoguai", "deathclaw", "mirelurk", "brahmin", "dog"}))
            return false;
        if (hasAny(vtLow, {"robot", "eyebot", "handy", "gutsy", "protectron", "robobrain", "sentry", "liberty",
                           "supermutant", "fawkes", "uncleleo", "gwinnett", "president", "zax", "brain"}))
            return true;
        if (vtLow.rfind("cr", 0) == 0) return false;
    }
    std::string nmLow = ToLowerAscii(actor.name);
    return hasAny(nmLow, {"deputy weld", "wadsworth", "mister handy", "mister gutsy", "protectron", "robobrain",
                          "sentry bot", "sergeant rl-3", "fawkes", "uncle leo", "liberty prime", "super mutant",
                          "harold", "eden", "cerberus", "andy", "godfrey", "gwinnett", "eyebot", "ed-e"});
}

bool ReadActiveDialogMenu(DialogMenuLine& out) {
    out = DialogMenuLine{};
    if (!IsMenuOpen(kMenuType_Dialog)) return false;
    using GetTileMenuFn = TileMenu* (*)(int);
    using TileGetStringFn = const char* (__fastcall*)(void*, void*, std::uint32_t);
    try {
        const std::uint8_t* dm = nullptr;
        auto* dmSlot = reinterpret_cast<const std::uint8_t* const*>(addr::kDialogMenuPtr);
        if (dmSlot && !IsBadReadPtr(dmSlot, sizeof(void*))) dm = *dmSlot;
        if (!dm) {
            TileMenu* tm = reinterpret_cast<GetTileMenuFn>(addr::kGetTileMenuByType)(kMenuType_Dialog);
            if (tm && !IsBadReadPtr(tm, sizeof(TileMenu)) && tm->menu)
                dm = reinterpret_cast<const std::uint8_t*>(tm->menu);
        }
        if (!dm || IsBadReadPtr(dm, 0x90)) return false;
        if (*reinterpret_cast<const std::uint32_t*>(dm + 0x20) != kMenuType_Dialog) return false;

        auto* speaker = *reinterpret_cast<TESObjectREFR* const*>(dm + 0x80);
        if (!speaker || IsBadReadPtr(speaker, sizeof(TESObjectREFR))) return false;
        ActorInfo info;
        if (!Describe(speaker, info)) return false;

        void* speakerTextTile = *reinterpret_cast<void* const*>(dm + 0x38);
        if (!speakerTextTile || IsBadReadPtr(speakerTextTile, sizeof(Tile))) return false;
        const char* rawResp = reinterpret_cast<TileGetStringFn>(addr::kTileGetStringValue)(
            speakerTextTile, nullptr, addr::kTileValueString);
        std::string resp = SafeString(rawResp);
        while (!resp.empty() && std::isspace(static_cast<unsigned char>(resp.front()))) resp.erase(resp.begin());
        while (!resp.empty() && std::isspace(static_cast<unsigned char>(resp.back()))) resp.pop_back();
        if (resp.empty() || resp == "...") return false;

        std::string prompt;
        auto* topicSlot = reinterpret_cast<TESForm* const*>(addr::kDialogActiveTopicPtr);
        if (topicSlot && !IsBadReadPtr(topicSlot, sizeof(void*)) && *topicSlot) {
            prompt = FullName(*topicSlot);
        }
        if (prompt.empty()) {
            std::string label = SafeString(reinterpret_cast<const char*>(dm + 0x84));
            if (label != "----") {
                if (auto paren = label.rfind(" ("); paren != std::string::npos) label.resize(paren);
                prompt = label;
            }
        }
        if (prompt.empty()) prompt = "Greeting";

        out.speakerRefId = info.refId;
        out.speakerBaseId = info.baseId;
        out.speakerName = info.name;
        out.prompt = std::move(prompt);
        out.response = std::move(resp);
        return true;
    } catch (...) {
        return false;
    }
}

TESObjectREFR* NearestActor(float radius) {
    TESObjectREFR* bestSpeaking = nullptr;
    float bestSpeakingDist = radius;
    TESObjectREFR* bestAny = nullptr;
    float bestAnyDist = radius;
    for (const ActorInfo& a : NearbyActors(radius, 64)) {
        if (a.dead) continue;
        if (CanActorSpeak(a) && a.distance < bestSpeakingDist) {
            bestSpeakingDist = a.distance;
            bestSpeaking = a.ref;
        }
        if (a.distance < bestAnyDist) {
            bestAnyDist = a.distance;
            bestAny = a.ref;
        }
    }
    return bestSpeaking ? bestSpeaking : bestAny;
}

float ActorDistance(TESObjectREFR* a, TESObjectREFR* b) {
    if (!a || !b) return 999999.0f;
    try {
        return DistanceTo(a, b);
    } catch (...) {
        return 999999.0f;
    }
}

bool RefPosition(TESObjectREFR* ref, float& x, float& y, float& z) {
    if (!ref) return false;
    try {
        x = ref->posX;
        y = ref->posY;
        z = ref->posZ;
        return true;
    } catch (...) {
        return false;
    }
}

bool RefHeadingDegrees(TESObjectREFR* ref, float& degrees) {
    if (!ref) return false;
    try {
        degrees = ref->rotZ * 57.2957795f;
        return std::isfinite(degrees);
    } catch (...) {
        return false;
    }
}

void SetHeadingDegrees(TESObjectREFR* ref, float degrees) {
    if (!ref || !std::isfinite(degrees)) return;
    try { ref->rotZ = degrees * (3.14159265f / 180.0f); }
    catch (...) {}
}

std::string CellName() {
    TESObjectREFR* player = Player();
    if (!player) return "the Capital Wasteland";
    std::string cellName, world;
    try {
        TESObjectCELL* cell = player->parentCell;
        if (cell) {
            cellName = SafeString(cell->fullName.name.m_data);
            if (cell->worldSpace) world = FullName(reinterpret_cast<TESForm*>(cell->worldSpace));
        }
    } catch (...) {
    }
    if (!cellName.empty() && !world.empty() && world != "Capital Wasteland") return world + ", " + cellName;
    if (!cellName.empty()) return cellName;
    if (!world.empty()) return world;
    return "the Capital Wasteland";
}

namespace {
std::string Fixed(double v, int decimals) {
    if (!std::isfinite(v)) v = 0.0;
    char buf[40];
    std::snprintf(buf, sizeof(buf), "%.*f", decimals, v);
    return buf;
}
}  // namespace

// Live-map pose: where the player stands, which way they face, and the cell/worldspace form IDs, so the
// panel can place the pin on the worldspace map (exterior) or draw the cell's floor plan (interior).
// Uses only the FOSE TESObjectREFR / TESObjectCELL fields already used above (posX/Y/Z, rotZ, parentCell).
std::string PlayerPoseJson() {
    TESObjectREFR* p = Player();
    if (!p) return "null";
    try {
        const float x = p->posX, y = p->posY, z = p->posZ;
        if (!std::isfinite(x) || !std::isfinite(y) || !std::isfinite(z) || std::fabs(x) > 400000.0f || std::fabs(y) > 400000.0f)
            return "null";
        std::string j = "{\"x\":" + Fixed(x, 1) + ",\"y\":" + Fixed(y, 1) + ",\"z\":" + Fixed(z, 1) +
                        ",\"heading\":" + Fixed(p->rotZ, 4);
        TESObjectCELL* cell = p->parentCell;
        if (cell) {
            j += ",\"cell_id\":" + JsonStr(FormIdHex(cell->refID)) +
                 ",\"cell_name\":" + JsonStr(SafeString(cell->fullName.name.m_data));
            if (cell->worldSpace) {
                j += ",\"interior\":false,\"world_id\":" + JsonStr(FormIdHex(reinterpret_cast<TESForm*>(cell->worldSpace)->refID)) +
                     ",\"world_name\":" + JsonStr(FullName(reinterpret_cast<TESForm*>(cell->worldSpace)));
            } else {
                j += ",\"interior\":true";
            }
        }
        return j + "}";
    } catch (...) {
        return "null";
    }
}

// Actors around the player for the live local map: id, name, position, creature/dead flags.
std::string PoseActorsJson(const std::vector<ActorInfo>& actors) {
    std::string j = "[";
    bool first = true;
    for (const ActorInfo& a : actors) {
        if (!a.ref) continue;
        try {
            const float x = a.ref->posX, y = a.ref->posY, z = a.ref->posZ;
            if (!std::isfinite(x) || !std::isfinite(y) || !std::isfinite(z)) continue;
            if (!first) j += ",";
            first = false;
            j += "{\"id\":" + JsonStr(FormIdHex(a.refId)) + ",\"name\":" + JsonStr(a.name) + ",\"x\":" + Fixed(x, 0) +
                 ",\"y\":" + Fixed(y, 0) + ",\"z\":" + Fixed(z, 0) + ",\"heading\":" + Fixed(a.ref->rotZ, 3) +
                 ",\"creature\":" + (a.creature ? "true" : "false") + ",\"dead\":" + (a.dead ? "true" : "false") +
                 (a.disposition >= 0 ? ",\"disposition\":" + Num(a.disposition) : std::string()) + "}";
        } catch (...) {
        }
    }
    return j + "]";
}

std::string PlayerName() {
    TESObjectREFR* p = Player();
    std::string name;
    try {
        if (p) name = FullName(p->baseForm);
    } catch (...) {
    }
    return name.empty() ? "Wanderer" : name;
}

std::string ActivePlayerNoteName() {
    TESObjectREFR* p = Player();
    if (!p) return "";
    try {
        auto* pc = static_cast<PlayerCharacter*>(p);
        if (pc->note) return SafeString(pc->note->fullName.name.m_data);
    } catch (...) {
    }
    return "";
}

std::vector<QuestStage> RunningQuestStages();

std::string PlayerDataJson() {
    TESObjectREFR* p = Player();
    ActorInfo me;
    if (p) {
        me.ref = p;
        try {
            me.refId = p->refID;
            me.baseId = p->baseForm ? p->baseForm->refID : 7;
            if (p->baseForm) ReadNpcData(p->baseForm, me);
        } catch (...) {
        }
    }
    double health = p ? EvalActorValue(p, kAVHealth) : 0.0;
    double karma = p ? EvalActorValue(p, kAVKarma) : 0.0;
    int level = p ? (std::max)(1, static_cast<int>(Eval(kEvalGetLevel, p, nullptr))) : 1;
    std::string dummyFac;
    std::string factionsJson = p ? ReadFactionsJson(p, true, me.female, dummyFac) : "[]";
    std::vector<InvItem> items = p ? ActorItems(p) : std::vector<InvItem>{};
    std::string json = "{\"id\":" + JsonStr(FormIdHex(me.baseId ? me.baseId : 7)) +
                       ",\"name\":" + JsonStr(PlayerName()) + ",\"race\":" + JsonStr(me.race) +
                       ",\"gender\":" + JsonStr(p ? (me.female ? "female" : "male") : "") +
                       ",\"class\":" + JsonStr(me.className);
    std::string companionsJson = "[";
    std::string perksJson = "[";
    std::string activeQuestsJson = "[";
    if (p) {
        bool firstComp = true;
        for (const ActorInfo& ally : NearbyActors(2200.0f, 32)) {
            if (!ally.isTeammate) continue;
            if (!firstComp) companionsJson += ",";
            firstComp = false;
            companionsJson += JsonStr(ally.name);
        }
        try {
            if (DataHandler* dh = *reinterpret_cast<DataHandler**>(kDataHandlerPtr)) {
                std::set<std::string> seenPerks;
                bool firstPerk = true;
                int safety = 0;
                for (auto it = dh->perkList.Begin(); !it.End() && safety < 512; ++it, ++safety) {
                    try {
                        auto* form = reinterpret_cast<TESForm*>(it.Get());
                        if (!form || form->typeID != kFormType_Perk) continue;
                        if (Eval(kEvalHasPerk, p, form) <= 0.5) continue;
                        std::string pname = FullName(form);
                        if (pname.empty() || ToLowerAscii(pname).find("dummy") != std::string::npos) continue;
                        if (!seenPerks.insert(pname).second) continue;
                        if (!firstPerk) perksJson += ",";
                        firstPerk = false;
                        perksJson += JsonStr(pname);
                    } catch (...) {
                    }
                }
            }
        } catch (...) {
        }
        {
            std::set<std::string> seenQuests;
            bool firstQuest = true;
            for (const QuestStage& qs : RunningQuestStages()) {
                if (!qs.quest || (reinterpret_cast<const TESQuest*>(qs.quest)->running & 0x02) != 0) continue;
                if (qs.stage <= 0 || qs.name.empty() || qs.name == "Sentient") continue;
                if (!seenQuests.insert(qs.name).second) continue;
                if (!firstQuest) activeQuestsJson += ",";
                firstQuest = false;
                activeQuestsJson += JsonStr(qs.name);
            }
        }
    }
    companionsJson += "]";
    perksJson += "]";
    activeQuestsJson += "]";
    if (p) {
        json += ",\"level\":" + std::to_string(level) +
                ",\"is_sneaking\":" + (Sneaking(p) ? "true" : "false") +
                ",\"health\":{\"current\":" + Num(health) + "},\"karma\":" + Num(karma) +
                ",\"attributes\":" + ActorValuesJson(p, kPlayerAttributes, sizeof(kPlayerAttributes) / sizeof(kPlayerAttributes[0])) +
                ",\"skills\":" + ActorValuesJson(p, kPlayerSkills, sizeof(kPlayerSkills) / sizeof(kPlayerSkills[0])) +
                ",\"stats\":" + ActorValuesJson(p, kPlayerStats, sizeof(kPlayerStats) / sizeof(kPlayerStats[0])) +
                ",\"companions\":" + companionsJson + ",\"perks\":" + perksJson +
                ",\"active_quests\":" + activeQuestsJson;
        if (InCombat(p)) json += ",\"in_combat\":true";
        TESObjectREFR* combatTarget = CombatTargetOf(p);
        if (combatTarget) {
            ActorInfo info;
            if (Describe(combatTarget, info) && !info.name.empty())
                json += ",\"combat_target\":" + JsonStr(info.name) + ",\"combat_target_ref\":" + JsonStr(FormIdHex(info.refId));
        }
    }
    return json + ",\"cell\":" + JsonStr(CellName()) + ",\"pose\":" + PlayerPoseJson() + ",\"factions\":" + factionsJson +
           EquippedWeaponFieldsJson(items) +
           ",\"equipment\":" + EquipmentJson(items) + ",\"inventory\":" + InventoryJson(items) + "}";
}

std::string TargetDataJson(const ActorInfo& actor) {
    std::string primary;
    std::string factionsJson = actor.ref ? ReadFactionsJson(actor.ref, false, actor.female, primary) : "[]";
    std::vector<InvItem> items = actor.ref ? ActorItems(actor.ref) : std::vector<InvItem>{};
    std::string j = "{\"id\":" + JsonStr(FormIdHex(actor.baseId)) + ",\"refId\":" + JsonStr(FormIdHex(actor.refId)) +
                    ",\"instance_id\":" + JsonStr(FormIdHex(actor.refId)) + ",\"formId\":" + JsonStr("0x" + FormIdHex(actor.baseId)) +
                    ",\"name\":" + JsonStr(actor.name) + ",\"entityType\":" + JsonStr(actor.creature ? "creature" : "npc") +
                    ",\"race\":" + JsonStr(actor.race) + ",\"gender\":" + JsonStr(actor.creature ? "" : (actor.female ? "female" : "male")) +
                    ",\"class\":" + JsonStr(actor.className) + ",\"faction\":" + JsonStr(actor.primaryFaction) +
                    ",\"factions\":" + factionsJson + ",\"level\":" + std::to_string(actor.level) +
                    ",\"voice_type\":" + JsonStr(actor.voiceTypeId ? FormIdHex(actor.voiceTypeId) : "") +
                    ",\"stats\":{\"health\":{\"current\":" + Num(actor.health) + "}}" +
                    ",\"isDead\":" + (actor.dead ? "true" : "false") +
                    ",\"is_teammate\":" + (actor.isTeammate ? "true" : "false") +
                    ",\"equipment\":" + EquipmentJson(items) + ",\"inventory\":" + InventoryJson(items);
    if (actor.disposition >= 0) j += ",\"disposition\":" + Num(actor.disposition);
    AppendLiveCombatJson(j, actor.ref, actor.isTeammate, actor.disposition);
    return j + "}";
}

// GetLineOfSight is safe for NPC-to-NPC queries: its non-player branch reads the actor's cached process data.
// Its player-source branch performs a live raycast and can reach the exterior terrain faults at 0x004CAE0F
// and 0x004D3B47. Do not use that branch for outdoor conversation sight. GetDetected can also update detection
// live and is not used here.
constexpr std::uintptr_t kEvalGetLineOfSight = 0x00515850;

bool SameInteriorCell(TESObjectREFR* a, TESObjectREFR* b) {
    try {
        TESObjectCELL* ca = a->parentCell;
        return ca && ca == b->parentCell && !ca->worldSpace;
    } catch (...) {
        return false;
    }
}

// The same interior cell, or both outdoors in the same worldspace: somewhere one can walk over to the other.
bool SamePlace(TESObjectREFR* a, TESObjectREFR* b) {
    if (!a || !b) return false;
    try {
        TESObjectCELL* ca = a->parentCell;
        TESObjectCELL* cb = b->parentCell;
        return ca && cb && (ca == cb || (ca->worldSpace && ca->worldSpace == cb->worldSpace));
    } catch (...) {
        return false;
    }
}

bool HasLineOfSight(TESObjectREFR* from, TESObjectREFR* to) {
    if (!from || !to) return false;
    const float d = DistanceTo(from, to);
    if (d > 1500.0f) return false;
    if (IsLivingActor(from) && SameInteriorCell(from, to)) return Eval(kEvalGetLineOfSight, from, to) != 0.0;
    return d <= 450.0f;
}
bool Detects(TESObjectREFR* who, TESObjectREFR* target) {
    if (!who || !target) return false;
    if (DistanceTo(who, target) > 650.0f) return false;
    return HasLineOfSight(who, target);
}
// --- Hearing (2026-12-07, the user: "if I can't hear it, it shouldn't play" and "walls and floors must be considered").
// Another cell (through a door) is never heard. Right next to each other, talk carries through a door or thin wall.
// Indoors a wall or floor is a missing line of sight, checked both ways. Outdoors (no raycasts: they crashed in the
// terrain code) someone mostly above or below the player, more than a storey away, has a floor between them.
constexpr float kThroughWallUnits = 250.0f;
constexpr float kStoryUnits = 200.0f;

const char* HearingText(Hearing h) {
    switch (h) {
        case Hearing::Heard: return "heard";
        case Hearing::TooFar: return "too far";
        case Hearing::Blocked: return "behind a wall or floor";
        case Hearing::SceneUnavailable: return "scene ended or changed";
        default: return "in another place";
    }
}

bool FloorBetween(float dx, float dy, float dz) {
    const float up = std::fabs(dz);
    const float across = std::sqrt(dx * dx + dy * dy);
    return up > kStoryUnits && across < 2.0f * up;  // a ramp or slope (mostly across) stays open
}

// Facing the other: within 60 degrees of straight ahead (headings turn clockwise from +Y, as in WithinHeadTurn).
bool Faces(TESObjectREFR* from, TESObjectREFR* to) {
    const float dx = to->posX - from->posX, dy = to->posY - from->posY;
    return std::cos(std::atan2(dx, dy) - from->rotZ) >= 0.5f;
}

Hearing PlayerHears(TESObjectREFR* who, float range) {
    TESObjectREFR* player = Player();
    if (!who || !player) return Hearing::OtherPlace;
    try {
        TESObjectCELL* cw = who->parentCell;
        TESObjectCELL* cp = player->parentCell;
        if (!cw || !cp) return Hearing::OtherPlace;
        if (cw != cp && (!cw->worldSpace || !cp->worldSpace || cw->worldSpace != cp->worldSpace)) return Hearing::OtherPlace;
        const float d = DistanceTo(who, player);
        if (d > range) return Hearing::TooFar;
        if (d <= kThroughWallUnits) return Hearing::Heard;
        if (SameInteriorCell(who, player)) {
            // Indoors only: the engine's own check is safe without landscape (see HasLineOfSight). It answers within the
            // looker's view, so someone with their back turned "sees" nothing with nothing in between (New Vegas
            // 2026-12-07: everyone on an open casino floor was "behind a wall or floor"). No line of sight either way is
            // a wall only when one of them faces the other; otherwise the floor rule below decides.
            if (Eval(kEvalGetLineOfSight, who, player) != 0.0 || Eval(kEvalGetLineOfSight, player, who) != 0.0) return Hearing::Heard;
            if (Faces(who, player) || Faces(player, who)) return Hearing::Blocked;
        }
        return FloorBetween(who->posX - player->posX, who->posY - player->posY, who->posZ - player->posZ) ? Hearing::Blocked
                                                                                                          : Hearing::Heard;
    } catch (...) {
        return Hearing::OtherPlace;
    }
}
bool InCombat(TESObjectREFR* ref) { return Eval(kEvalIsInCombat, ref, nullptr) != 0.0; }

// Cmd_GetCombatTarget_Execute (0x00529960) calls Actor vtable+0x420 and reads the returned form's refID.
TESObjectREFR* CombatTargetOf(TESObjectREFR* ref) {
    if (!ref) return nullptr;
    try {
        if (ref != Player() && ref->typeID != kFormType_ACHR && ref->typeID != kFormType_ACRE) return nullptr;
        auto* vtable = *reinterpret_cast<std::uintptr_t**>(ref);
        if (!vtable || IsBadReadPtr(vtable, 0x424)) return nullptr;
        const std::uintptr_t fnAddr = vtable[0x420 / sizeof(std::uintptr_t)];
        if (!fnAddr || IsBadCodePtr(reinterpret_cast<FARPROC>(fnAddr))) return nullptr;
        auto* target = reinterpret_cast<TESObjectREFR*(__thiscall*)(TESObjectREFR*)>(fnAddr)(ref);
        if (!target || IsBadReadPtr(target, 0x20)) return nullptr;
        return target;
    } catch (...) {
        return nullptr;
    }
}

namespace {
void AppendLiveCombatJson(std::string& j, TESObjectREFR* ref, bool isTeammate, double disposition) {
    if (!ref) return;
    const bool inCombat = InCombat(ref);
    if (inCombat) j += ",\"in_combat\":true";
    TESObjectREFR* player = Player();
    TESObjectREFR* target = CombatTargetOf(ref);
    if (target) {
        std::uint32_t targetRefId = 0;
        try {
            targetRefId = target->refID;
        } catch (...) {
            targetRefId = 0;
        }
        if (targetRefId) {
            j += ",\"combat_target_ref\":" + JsonStr(FormIdHex(targetRefId));
            if (player && target == player) {
                j += ",\"combat_target\":" + JsonStr(PlayerName());
                j += ",\"combat_target_is_player\":true";
                j += ",\"hostile\":true";
            } else {
                ActorInfo info;
                if (Describe(target, info) && !info.name.empty())
                    j += ",\"combat_target\":" + JsonStr(info.name);
                if (inCombat && !isTeammate && disposition >= 0.0 && disposition < 30.0) j += ",\"hostile\":true";
            }
        }
    } else if (inCombat && !isTeammate && disposition >= 0.0 && disposition < 30.0) {
        j += ",\"hostile\":true";
    }
}
}  // namespace

bool WeaponOut(TESObjectREFR* ref) { return Eval(kEvalIsWeaponOut, ref, nullptr) != 0.0; }
bool Sneaking(TESObjectREFR* ref) { return Eval(kEvalIsSneaking, ref, nullptr) != 0.0; }
bool Talking(TESObjectREFR* ref) { return ref && Eval(kEvalIsTalking, ref, nullptr) != 0.0; }
bool Sleeping(TESObjectREFR* ref) { return ref && Eval(kEvalGetSleeping, ref, nullptr) > 0.0; }
double SitState(TESObjectREFR* ref) {
    return ref ? Eval(kEvalGetSitting, ref, nullptr, -1.0) : 0.0;
}
bool UsingFurniture(TESObjectREFR* ref) {
    // Nonzero sit states include getting in or out of the seat. Protect all of them.
    return SitState(ref) != 0.0 || Sleeping(ref);
}
bool Restrained(TESObjectREFR* ref) { return Eval(kEvalGetRestrained, ref, nullptr, -1.0) != 0.0; }
bool IsPlayerTeammate(TESObjectREFR* ref) { return ref && Eval(kEvalGetPlayerTeammate, ref, nullptr, -1.0) != 0.0; }
bool WithinHeadTurn(TESObjectREFR* from, TESObjectREFR* to) {
    if (!from || !to) return false;
    try {
        const float dx = to->posX - from->posX, dy = to->posY - from->posY;
        const float dz = to->posZ - from->posZ;
        const float horizontal = std::hypot(dx, dy);
        // Bethesda headings rotate clockwise from +Y. Bound side and vertical turns to 35 degrees.
        return horizontal > 10.0f && std::abs(dz) <= horizontal * 0.7002f &&
               std::cos(std::atan2(dx, dy) - from->rotZ) >= 0.8192f;
    } catch (...) {
        return false;
    }
}

bool FacePointAngleDegrees(TESObjectREFR* from, float tx, float ty, float deadzoneCos, float& degOut) {
    if (!from || !std::isfinite(tx) || !std::isfinite(ty)) return false;
    try {
        const float dx = tx - from->posX;
        const float dy = ty - from->posY;
        if (dx * dx + dy * dy < 100.0f) return false;
        const float targetRad = std::atan2(dx, dy);
        if (!std::isfinite(targetRad) || std::cos(targetRad - from->rotZ) >= deadzoneCos) return false;
        float deg = targetRad * (180.0f / 3.14159265f);
        if (deg < 0.0f) deg += 360.0f;
        degOut = deg;
        return true;
    } catch (...) {
        return false;
    }
}

bool FaceTargetAngleDegrees(TESObjectREFR* from, TESObjectREFR* to, float deadzoneCos, float& degOut) {
    if (!from || !to || from == to || !SamePlace(from, to)) return false;
    try {
        return FacePointAngleDegrees(from, to->posX, to->posY, deadzoneCos, degOut);
    } catch (...) {
        return false;
    }
}

// Prevents Gamebryo's DEFAULT auto-headtracker from wrenching a talking or restrained/seated actor's
// head up to 120-180 degrees sideways via Havok IK.
// HighProcess vtable in Fallout3.exe 1.7.0.3 = 0x00E15224 (MobileObject::unk60):
//   +0x264 SetDefaultHeadTrackHoldTimer (0x0073BB70)
//   +0x658 ClearAllHeadTrackTargets     (0x00739A50)
//   +0x670 GetActiveHeadTrackTarget     (0x00730940)
bool ClampActorHeadTrack(TESObjectREFR* ref, bool letGo) {
    if (!ref || !IsLivingActor(ref)) return false;
    try {
        const auto proc = *reinterpret_cast<const std::uintptr_t*>(reinterpret_cast<std::uintptr_t>(ref) + 0x60);
        if (!proc || IsBadReadPtr(reinterpret_cast<const void*>(proc), 0x420)) return false;
        if (*reinterpret_cast<const std::uintptr_t*>(proc) != 0x00E15224u) return false;

        using GetTargetFn = TESObjectREFR* (__thiscall*)(void*);
        using ClearAllFn = void (__thiscall*)(void*);
        using SetHoldTimerFn = void (__thiscall*)(void*, float);

        auto* procPtr = reinterpret_cast<void*>(proc);
        const auto* vtable = *reinterpret_cast<const std::uintptr_t* const*>(proc);
        reinterpret_cast<SetHoldTimerFn>(vtable[0x264 / sizeof(std::uintptr_t)])(procPtr, 2.0f);

        TESObjectREFR* target =
            reinterpret_cast<GetTargetFn>(vtable[0x670 / sizeof(std::uintptr_t)])(procPtr);
        if (!target) return false;

        const bool inCone = target != ref && SamePlace(ref, target) && WithinHeadTurn(ref, target);
        if (letGo || !inCone) {
            reinterpret_cast<ClearAllFn>(vtable[0x658 / sizeof(std::uintptr_t)])(procPtr);
            return true;
        }
        return false;
    } catch (...) {
        return false;
    }
}

// A loaded actor by reference ID, straight from the form table (LookupFormByID 0x00455190, FOSE GameAPI.cpp for
// 1.7): cheap enough for every frame, where NearbyActors reads a whole cell. Null for the player, for anything that
// is not an actor, and for an actor in no cell.
TESObjectREFR* LoadedActorRef(std::uint32_t refId) {
    if (!refId || refId == 0x14) return nullptr;
    using LookupFormByIdFn = TESForm* (*)(std::uint32_t);
    try {
        TESForm* form = reinterpret_cast<LookupFormByIdFn>(0x00455190)(refId);
        if (!form || IsBadReadPtr(form, sizeof(TESObjectREFR)) ||
            (form->typeID != kFormType_ACHR && form->typeID != kFormType_ACRE))
            return nullptr;
        auto* ref = static_cast<TESObjectREFR*>(form);
        return ref->parentCell ? ref : nullptr;
    } catch (...) {
        return nullptr;
    }
}

double GameHour() { return Eval(kEvalGetCurrentTime, Player(), nullptr); }

std::string GameTimeText() {
    double h = GameHour();
    if (h <= 0.0 || h >= 24.0) return "";
    int hour = static_cast<int>(h);
    int minute = static_cast<int>((h - hour) * 60.0);
    char buf[16];
    std::snprintf(buf, sizeof(buf), "%02d:%02d", hour, minute);
    return buf;
}

const void* PlayerCellPtr() {
    TESObjectREFR* p = Player();
    try {
        return p ? p->parentCell : nullptr;
    } catch (...) {
        return nullptr;
    }
}

// The player's place: the interior cell they are in, or the worldspace of the open world. Walking across the open world
// keeps the place; a door, or another worldspace, changes it. Null while a cell loads.
const void* PlayerPlacePtr() {
    TESObjectREFR* p = Player();
    try {
        TESObjectCELL* cell = p ? p->parentCell : nullptr;
        if (!cell) return nullptr;
        if (cell->worldSpace) return cell->worldSpace;
        return cell;
    } catch (...) {
        return nullptr;
    }
}

std::string RefKind(TESObjectREFR* ref, std::string& displayName) {
    displayName.clear();
    if (!ref) return "";
    TESForm* base = nullptr;
    UInt8 refType = 0;
    try {
        base = ref->baseForm;
        refType = ref->typeID;
    } catch (...) {
        return "";
    }
    if (!base) return "";
    displayName = FullName(base);
    UInt8 t = 0;
    try {
        t = base->typeID;
    } catch (...) {
        return "";
    }
    if (refType == kFormType_ACHR || refType == kFormType_ACRE) return IsLivingActor(ref) ? "actor" : "corpse";
    if (t == kFormType_Container) return "container";
    if (t == kFormType_Door) return "door";
    if (t == kFormType_Book) return "book";
    if (t == kFormType_Note) return "note";
    if (t == kFormType_Weapon || t == kFormType_Armor || t == kFormType_Clothing || t == kFormType_Misc ||
        t == kFormType_Ammo || t == kFormType_AlchemyItem || t == kFormType_Key || t == kFormType_Ingredient)
        return "item";
    if (t == kFormType_Terminal) return "terminal";
    if (t == kFormType_Activator || t == kFormType_TalkingActivator) return "activator";
    if (t == kFormType_Furniture) return "furniture";
    if (t == kFormType_Projectile) return "projectile";
    if (t == kFormType_Light) return "light";
    if (t == kFormType_Static || t == kFormType_MoveableStatic) return "structure";
    return "";
}

std::vector<QuestStage> RunningQuestStages() {
    std::vector<QuestStage> out;
    TESObjectREFR* player = Player();
    std::vector<TESQuest*> quests;
    try {
        DataHandler* dh = *reinterpret_cast<DataHandler**>(kDataHandlerPtr);
        if (!dh || !player) return out;
        for (auto it = dh->questList.Begin(); !it.End(); ++it) {
            TESQuest* q = it.Get();
            if (q && (q->running & 0x01) != 0) quests.push_back(q);
        }
    } catch (...) {
        return out;
    }
    for (TESQuest* q : quests) {
        QuestStage s;
        s.quest = q;
        s.stage = static_cast<int>(Eval(kEvalGetStage, player, q));
        try {
            s.name = SafeString(q->fullName.name.m_data);
        } catch (...) {
        }
        out.push_back(s);
    }
    return out;
}

float* FindGlobalValue(const char* editorName, std::uint32_t* formId) {
    try {
        DataHandler* dh = *reinterpret_cast<DataHandler**>(kDataHandlerPtr);
        if (!dh) return nullptr;
        for (auto it = dh->globalList.Begin(); !it.End(); ++it) {
            TESGlobal* g = it.Get();
            if (g && g->name.m_data && _stricmp(g->name.m_data, editorName) == 0) {
                if (formId) *formId = g->refID;
                return &g->data;
            }
        }
    } catch (...) {
    }
    return nullptr;
}

namespace {
TESForm* ConversationTravelForm(std::uint32_t localId) {
    std::uint32_t slotId = 0;
    if (!FindGlobalValue("SentSlot", &slotId) || (slotId & 0x00FFFFFFu) != 0x800) return nullptr;
    const std::uint32_t id = (slotId & 0xFF000000u) | localId;
    using LookupFormByIdFn = TESForm* (*)(std::uint32_t);
    return reinterpret_cast<LookupFormByIdFn>(0x00455190)(id);
}
}  // namespace

TESObjectREFR* ConversationTravelMarker(std::uint32_t* markerId) {
    TESForm* form = ConversationTravelForm(0x831);
    if (!form || form->typeID != kFormType_Reference) return nullptr;
    if (markerId) *markerId = form->refID;
    return static_cast<TESObjectREFR*>(form);
}

bool PlaceConversationTravelMarker(TESObjectREFR* marker, TESObjectREFR* anchor) {
    if (!marker || !anchor) return false;
    try {
        TESObjectCELL* cell = anchor->parentCell;
        float x = 0.0f, y = 0.0f, z = 0.0f;
        if (!cell || !RefPosition(anchor, x, y, z) || !std::isfinite(x) || !std::isfinite(y) || !std::isfinite(z))
            return false;
        marker->posX = x;
        marker->posY = y;
        marker->posZ = z;
        using SetParentCellFn = void(__thiscall*)(TESObjectREFR*, TESObjectCELL*);
        constexpr std::uintptr_t kSetParentCell = 0x004E8790;  // TESObjectREFR::SetParentCell, FO3 1.7.0.3
        reinterpret_cast<SetParentCellFn>(kSetParentCell)(marker, cell);
        return marker->parentCell == cell && marker->posX == x && marker->posY == y && marker->posZ == z;
    } catch (...) {
        return false;
    }
}

std::uint32_t ConversationTravelPackageId() {
    return ConversationTravelPackageId(0);
}

std::uint32_t ConversationTravelPackageId(int walkerIndex) {
    // The procedure state lives on the package form. Four walkers need four forms, or the later ones never move.
    static std::uint32_t pool[4] = {};
    static int count = -1;
    if (count < 0) {
        count = 0;
        TESForm* src = ConversationTravelForm(0x832);
        if (src && src->typeID == kFormType_Package) {
            pool[count++] = src->refID;
            using CreateFn = TESForm* (*)(UInt8);
            using CopyFn = void (__thiscall*)(TESForm*, const TESForm*);
            using AddFn = UInt32 (__thiscall*)(void*, TESForm*);
            auto create = reinterpret_cast<CreateFn>(0x0043CDA0);          // CreateFormInstance, FO3 1.7.0.3
            auto add = reinterpret_cast<AddFn>(0x00444630);                // DataHandler::AddForm
            void** handler = *reinterpret_cast<void***>(0x0106CDCC);
            void** vtbl = *reinterpret_cast<void***>(src);
            for (int i = 1; i < 4 && handler && vtbl; ++i) {
                TESForm* clone = nullptr;
                try {
                    clone = create(src->typeID);
                    if (!clone) break;
                    reinterpret_cast<CopyFn>(vtbl[66])(clone, src);
                    add(handler, clone);
                } catch (...) {
                    clone = nullptr;
                }
                if (!clone || !clone->refID || clone->refID == src->refID) break;
                pool[count++] = clone->refID;
            }
        }
    }
    if (walkerIndex < 0 || walkerIndex >= count) return 0;
    return pool[walkerIndex];
}

bool ConversationTravelActive(TESObjectREFR* actor, std::uint32_t packageId) {
    if (!actor || !packageId) return false;
    using LookupFn = TESForm* (*)(std::uint32_t);
    TESForm* package = reinterpret_cast<LookupFn>(0x00455190)(packageId);
    constexpr std::uintptr_t kEvalGetIsCurrentPackage = 0x00511C30;
    return package && Eval(kEvalGetIsCurrentPackage, actor, package) > 0.5;
}

bool ConversationTravelActive(TESObjectREFR* actor) {
    return ConversationTravelActive(actor, ConversationTravelPackageId(0));
}

bool ConversationSight(TESObjectREFR* a, TESObjectREFR* b) {
    if (!SamePlace(a, b)) return false;
    if (IsLivingActor(a) && IsLivingActor(b)) {
        try {
            if (DistanceTo(a, b) > 1500.0f) return false;
            return Eval(kEvalGetLineOfSight, a, b) != 0.0 ||
                   Eval(kEvalGetLineOfSight, b, a) != 0.0;
        } catch (...) {
            return false;
        }
    }
    return SameInteriorCell(a, b) && (HasLineOfSight(a, b) || HasLineOfSight(b, a));
}

// Listen requests offer only people the player can hear (2026-12-07): a passing remark never goes to someone
// across town or behind a wall, where the line would be dropped and nothing would play.
namespace {
constexpr std::size_t kCellObjectScanCap = 2048;
constexpr std::size_t kCellObjectEmitCap = 24;

std::string ObjectEntityJson(TESObjectREFR* ref, TESObjectREFR* player, float radius) {
    if (!ref || !player || ref == player) return "";
    UInt8 refType = 0;
    try {
        refType = ref->typeID;
    } catch (...) {
        return "";
    }
    if (refType == kFormType_ACHR || refType == kFormType_ACRE) return "";
    std::string displayName;
    const std::string kind = RefKind(ref, displayName);
    if (kind.empty() || kind == "actor" || kind == "corpse") return "";
    if (displayName.empty()) displayName = kind;
    const float dist = DistanceTo(ref, player);
    if (!std::isfinite(dist) || dist > radius) return "";
    std::uint32_t baseId = 0;
    try {
        if (ref->baseForm) baseId = ref->baseForm->refID;
    } catch (...) {
    }
    std::string j = "{\"id\":" + JsonStr(FormIdHex(baseId)) + ",\"refId\":" + JsonStr(FormIdHex(ref->refID)) +
                    ",\"name\":" + JsonStr(displayName) + ",\"type\":" + JsonStr(kind) +
                    ",\"kind\":" + JsonStr(kind) + ",\"entityType\":" + JsonStr(kind) +
                    ",\"distance\":" + Num(dist);
    try {
        j += ",\"position\":{\"x\":" + Num(ref->posX) + ",\"y\":" + Num(ref->posY) + ",\"z\":" + Num(ref->posZ) + "}";
    } catch (...) {
    }
    return j + "}";
}

void AppendCellObjects(std::string& j, bool& first, float radius) {
    TESObjectREFR* player = Player();
    if (!player) return;
    TESObjectCELL* cell = nullptr;
    try {
        cell = player->parentCell;
    } catch (...) {
        return;
    }
    if (!cell) return;
    std::set<std::uint32_t> seen;
    std::size_t scanned = 0;
    std::size_t kept = 0;
    try {
        for (auto it = cell->objectList.Begin(); !it.End() && scanned < kCellObjectScanCap && kept < kCellObjectEmitCap;
             ++it, ++scanned) {
            TESObjectREFR* ref = it.Get();
            if (!ref) continue;
            std::uint32_t rid = 0;
            try {
                rid = ref->refID;
            } catch (...) {
                continue;
            }
            if (!rid || !seen.insert(rid).second) continue;
            const std::string obj = ObjectEntityJson(ref, player, radius);
            if (obj.empty()) continue;
            if (!first) j += ",";
            first = false;
            j += obj;
            ++kept;
        }
    } catch (...) {
    }
}
}  // namespace

std::string CellObjectsJson(float radius) {
    std::string j = "[";
    bool first = true;
    AppendCellObjects(j, first, radius);
    return j + "]";
}

std::string HeardNearbyJson(float range) {
    // Living people the player can hear, plus nearby corpses so listen/radiant/bark
    // combat grounding can name fallen allies (NearbyActors skips the dead).
    std::string j = "[";
    bool first = true;
    for (const ActorInfo& a : NearbyActors(range, 24)) {
        if (!a.ref || PlayerHears(a.ref, range) != Hearing::Heard) continue;
        if (!first) j += ",";
        first = false;
        j += ActorJson(a, true);
    }
    for (const ActorInfo& c : NearbyCorpses(range, 8)) {
        if (!first) j += ",";
        first = false;
        j += ActorJson(c, true);
    }
    return j + "]";
}

std::string NearbyJson(float radius) {
    std::string j = "[";
    bool first = true;
    for (const ActorInfo& a : NearbyActors(radius, 24)) {
        if (!first) j += ",";
        first = false;
        j += ActorJson(a, true);
    }
    for (const ActorInfo& c : NearbyCorpses(radius, 8)) {
        if (!first) j += ",";
        first = false;
        j += ActorJson(c, true);
    }
    AppendCellObjects(j, first, radius);
    return j + "]";
}

}  // namespace fo3ai
