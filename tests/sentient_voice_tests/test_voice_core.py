import pytest

from voice_core import (
    ArtifactValidationError,
    LipSyncArtifact,
    LipSyncCue,
    MicrophoneConfig,
    NPCVoiceIdentity,
    SubtitleSegment,
    VoiceConfigurationError,
    VoicePipelineConfig,
    VoiceProfile,
    VoiceProfileResolver,
    VoiceServiceStatus,
    VoiceServiceUnavailableError,
    WhisperServerConfig,
    XTTSConfig,
    audio_cache_key,
    normalize_transcript,
    validate_lipsync_artifact,
)
from voice_core.subtitles import SubtitleTrack


def test_config_validation_requires_confirmed_endpoints() -> None:
    assert MicrophoneConfig().hotkey == "V"
    valid = VoicePipelineConfig(
        microphone=MicrophoneConfig(),
        whisper=WhisperServerConfig(),
        xtts=XTTSConfig(),
    )
    valid.validate()

    invalid = VoicePipelineConfig(
        microphone=MicrophoneConfig(),
        whisper=WhisperServerConfig(service_url="not-a-url", language="fr"),
        xtts=XTTSConfig(service_url="not-a-url", model="other"),
    )
    with pytest.raises(VoiceConfigurationError, match="WHISPER_SERVER_URL"):
        invalid.validate()


def test_required_service_unavailability_is_a_hard_diagnostic() -> None:
    config = VoicePipelineConfig(
        microphone=MicrophoneConfig(),
        whisper=WhisperServerConfig(),
        xtts=XTTSConfig(),
    )
    with pytest.raises(VoiceServiceUnavailableError, match="XTTS service"):
        config.require_ready(VoiceServiceStatus(True, True, False))


def test_audio_cache_identity_is_stable_and_includes_voice_semantics() -> None:
    first = audio_cache_key("  Ash   storms.\n", "dunmer_female", "ref-dunmer-f")
    same = audio_cache_key("Ash storms.", "DUNMER_FEMALE", "REF-DUNMER-F")
    different_text = audio_cache_key("Ash storms!", "dunmer_female", "ref-dunmer-f")
    different_reference = audio_cache_key("Ash storms.", "dunmer_female", "ref-dunmer-m")

    assert first == same
    assert first != different_text
    assert first != different_reference
    assert first.startswith("xtts-v1:")


def test_voice_profile_resolution_uses_specificity_then_generic_profile() -> None:
    named = VoiceProfile("fargoth", "ref-fargoth")
    ghost = VoiceProfile("ghost", "ref-ghost")
    creature = VoiceProfile("cliff_racer", "ref-cliff-racer")
    race_gender = VoiceProfile("dunmer_female", "ref-dunmer-f")
    generic = VoiceProfile("morrowind.generic", "ref-generic")
    resolver = VoiceProfileResolver(
        named_profiles={"Fargoth": named},
        archetype_profiles={"ghost": ghost},
        creature_profiles={"cliff racer": creature},
        race_gender_profiles={("Dunmer", "female"): race_gender},
        generic_profile=generic,
    )

    assert resolver.resolve(NPCVoiceIdentity(named_npc="FARGOTH")).matched_by == "named_npc"
    assert resolver.resolve(NPCVoiceIdentity(is_ghost=True, race="Dunmer")).profile == ghost
    assert resolver.resolve({"creature_type": "Cliff Racer"}).profile == creature
    assert resolver.resolve({"race": "Dunmer", "gender": "Female"}).profile == race_gender
    fallback = resolver.resolve({"race": "unknown", "gender": "unknown"})
    assert fallback.profile == generic
    assert fallback.is_generic_fallback


def test_transcript_normalization_only_canonicalizes_text_shape() -> None:
    assert normalize_transcript("  Sera,\n\twelcome\u00a0to   Vvardenfell.  ") == "Sera, welcome to Vvardenfell."
    assert normalize_transcript("\x00  ") == ""


def test_lipsync_artifact_validation_checks_pairing_timing_and_visemes() -> None:
    artifact = LipSyncArtifact(
        audio_cache_key="xtts-v1:abc",
        duration_seconds=1.0,
        cues=(
            LipSyncCue(0.0, 0.4, "A"),
            LipSyncCue(0.4, 0.9, "E"),
        ),
    )
    assert validate_lipsync_artifact(artifact, expected_cache_key="xtts-v1:abc", expected_duration_seconds=1.02)

    with pytest.raises(ArtifactValidationError, match="does not match"):
        validate_lipsync_artifact(artifact, expected_cache_key="xtts-v1:wrong")
    with pytest.raises(ArtifactValidationError, match="overlaps"):
        validate_lipsync_artifact(
            LipSyncArtifact(
                audio_cache_key="xtts-v1:abc",
                duration_seconds=1.0,
                cues=(LipSyncCue(0.0, 0.6, "A"), LipSyncCue(0.5, 0.9, "E")),
            )
        )


def test_subtitle_segments_require_timestamps_and_audio_cache_keys() -> None:
    track = SubtitleTrack(
        (
            SubtitleSegment(0, 0.0, 0.8, "Hello", "xtts-v1:a"),
            SubtitleSegment(1, 0.8, 1.4, "Sera", "xtts-v1:b"),
        )
    )
    track.validate()
    with pytest.raises(ArtifactValidationError, match="audio_cache_key"):
        SubtitleTrack((SubtitleSegment(0, 0.0, 0.5, "Hello", ""),)).validate()
