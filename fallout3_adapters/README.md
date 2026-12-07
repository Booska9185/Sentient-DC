# Morrowind engine adapters

This package is intentionally limited to read-only observation normalization.
It accepts the JSON-like payloads emitted by the current MWSE IPC bridge and
the current OpenMW `sent_serialize.lua` / tracker files and returns versioned
`sentient_core.engine_observation` records. Event payloads are returned as
versioned `sentient_core.event_envelope` records.

The shared `sentient_core` package now owns persistence, scheduling, perception,
and provider contracts. The adapter output remains JSON-compatible so it can be
introduced behind the current IPC protocol without changing the live trackers.

Integration assumptions:

- `active_cell`, `player`, `target`, and `nearby_entities` are accepted as the
  shared IPC/environment shape. `player_data` and `target_data` are accepted
  for the dialogue/event requests used by the current bridge.
- OpenMW may provide `player_data` and `nearby_entities` in IPC events, or the
  current `environment`, `player_tracker`, and `entity_tracker` file shapes.
- `id`, `recordId`, `formId`, `FormID`, `ref_id`, `entity_id`, and related
  identifiers are preserved in `engine_ids`; the complete original payload is
  preserved under `source_payload` at both envelope and record level.
- Missing engine data is `None`; adapters do not invent a FormID, timestamp,
  event ID, line-of-sight result, detection result, quest state, or faction.
- Action capabilities are intentionally empty. `adapter.actions.execute(...)`
  fails closed until a separate gameplay-action contract is approved.
