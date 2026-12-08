#include "presentation.h"

#include <windows.h>
#include <mmsystem.h>

#include <deque>

#include "common.h"
#include "controller.h"
#include "npc_voice.h"

#pragma comment(lib, "winmm.lib")

namespace fo3ai {

namespace {

using QueueUIMessageFn = bool (*)(const char*, std::uint32_t, const char*, const char*, float);
using TileSetStringFn = void(__fastcall*)(void*, void*, std::uint32_t, const char*, bool);
using TileSetFloatFn = void(__fastcall*)(void*, void*, std::uint32_t, float, bool);
using TileGetFloatFn = float(__fastcall*)(void*, void*, std::uint32_t);
using MenuAddTileFn = void*(__fastcall*)(void*, void*, void*, const char*, std::uint32_t);

struct Line {
    LineSpec spec;
    std::uint32_t ticket = 0;
    std::uint64_t queuedAt = 0;
    bool subtitleShown = false;
    LineFate fate = LineFate::Heard;  // world talk: looked at again every 300 ms while the line waits its turn
    std::uint64_t fateAt = 0;
};

// The voice worker waits up to 100s for the daemon's .ogg and .lip. Leaving at 2.2s played the line
// through the speakers before the mouth file existed, so Say and lip sync never started.
constexpr std::uint64_t kMaxVoiceWaitMs = 100000;
// Native speech is positioned on the NPC (mode byte 0). The verified WAV plays
// only when that call does not return a sound handle, so a desktop mix cannot
// cover the in-world line.
constexpr bool kUseVerifiedSpeakerFallback = false;
constexpr bool kBridgeNativeLipWithVerifiedWav = false;
constexpr float kHudFullAlpha = 255.0f;
constexpr float kHudStatusAlpha = 235.0f;
// Keep the persistent control/status line below the subtitle band. 34px was
// insufficient once a normal NPC reply wrapped to two lines, so the two tile
// strings were rendered on top of one another in live FO3 resolution.
constexpr float kHudStatusYOffset = 80.0f;

std::deque<Line> g_lines;
void (*g_lineReporter)(const std::string&, LineFate) = nullptr;
std::uint64_t g_lineEndsAt = 0;
bool g_lineActive = false;
bool g_lineSilent = false;     // the line now playing has no voice file (subtitle only)
std::string g_lineSpeaker;     // who is saying the line now playing
std::uint32_t g_lastSpeaker = 0;
std::string g_activeSubtitle;
std::string g_activeStatus;
std::string g_lastOverlaySubtitle;
std::string g_lastOverlayStatus;
std::uint64_t g_lastOverlayWriteMs = 0;
bool g_overlayWasVisible = false;
void* g_boundHud = nullptr;
void* g_boundRect = nullptr;
void* g_subTile = nullptr;
void* g_statusTile = nullptr;
void* g_iconTile = nullptr;
void* g_iconLabelTile = nullptr;

// Corner indicator: "icon:<name>" or "icon:<name>|<label>". The icon sits in the top-right corner and the
// label is drawn right-aligned just left of it, so every AI stage is named, not only drawn.
std::string StatusIconName(const std::string& status) {
    if (status.rfind("icon:", 0) != 0) return std::string();
    const std::size_t bar = status.find('|');
    return status.substr(5, bar == std::string::npos ? std::string::npos : bar - 5);
}

std::string StatusIconLabel(const std::string& status) {
    if (status.rfind("icon:", 0) != 0) return std::string();
    const std::size_t bar = status.find('|');
    return bar == std::string::npos ? std::string() : status.substr(bar + 1);
}

const char* StatusIconFile(const std::string& status) {
    const std::string name = StatusIconName(status);
    if (name == "think") return "Interface\\Icons\\Message Icons\\glow_message_vaultboy_thinking.dds";
    if (name == "mic") return "Interface\\Icons\\Message Icons\\glow_message_vaultboy_surprised.dds";
    if (name == "listen") return "Interface\\Icons\\Message Icons\\glow_message_vaultboy_ninja.dds";
    if (name == "talk") return "Interface\\Icons\\Message Icons\\glow_message_vaultboy_very_happy.dds";
    if (name == "hear") return "Interface\\Icons\\Message Icons\\glow_message_radio_tower.dds";
    if (name == "error") return "Interface\\Icons\\Message Icons\\glow_message_vaultboy_in_pain.dds";
    if (name == "wait") return "Interface\\Icons\\Message Icons\\glow_message_vaultboy_neutral.dds";
    return nullptr;
}

double EstimateSeconds(const std::string& text) {
    double words = 1.0;
    for (char c : text) words += (c == ' ') ? 1.0 : 0.0;
    return words * 0.38 + 0.8;
}

std::string SanitizeForFo3Hud(const std::string& utf8) {
    std::string out;
    out.reserve(utf8.size());
    const unsigned char* p = reinterpret_cast<const unsigned char*>(utf8.data());
    const std::size_t n = utf8.size();
    for (std::size_t i = 0; i < n;) {
        unsigned char c = p[i];
        if (c < 0x80) {
            out += static_cast<char>(c);
            ++i;
            continue;
        }
        // Decode UTF-8 common punctuation cleanly to ASCII for Fallout 3's CP1252 HUD tiles.
        if (c == 0xE2 && i + 2 < n && p[i + 1] == 0x80) {
            unsigned char b2 = p[i + 2];
            if (b2 == 0x94 || b2 == 0x93) { out += '-'; i += 3; continue; }         // em/en dash
            if (b2 == 0x98 || b2 == 0x99) { out += '\''; i += 3; continue; }        // smart single quotes
            if (b2 == 0x9C || b2 == 0x9D) { out += '"'; i += 3; continue; }         // smart double quotes
            if (b2 == 0xA6) { out += "..."; i += 3; continue; }                     // ellipsis
        }
        if (c == 0xC2 && i + 1 < n && p[i + 1] == 0xA0) { out += ' '; i += 2; continue; }  // NBSP
        if ((c & 0xE0) == 0xC0 && i + 1 < n) {
            std::uint32_t cp = ((c & 0x1Fu) << 6) | (p[i + 1] & 0x3Fu);
            if (cp <= 0xFF) out += static_cast<char>(cp);
            i += 2;
        } else if ((c & 0xF0) == 0xE0 && i + 2 < n) {
            i += 3;
        } else if ((c & 0xF8) == 0xF0 && i + 3 < n) {
            i += 4;
        } else {
            ++i;
        }
    }
    return out;
}

void ConfigureOverlayTile(void* tile, float rectWidth, float yOffset) {
    if (!tile || IsBadReadPtr(tile, 8)) return;
    auto setFloat = reinterpret_cast<TileSetFloatFn>(addr::kTileSetFloatValue);
    setFloat(tile, nullptr, addr::kTileValueBrightness, kHudFullAlpha, true);
    setFloat(tile, nullptr, addr::kTileValueSystemColor, 1.0f, true);
    setFloat(tile, nullptr, addr::kTileValueX, rectWidth * 0.5f, true);
    setFloat(tile, nullptr, addr::kTileValueWrapWidth, rectWidth, true);
    setFloat(tile, nullptr, addr::kTileValueY, yOffset, true);
    setFloat(tile, nullptr, addr::kTileValueAlpha, 0.0f, true);
    setFloat(tile, nullptr, addr::kTileValueVisible, 0.0f, true);
}

void EnsureOverlayTiles(void* hud, void* rectTile) {
    if (hud == g_boundHud && rectTile == g_boundRect &&
        (!g_subTile || !IsBadReadPtr(g_subTile, 8)) &&
        (!g_statusTile || !IsBadReadPtr(g_statusTile, 8)) &&
        (!g_iconTile || !IsBadReadPtr(g_iconTile, 8)) &&
        (!g_iconLabelTile || !IsBadReadPtr(g_iconLabelTile, 8))) {
        return;
    }
    g_boundHud = hud;
    g_boundRect = rectTile;
    g_subTile = nullptr;
    g_statusTile = nullptr;
    g_iconTile = nullptr;
    g_iconLabelTile = nullptr;
    if (!hud || !rectTile) return;

    float rectWidth = 750.0f;
    try {
        float w = reinterpret_cast<TileGetFloatFn>(addr::kTileGetFloatValue)(rectTile, nullptr, addr::kTileValueWidth);
        if (w >= 200.0f && w <= 4096.0f) rectWidth = w;
    } catch (...) {
    }

    try {
        auto addTile = reinterpret_cast<MenuAddTileFn>(addr::kMenuAddTileFromTemplate);
        void* sub = addTile(hud, nullptr, rectTile, "template_justify_center_text", 0);
        if (sub && !IsBadReadPtr(sub, 8)) {
            ConfigureOverlayTile(sub, rectWidth, 0.0f);
            g_subTile = sub;
        }
        void* status = addTile(hud, nullptr, rectTile, "template_justify_center_text", 0);
        if (status && !IsBadReadPtr(status, 8)) {
            ConfigureOverlayTile(status, rectWidth, kHudStatusYOffset);
            g_statusTile = status;
        }
        void* menuTile = nullptr;
        if (!IsBadReadPtr(hud, 8))
            menuTile = *reinterpret_cast<void**>(static_cast<std::uint8_t*>(hud) + 4);
        void* icon = addTile(hud, nullptr, menuTile, "template_weapon_icon", 0);
        if (icon && !IsBadReadPtr(icon, 8)) {
            float screenW = 0.0f;
            if (menuTile && !IsBadReadPtr(menuTile, 8)) {
                try {
                    screenW = reinterpret_cast<TileGetFloatFn>(addr::kTileGetFloatValue)(
                        menuTile, nullptr, addr::kTileValueWidth);
                } catch (...) {
                    screenW = 0.0f;
                }
            }
            const float iconX = (screenW >= 640.0f) ? screenW - 56.0f : 940.0f;
            auto setFloat = reinterpret_cast<TileSetFloatFn>(addr::kTileSetFloatValue);
            setFloat(icon, nullptr, addr::kTileValueSystemColor, 0.0f, true);
            setFloat(icon, nullptr, addr::kTileValueX, iconX, true);
            setFloat(icon, nullptr, addr::kTileValueY, 18.0f, true);
            setFloat(icon, nullptr, addr::kTileValueWidth, 36.0f, true);
            setFloat(icon, nullptr, addr::kTileValueHeight, 36.0f, true);
            setFloat(icon, nullptr, 0x0FB8, -1.0f, true);
            setFloat(icon, nullptr, addr::kTileValueBrightness, kHudFullAlpha, true);
            setFloat(icon, nullptr, addr::kTileValueAlpha, 0.0f, true);
            setFloat(icon, nullptr, addr::kTileValueVisible, 0.0f, true);
            g_iconTile = icon;
            // Right-justified: its X is the text's right edge, just left of the icon.
            void* label = addTile(hud, nullptr, menuTile, "template_justify_right_text", 0);
            if (label && !IsBadReadPtr(label, 8)) {
                setFloat(label, nullptr, addr::kTileValueSystemColor, 1.0f, true);
                setFloat(label, nullptr, addr::kTileValueX, iconX - 8.0f, true);
                setFloat(label, nullptr, addr::kTileValueY, 26.0f, true);
                setFloat(label, nullptr, addr::kTileValueWrapWidth, 520.0f, true);
                setFloat(label, nullptr, addr::kTileValueBrightness, kHudFullAlpha, true);
                setFloat(label, nullptr, addr::kTileValueAlpha, 0.0f, true);
                setFloat(label, nullptr, addr::kTileValueVisible, 0.0f, true);
                g_iconLabelTile = label;
            }
        }
        Log("HUD overlay bound: hud=%p rect=%p sub=%p status=%p icon=%p label=%p width=%.0f",
            hud, rectTile, g_subTile, g_statusTile, g_iconTile, g_iconLabelTile, rectWidth);
    } catch (...) {
        g_subTile = nullptr;
        g_statusTile = nullptr;
        g_iconTile = nullptr;
        g_iconLabelTile = nullptr;
        Log("HUD overlay template attach failed; falling back to vanilla subtitle text tile");
    }
}

void SyncHudOverlay(bool forceClear = false) {
    const bool subtitleShown = !g_activeSubtitle.empty();
    const bool iconStatus = g_activeStatus.rfind("icon:", 0) == 0;
    // Word hints used to sit under the subtitle and collide with a wrapped line.
    // Icon states draw in the corner instead. A real sentence (an offer or request)
    // still waits until the subtitle is gone.
    const bool statusShown = !g_activeStatus.empty() && !subtitleShown && !iconStatus;
    const bool anyShown = subtitleShown || statusShown || iconStatus;
    if (!anyShown && !g_overlayWasVisible && !forceClear) return;
    const std::uint64_t now = NowMs();
    if (!forceClear && g_activeSubtitle == g_lastOverlaySubtitle && g_activeStatus == g_lastOverlayStatus &&
        now - g_lastOverlayWriteMs < 100)
        return;

    void** slot = reinterpret_cast<void**>(addr::kHUDMainMenuPtr);
    if (!slot || IsBadReadPtr(slot, sizeof(void*))) return;
    void* hud = *slot;
    if (!hud || IsBadReadPtr(hud, addr::kHudTileSubtitleRect + sizeof(void*))) return;

    auto* base = static_cast<std::uint8_t*>(hud);
    void* textTile = nullptr;
    void* rectTile = nullptr;
    if (!IsBadReadPtr(base + addr::kHudTileSubtitleText, sizeof(void*)))
        textTile = *reinterpret_cast<void**>(base + addr::kHudTileSubtitleText);
    if (!IsBadReadPtr(base + addr::kHudTileSubtitleRect, sizeof(void*)))
        rectTile = *reinterpret_cast<void**>(base + addr::kHudTileSubtitleRect);
    if (!rectTile || IsBadReadPtr(rectTile, 8)) return;

    try {
        EnsureOverlayTiles(hud, rectTile);
        auto setString = reinterpret_cast<TileSetStringFn>(addr::kTileSetStringValue);
        auto setFloat = reinterpret_cast<TileSetFloatFn>(addr::kTileSetFloatValue);

        if (anyShown) {
            // Fallout 3 Tile alpha (0x0FA9) is 0..255 (see 0x0064ECB0 / 0x00652000); 1.0f was 1/255 invisible.
            setFloat(rectTile, nullptr, addr::kTileValueVisible, 1.0f, true);
            setFloat(rectTile, nullptr, addr::kTileValueAlpha, kHudFullAlpha, true);

            const bool subOn = subtitleShown;
            if (g_subTile && !IsBadReadPtr(g_subTile, 8)) {
                setString(g_subTile, nullptr, addr::kTileValueString, g_activeSubtitle.c_str(), true);
                setFloat(g_subTile, nullptr, addr::kTileValueVisible, subOn ? 1.0f : 0.0f, true);
                setFloat(g_subTile, nullptr, addr::kTileValueAlpha, subOn ? kHudFullAlpha : 0.0f, true);
                setFloat(g_subTile, nullptr, addr::kTileValueBrightness, kHudFullAlpha, true);
                // Suppress Sentient.esp's placeholder "..." NAM1 on the vanilla tile while our line is active.
                if (subOn && textTile && !IsBadReadPtr(textTile, 8)) {
                    setString(textTile, nullptr, addr::kTileValueString, "", true);
                    setFloat(textTile, nullptr, addr::kTileValueVisible, 0.0f, true);
                }
            } else if (textTile && !IsBadReadPtr(textTile, 8)) {
                setString(textTile, nullptr, addr::kTileValueString, g_activeSubtitle.c_str(), true);
                setFloat(textTile, nullptr, addr::kTileValueVisible, 1.0f, true);
                setFloat(textTile, nullptr, addr::kTileValueAlpha, kHudFullAlpha, true);
                setFloat(textTile, nullptr, addr::kTileValueBrightness, kHudFullAlpha, true);
            }
            if (g_statusTile && !IsBadReadPtr(g_statusTile, 8)) {
                setString(g_statusTile, nullptr, addr::kTileValueString, statusShown ? g_activeStatus.c_str() : "", true);
                setFloat(g_statusTile, nullptr, addr::kTileValueVisible, statusShown ? 1.0f : 0.0f, true);
                setFloat(g_statusTile, nullptr, addr::kTileValueAlpha, statusShown ? kHudStatusAlpha : 0.0f, true);
                setFloat(g_statusTile, nullptr, addr::kTileValueBrightness, kHudFullAlpha, true);
            }
            if (g_iconTile && !IsBadReadPtr(g_iconTile, 8)) {
                const char* file = StatusIconFile(g_activeStatus);
                if (file) {
                    setString(g_iconTile, nullptr, addr::kTileValueFilename, file, true);
                    setFloat(g_iconTile, nullptr, addr::kTileValueSystemColor, 0.0f, true);
                    setFloat(g_iconTile, nullptr, addr::kTileValueVisible, 1.0f, true);
                    setFloat(g_iconTile, nullptr, addr::kTileValueAlpha, kHudFullAlpha, true);
                    setFloat(g_iconTile, nullptr, addr::kTileValueBrightness, kHudFullAlpha, true);
                } else {
                    setString(g_iconTile, nullptr, addr::kTileValueFilename, "", true);
                    setFloat(g_iconTile, nullptr, addr::kTileValueVisible, 0.0f, true);
                    setFloat(g_iconTile, nullptr, addr::kTileValueAlpha, 0.0f, true);
                }
                if (g_iconLabelTile && !IsBadReadPtr(g_iconLabelTile, 8)) {
                    const std::string label = file ? StatusIconLabel(g_activeStatus) : std::string();
                    const bool labelOn = !label.empty();
                    setString(g_iconLabelTile, nullptr, addr::kTileValueString, label.c_str(), true);
                    setFloat(g_iconLabelTile, nullptr, addr::kTileValueVisible, labelOn ? 1.0f : 0.0f, true);
                    setFloat(g_iconLabelTile, nullptr, addr::kTileValueAlpha, labelOn ? kHudFullAlpha : 0.0f, true);
                    setFloat(g_iconLabelTile, nullptr, addr::kTileValueBrightness, kHudFullAlpha, true);
                }
            } else if (!subtitleShown && !iconStatus && textTile && !IsBadReadPtr(textTile, 8)) {
                // If the second template could not be attached, use the vanilla
                // subtitle text tile as a status-only fallback. It never replaces
                // a Sentient subtitle, and it restores the player's feedback on
                // HUD layouts where only the vanilla tile is available.
                setString(textTile, nullptr, addr::kTileValueString, g_activeStatus.c_str(), true);
                setFloat(textTile, nullptr, addr::kTileValueVisible, statusShown ? 1.0f : 0.0f, true);
                setFloat(textTile, nullptr, addr::kTileValueAlpha, statusShown ? kHudStatusAlpha : 0.0f, true);
                setFloat(textTile, nullptr, addr::kTileValueBrightness, kHudFullAlpha, true);
            }
            g_lastOverlayStatus = g_activeStatus;
            g_lastOverlaySubtitle = g_activeSubtitle;
            g_lastOverlayWriteMs = now;
            g_overlayWasVisible = true;
        } else {
            if (g_subTile && !IsBadReadPtr(g_subTile, 8)) {
                setString(g_subTile, nullptr, addr::kTileValueString, "", true);
                setFloat(g_subTile, nullptr, addr::kTileValueVisible, 0.0f, true);
                setFloat(g_subTile, nullptr, addr::kTileValueAlpha, 0.0f, true);
            } else if (textTile && !IsBadReadPtr(textTile, 8)) {
                setString(textTile, nullptr, addr::kTileValueString, "", true);
                setFloat(textTile, nullptr, addr::kTileValueVisible, 0.0f, true);
            }
            if (g_statusTile && !IsBadReadPtr(g_statusTile, 8)) {
                setString(g_statusTile, nullptr, addr::kTileValueString, "", true);
                setFloat(g_statusTile, nullptr, addr::kTileValueVisible, 0.0f, true);
                setFloat(g_statusTile, nullptr, addr::kTileValueAlpha, 0.0f, true);
            }
            if (g_iconTile && !IsBadReadPtr(g_iconTile, 8)) {
                setFloat(g_iconTile, nullptr, addr::kTileValueVisible, 0.0f, true);
                setFloat(g_iconTile, nullptr, addr::kTileValueAlpha, 0.0f, true);
            }
            if (g_iconLabelTile && !IsBadReadPtr(g_iconLabelTile, 8)) {
                setString(g_iconLabelTile, nullptr, addr::kTileValueString, "", true);
                setFloat(g_iconLabelTile, nullptr, addr::kTileValueVisible, 0.0f, true);
                setFloat(g_iconLabelTile, nullptr, addr::kTileValueAlpha, 0.0f, true);
            }
            g_lastOverlaySubtitle.clear();
            g_lastOverlayStatus.clear();
            g_lastOverlayWriteMs = now;
            g_overlayWasVisible = false;
        }
    } catch (...) {
        Log("HUD subtitle tile write failed");
    }
}

void SetHudSubtitle(const std::string& text) {
    g_activeSubtitle = text;
    SyncHudOverlay(text.empty());
}

void ShowSubtitle(const std::string& speaker, const std::string& text) {
    std::string shown = SanitizeForFo3Hud(speaker.empty() ? text : speaker + ": " + text);
    if (shown.size() > 220) {
        std::size_t cut = shown.rfind(' ', 220);
        if (cut == std::string::npos || cut < 80) cut = 220;
        shown.resize(cut);
    }
    g_activeSubtitle = shown;
    SetHudSubtitle(shown);
}

void PlayFromSpeakers(const std::string& audio) {
    std::string path = GameRoot() + "Data\\";
    for (char c : audio) path += (c == '/') ? '\\' : c;
    if (GetFileAttributesA(path.c_str()) == INVALID_FILE_ATTRIBUTES) {
        Log("Voice playback ERROR: generated WAV is missing path=%s", path.c_str());
        return;
    }
    if (!PlaySoundA(path.c_str(), nullptr, SND_FILENAME | SND_ASYNC | SND_NODEFAULT))
        Log("Voice playback ERROR: PlaySound rejected generated WAV path=%s", path.c_str());
    else
        Log("Voice playback: verified WAV accepted by host audio path=%s", path.c_str());
}

void ReportLine(const LineSpec& s, LineFate fate) {
    if (g_lineReporter && !s.lineKey.empty()) g_lineReporter(s.lineKey, fate);
}

void Begin(const Line& line, LineFate fate) {
    const LineSpec& s = line.spec;
    const bool heard = fate == LineFate::Heard;
    double secs = s.seconds > 0.2 ? s.seconds : EstimateSeconds(s.text);
    ReportLine(s, fate);
    Log("Begin line: speaker=%s text=%.120s audio=%s ticket=%u state=%d%s", s.speaker.c_str(), s.text.c_str(),
        s.audioFile.empty() ? "-" : s.audioFile.c_str(), static_cast<unsigned>(line.ticket),
        line.ticket ? static_cast<int>(NpcVoiceState(line.ticket)) : -1, heard ? "" : " (out of the player's earshot)");
    if (!heard) SetHudSubtitle("");  // said where the player cannot hear: the game's 3D sound fades it, no words on screen
    else if (!line.subtitleShown) ShowSubtitle(s.speaker, s.text);
    if (!s.audioFile.empty()) {
        const int voiceState = line.ticket ? static_cast<int>(NpcVoiceState(line.ticket)) : -1;
        if (kUseVerifiedSpeakerFallback) {
            Log("Playback diagnostic: native FO3 dispatch explicitly bypassed; ticket=%u state=%d; using verified WAV fallback",
                static_cast<unsigned>(line.ticket), voiceState);
            if (!s.worldTalk) PlayFromSpeakers(s.audioFile);
        } else {
            bool fromNpc = line.ticket && voiceState == static_cast<int>(SlotState::Ready) &&
                           NpcVoiceSpeak(line.ticket, s.speakerRefId, s.toPlayer);
            if (fromNpc) BeginLineLook(s.speakerRefId, s.toPlayer, s.sceneRequest);
            Log("Begin line audio route=%s", fromNpc && !kBridgeNativeLipWithVerifiedWav ? "native-only" : "host-wav");
            if (fromNpc && kBridgeNativeLipWithVerifiedWav) {
                Log("Playback diagnostic: native FO3 lip calls returned; using verified WAV audio bridge ticket=%u",
                    static_cast<unsigned>(line.ticket));
                PlayFromSpeakers(s.audioFile);
            }
            if (fromNpc && !kBridgeNativeLipWithVerifiedWav)
                Log("Playback diagnostic: native FO3 3D speech accepted; desktop WAV bridge disabled ticket=%u",
                    static_cast<unsigned>(line.ticket));
            if (!fromNpc && line.ticket)
                Log("Playback diagnostic: NPC voice ticket=%u not ready (state=%d); using verified WAV audio bridge",
                    static_cast<unsigned>(line.ticket), voiceState);
            // World talk is said by its NPC or not at all: a flat desktop WAV would not fade with distance.
            if (!fromNpc && s.worldTalk) Log("World talk line has no NPC voice; not played through the speakers: %s", s.speaker.c_str());
            else if (!fromNpc) PlayFromSpeakers(s.audioFile);
        }
    }
    if (s.speakerRefId) g_lastSpeaker = s.speakerRefId;
    g_lineEndsAt = NowMs() + static_cast<std::uint64_t>(secs * 1000.0) + 250;
    g_lineSilent = s.audioFile.empty();
    g_lineSpeaker = s.speaker;
    g_lineActive = true;
}

}  // namespace

void HudMessage(const std::string& text, float seconds) {
    if (text.empty()) return;
    std::string clean = SanitizeForFo3Hud(text);
    char buf[224] = {};
    strncpy_s(buf, clean.c_str(), sizeof(buf) - 1);
    try {
        reinterpret_cast<QueueUIMessageFn>(addr::kQueueUIMessage)(buf, 0, nullptr, nullptr, seconds);
    } catch (...) {
        Log("QueueUIMessage failed");
    }
}

void SetHudStatus(const std::string& text) {
    std::string clean = SanitizeForFo3Hud(text);
    if (g_activeStatus == clean) return;
    g_activeStatus = clean;
    Log("HUD status: %.120s", clean.c_str());
    SyncHudOverlay(g_activeSubtitle.empty());
}

void SetLineReporter(void (*report)(const std::string& lineKey, LineFate fate)) { g_lineReporter = report; }

void QueueLine(const LineSpec& spec) {
    if (spec.text.empty()) {
        Log("Queue line skipped: empty text audio=%s", spec.audioFile.empty() ? "-" : spec.audioFile.c_str());
        ReportLine(spec, LineFate::Dropped);
        return;
    }
    Line line;
    line.spec = spec;
    line.queuedAt = NowMs();
    if (!spec.audioFile.empty() && spec.speakerRefId && spec.voiceTypeId) line.ticket = NpcVoicePrepare(spec.audioFile, spec.voiceTypeId);
    Log("Queue line: speaker=%s text=%.120s audio=%s ref=%08X voice=%08X ticket=%u", spec.speaker.c_str(), spec.text.c_str(),
        spec.audioFile.empty() ? "-" : spec.audioFile.c_str(), static_cast<unsigned>(spec.speakerRefId),
        static_cast<unsigned>(spec.voiceTypeId), static_cast<unsigned>(line.ticket));
    g_lines.push_back(line);
}

void QueueLine(const std::string& speaker, const std::string& text, const std::string& audioFile, double seconds) {
    LineSpec s;
    s.speaker = speaker;
    s.text = text;
    s.audioFile = audioFile;
    s.seconds = seconds;
    QueueLine(s);
}

void StopAllLines(bool touchWorld) {
    EndLineLook(touchWorld);
    for (const Line& queued : g_lines) ReportLine(queued.spec, LineFate::Dropped);
    g_lines.clear();
    g_lineActive = false;
    g_activeSubtitle.clear();
    PlaySoundA(nullptr, nullptr, 0);
    SetHudSubtitle("");
}

bool LinesPlaying() { return g_lineActive || !g_lines.empty(); }

// The scene ended (its people broke up, or the player went through a door): its lines still waiting are not said.
void DropSceneLines(std::uint32_t sceneRequest) {
    if (!sceneRequest) return;
    bool shownWaiting = false;
    for (auto it = g_lines.begin(); it != g_lines.end();) {
        if (it->spec.sceneRequest != sceneRequest) {
            ++it;
            continue;
        }
        shownWaiting = shownWaiting || it->subtitleShown;
        ReportLine(it->spec, LineFate::Dropped);
        Log("Scene line dropped (the scene ended): %s", it->spec.speaker.c_str());
        it = g_lines.erase(it);
    }
    if (shownWaiting && !g_lineActive) {
        g_activeSubtitle.clear();
        SetHudSubtitle("");
    }
}

double CurrentLineSecondsLeft() {
    if (!g_lineActive) return 0.0;
    std::uint64_t now = NowMs();
    return now >= g_lineEndsAt ? 0.0 : static_cast<double>(g_lineEndsAt - now) / 1000.0;
}

std::uint32_t LastSpeakerRefId() { return g_lastSpeaker; }

bool CurrentLineSilent() { return g_lineActive && g_lineSilent; }

std::string CurrentLineSpeaker() { return g_lineActive ? g_lineSpeaker : std::string(); }

std::size_t QueuedLines() { return g_lines.size(); }

void PresentationTick() {
    if (g_lineActive && NowMs() < g_lineEndsAt) {
        TickLineLook();
        SyncHudOverlay();
        return;
    }
    const bool ended = g_lineActive;
    g_lineActive = false;
    if (ended) EndLineLook(true);
    if (g_lines.empty()) {
        if (ended) {
            SetHudSubtitle("");
        } else {
            SyncHudOverlay();
        }
        return;
    }
    Line& next = g_lines.front();
    const std::uint64_t now = NowMs();
    // World talk is heard, said out of the player's earshot (a conversation goes on when the player walks away), or
    // dropped. Once its words are on screen the line is said as heard.
    if (next.spec.worldTalk && next.spec.speakerRefId && !next.subtitleShown) {
        if (now >= next.fateAt) {
            next.fate = WorldLineFate(next.spec.speakerRefId, next.spec.sceneRequest);
            next.fateAt = now + 300;
        }
        if (next.fate == LineFate::Dropped) {
            ReportLine(next.spec, LineFate::Dropped);
            g_lines.pop_front();
            SetHudSubtitle("");
            return;
        }
        if (next.fate == LineFate::Waiting) {  // its NPC is still walking over to the others
            SyncHudOverlay();
            return;
        }
    }
    // The mouth file can still be encoding. Show the words now; start Say only after the pair is stable.
    if (next.ticket && NpcVoiceState(next.ticket) == SlotState::Pending && now - next.queuedAt < kMaxVoiceWaitMs) {
        if (!next.subtitleShown && next.fate == LineFate::Heard) {
            Log("Presentation waiting for voice ticket=%u; showing subtitle while pending", static_cast<unsigned>(next.ticket));
            ShowSubtitle(next.spec.speaker, next.spec.text);
            next.subtitleShown = true;
        } else {
            SyncHudOverlay();
        }
        return;
    }
    if (next.ticket && NpcVoiceState(next.ticket) == SlotState::Pending)
        Log("Playback diagnostic: voice ticket=%u exceeded wait window; lip pair stays uncopied and the wav is the fallback",
            static_cast<unsigned>(next.ticket));
    Line line = next;
    g_lines.pop_front();
    Begin(line, line.subtitleShown ? LineFate::Heard : line.fate);
}

}  // namespace fo3ai
