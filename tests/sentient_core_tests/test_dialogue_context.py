"""The NPC dialogue context: only what applies, from the canonical observation, with changes
reported once in the turn message."""
from __future__ import annotations

from pathlib import Path

import pytest

import prompt_generator
from fallout3_adapters.normalization import normalize_event, normalize_observation
from sentient_core import dialogue_context as dc
from sentient_core.snapshot import observations_from_canonical

ACCENT = (
    "Characters must exhibit distinct speech patterns: Ghouls speak with raspy gallows humor and call humans "
    "'smoothskins' when annoyed. Super mutants must speak in short, blunt, broken sentences and refer to humans as "
    "'puny humans'. Other backgrounds have distinct profiles: Brotherhood soldiers are clipped and disciplined; "
    "raiders are crude and mocking."
)

CONFIGS = {
    "npc": {
        "dialogue_guidelines": "Speak like a living person.",
        "accent_guidelines": ACCENT,
        "romance_guidelines": "Romance must be earned.",
        "system_templates": {
            "npc_base": "You are the NPC {display_name}. Speak to the player directly.",
            "npc_constraints": [
                "- NO NARRATION IN DIALOGUE: Spoken dialogue only.",
                "- CAPS & BARTER REACTION DIRECTIVE: Thank the player and append '[GIVE_ITEM: Caps001, count]'.",
                "- WASTELAND FORMS OF ADDRESS: Say 'friend'.",
                "- SOCIAL & ROMANTIC BOUNDARIES: Keep your dignity.",
                "- A BRAND NEW RULE: Always applies.",
            ],
        },
    },
    "rules": {"strict_formatting": "No asterisks."},
    "mod": {"custom_directions": ["- Stay in character.", "- Female characters become romantic with rapport."]},
    "lore": {"general_lore": "The Capital Wasteland is the ruin of Washington, D.C."},
}


def _observation(**changes) -> dict:
    request = {
        "active_cell": "Megaton",
        "player_data": {
            "name": "Booska", "race": "Khajiit", "gender": "Female", "class": "Thief", "level": 3,
            "inventory": [{"id": "gold_001", "name": "Gold", "count": 50}],
            "equipped_gear": [{"id": "common_shirt_01", "name": "Common Shirt"}],
        },
        "target_data": {
            "id": "fargoth", "name": "Fargoth", "race": "wood elf", "gender": "Male", "class": "Commoner", "level": 2,
            "inventory": [{"id": "common_ring_04", "name": "Common Ring", "count": 1}],
        },
        "nearby_entities": [
            {"id": "hrisskar", "name": "Hrisskar Flat-Foot", "type": "NPC", "distance": 300},
            {"id": "flora_bc_mushroom_08", "name": "flora_bc_mushroom_08", "type": "Container", "distance": 100},
            {"id": "sound_swamp_2", "name": "sound_swamp_2", "type": "Activator", "distance": 120},
            {"id": "mudcrab", "name": "Mudcrab", "type": "Creature", "distance": 900},
            {"id": "far_guard", "name": "Guard", "type": "NPC", "distance": 4000},
        ],
    }
    for key, value in changes.items():
        if key in ("player_data", "target_data"):
            request[key] = {**request[key], **value}
        else:
            request[key] = value
    return normalize_observation(request, engine="openmw", adapter="test")["observations"]


@pytest.fixture(autouse=True)
def npc_engine_off(monkeypatch):
    """These tests check dialogue_context's own prompt, so the NPC engine is off for them.

    The engine is one object for the whole process, and importing main.py switches it on (other test files do),
    so these results used to depend on which tests ran first. Gives the running engine, if any, to tests that
    want it.
    """
    engine = dc._npc_mind
    running = engine.mind() if engine else None
    if engine:
        monkeypatch.setattr(engine, "_MIND", None)
    return running


FARGOTH = dc.Speaker(npc_id="fargoth", name="Fargoth", personality=("Jumpy and gossipy.", "Get his ring back."))
QUESTS = {"short_term": ["Journal: Fargoth lost his ring near the lighthouse."], "intermediate_chunks": []}


def _start(text="Hello.", *, observation=None, memory=None, **turn) -> dc.DialogueContext:
    return dc.start_context(
        FARGOTH, observation or _observation(), memory or {}, {"short_term": []}, QUESTS, CONFIGS,
        dc.Turn(text=text, **turn),
    )


def test_rules_keep_their_wording_and_unknown_rules_always_apply() -> None:
    library = dc.rule_library(CONFIGS)

    assert "- NO NARRATION IN DIALOGUE: Spoken dialogue only." in library[dc.CORE]
    assert "- A BRAND NEW RULE: Always applies." in library[dc.CORE]
    assert "- Stay in character." in library[dc.CORE]
    assert library["trade"][0].startswith("- CAPS & BARTER REACTION DIRECTIVE")
    assert library["trade"][1:] == list(dc.ITEM_TAG_RULES)
    assert "- Female characters become romantic with rapport." in library["romance"]


CONFIG_DIR = Path(__file__).resolve().parents[2] / "Data" / "FOSE" / "Plugins" / "Sentient" / "config"


def test_every_rule_in_the_player_config_is_sent_in_exactly_one_group() -> None:
    configs = prompt_generator.load_customization_files(str(CONFIG_DIR))
    library = dc.rule_library(configs)
    rules = configs["npc"]["system_templates"]["npc_constraints"]

    for rule in rules:
        assert sum(rule.strip() in lines for lines in library.values()) == 1, rule


def test_race_speech_keeps_only_this_race() -> None:
    ghoul = dc.race_speech(ACCENT, "Ghoul")
    mutant = dc.race_speech(ACCENT, "Super Mutant")
    human = dc.race_speech(ACCENT, "Caucasian")

    assert ghoul.startswith("Ghouls speak with raspy gallows humor") and "Super mutants" not in ghoul
    assert "broken sentences" in mutant and "Ghouls" not in mutant
    # Background profiles name no race, so every speaker keeps them.
    assert "Brotherhood soldiers are clipped" in ghoul and "Brotherhood soldiers are clipped" in mutant
    assert human == "Other backgrounds have distinct profiles: Brotherhood soldiers are clipped and disciplined; raiders are crude and mocking."
    assert dc.race_speech("Speak with a regional accent.", "Caucasian") == "Speak with a regional accent."


def test_situation_groups_follow_the_words_the_job_the_race_and_the_scene() -> None:
    plain = _observation()

    def groups(text="Hello.", observation=plain, speaker=FARGOTH, memory=None, **turn):
        return dc.situation_groups(speaker, observation, memory or {}, dc.Turn(text=text, **turn))

    assert "trade" not in groups()
    assert "trade" in groups("Can I buy something?")
    assert "trade" in groups("Is that your ring?")  # an item one of them carries
    assert "trade" in groups(observation=_observation(target_data={"class": "Merchant"}))
    assert "address" in groups(observation=_observation(target_data={"race": "Ghoul"}))
    assert "greeting" in groups(greeting=True)
    assert "creatures" in groups()  # the mudcrab is within earshot
    corpse = {"id": "dead_guy", "name": "Processus Vitellius", "type": "Corpse", "distance": 200}
    assert "crime" in groups(observation=_observation(nearby_entities=[corpse]))
    assert groups(speaker=dc.Speaker(npc_id="mudcrab", name="Mudcrab", is_creature=True)) == set()

    remembered = {"long_term_summary": "Booska helped her with the guar."}
    she = _observation(target_data={"gender": "Female"})
    assert "romance" in groups(observation=she, memory=remembered)
    assert "romance" not in groups(memory=remembered)


def test_a_new_conversation_states_only_what_the_game_sent() -> None:
    prompt = _start(greeting=True).system_prompt

    assert prompt.startswith(dc.OPENING)
    assert "- NO NARRATION IN DIALOGUE: Spoken dialogue only." in prompt
    assert "You are the NPC Fargoth." in prompt
    assert "- You are a male Wood Elf Commoner, level 2." in prompt
    assert "- Location: Megaton. Megaton: clanking scrap-metal walls" in prompt
    assert "- The player: Booska, a female Khajiit Thief, level 3. Wearing: Common Shirt." in prompt
    assert "- Within earshot: Hrisskar Flat-Foot (close by), Mudcrab (creature)." in prompt
    assert "flora_bc_mushroom" not in prompt and "sound_swamp" not in prompt and "Guard" not in prompt
    assert "renown" not in prompt.lower() and "bounty" not in prompt.lower() and "Disposition" not in prompt
    assert "- You carry: Common Ring." in prompt
    assert "### Player Inventory" not in prompt and "CAPS & BARTER" not in prompt
    assert "### The player's quest journal (background only" in prompt
    assert "- Fargoth lost his ring near the lighthouse." in prompt
    assert "### Greeting the player" not in prompt  # no greeting rule in this test config


def test_trade_at_the_start_lists_both_inventories_with_ids() -> None:
    context = _start("Want to buy something?")

    assert "trade" in context.groups
    assert "### Trade, gifts and items" in context.system_prompt
    assert "### Player Inventory\n- Gold x50 (ID: gold_001)" in context.system_prompt
    assert "### Target Inventory\n- Common Ring x1 (ID: common_ring_04)" in context.system_prompt
    assert "- You carry:" not in context.system_prompt


def test_a_continuing_turn_adds_new_rules_once_and_reports_what_changed() -> None:
    context = _start()

    def turn(text, observation):
        return dc.continue_context(context, FARGOTH, observation, {}, {"short_term": []}, CONFIGS, dc.Turn(text=text))

    first = turn("How much for that ring?", _observation())
    assert "### Trade, gifts and items" in first and "### Player Inventory" in first
    assert not [line for line in turn("Fifty drakes?", _observation()) if "GOLD & BARTER" in line]

    traded = _observation(
        player_data={"inventory": [{"id": "gold_001", "name": "Gold", "count": 40}, {"id": "common_ring_04", "name": "Common Ring", "count": 1}]},
        target_data={"inventory": [{"id": "gold_001", "name": "Gold", "count": 10}], "disposition": 62},
        nearby_entities=[{"id": "vodunius", "name": "Vodunius Nuccius", "type": "NPC", "distance": 500}],
    )
    changes = turn("Deal.", traded)
    assert changes[0] == "### What changed since you last spoke"
    assert "- The player gained: Common Ring x1 (ID: common_ring_04)." in changes
    assert "- The player lost: Gold x10 (ID: gold_001)." in changes
    assert "- You gained: Gold x10 (ID: gold_001)." in changes
    assert "- Your disposition toward the player is now 62 (Friendly / Warm & Receptive)." in changes
    assert "- Now within earshot: Vodunius Nuccius." in changes
    assert "- No longer within earshot: Hrisskar Flat-Foot, Mudcrab." in changes
    assert turn("Thanks.", traded) == []


def test_tracked_dialogue_reaches_other_npcs_but_is_not_echoed_back_or_repeated() -> None:
    rumor = "Booska spoke with Hrisskar Flat-Foot about 'latest rumors', who responded: 'Watch the docks.'"
    action_log = {"short_term": [
        rumor,
        "Booska spoke with Fargoth, who said: \"Hello, outlander.\"",
        "Booska handed over 10 Gold to Fargoth.",
        "Booska attacked Fargoth.",
        rumor,
    ]}
    prompt = dc.start_context(FARGOTH, _observation(), {}, action_log, {}, CONFIGS, dc.Turn(text="Hi.")).system_prompt

    assert prompt.count("latest rumors") == 1
    assert "- Booska attacked Fargoth." in prompt
    assert "who said" not in prompt and "handed over" not in prompt


def test_a_repeated_vanilla_exchange_reaches_the_model_once() -> None:
    rumor = [{"role": "user", "text": "latest rumors"}, {"role": "model", "text": "Hrisskar is hiding something."}]
    history = rumor + [{"role": "user", "text": "Hi"}, {"role": "model", "text": "Hello."}] + rumor + [{"role": "user", "text": "Bye"}]

    assert dc.conversation_messages(history) == history[2:]


def test_dialogue_events_keep_the_npc_being_addressed() -> None:
    event = normalize_event(
        {
            "command": "dialogue", "prompt": "Hello.", "npc_id": "fargoth",
            "player_data": {"name": "Booska"}, "nearby_entities": [],
            "target_data": {"id": "fargoth", "name": "Fargoth", "race": "wood elf"},
        },
        engine="openmw", adapter="test",
    )

    assert observations_from_canonical(event)["target"]["name"] == "Fargoth"


def test_greeting_with_raw_prompt_does_not_trigger_factions_group() -> None:
    factionless = _observation(target_data={"id": "fargoth", "name": "Fargoth", "class": "Commoner", "factions": None})
    groups = dc.situation_groups(FARGOTH, factionless, {}, dc.Turn(text="Greet the player.", greeting=True, recent=()))

    assert "greeting" in groups
    assert "factions" not in groups


def test_esm_canon_index_covers_named_npcs_across_the_wasteland_with_zero_llm_tokens() -> None:
    # Canon extracted from Fallout3.esm and the DLC masters covers named NPCs far beyond the hand-written ones
    assert len(prompt_generator.CANONICAL_NPC_LORE) > 2000

    moira = prompt_generator.get_canonical_npc_lore("moirabrown", "Moira Brown")
    assert moira is not None
    assert moira["name"] == "Moira Brown"
    assert moira["cell"] == "Megaton"
    assert "Craterside" in moira["residence"]
    assert moira.get("canon_facts")

    three_dog = prompt_generator.get_canonical_npc_lore("threedog")
    assert three_dog is not None
    assert "Galaxy News Radio" in three_dog["residence"]
    assert "hear the truth" in three_dog["canon_facts"]

    speaker = dc.Speaker(
        npc_id="threedog",
        name="Three Dog",
        personality=("Loud, righteous radio DJ.", "Keep fighting the good fight."),
        canon=three_dog,
    )
    obs = _observation(
        active_cell="GNR Studios",
        target_data={"id": "threedog", "name": "Three Dog", "race": "African American", "gender": "Male", "class": "Entrepreneur", "level": 10},
    )
    ctx = dc.start_context(speaker, obs, {}, {"short_term": []}, {}, CONFIGS, dc.Turn(text="Hello."))
    assert "CANONICAL RESIDENCE & LORE (GROUND TRUTH - YOU MUST OBEY THIS):" in ctx.system_prompt
    assert "Galaxy News Radio Studios" in ctx.system_prompt
    assert "- Personal Canon & Vanilla Lore:" in ctx.system_prompt


def test_build_listen_scene_prompt_preserves_privacy_direction_sheets_and_budget() -> None:
    strict_privacy = (
        "STRICT PRIVACY (no line of sight, ~420 units away, Sneak 55): "
        "None of the speakers have both line of sight to the player and detection of the player. "
        "The player CANNOT be included in this conversation."
    )
    eavesdrop_privacy = (
        "EAVESDROP PRIVACY (no line of sight right now, ~380 units away, Sneak 40, recently spotted by Arrille): "
        "None of the speakers can see the player right now, and they MUST NOT greet, address, glance at, "
        "or speak to the player."
    )
    sheets = [
        "- Arrille (High Elf Trader, Seyda Neen): sharp-eyed merchant managing customs and ledger stock.",
        "- Hrisskar Flat-Foot (Nord Guard, Imperial Legion): loud gambler nursing unpaid debts.",
    ]
    dm_direction = "ACTIVE SCENE BEAT: Hrisskar presses Arrille about a delayed liquor shipment from Balmora."

    strict_prompt = dc.build_listen_scene_prompt(
        npc_names=["Arrille", "Hrisskar Flat-Foot"],
        participant_sheets=sheets,
        is_continue=False,
        custom_sys_prompt=dm_direction,
        action_log={"short_term": ["Player entered Arrille's Tradehouse."], "long_term_summary": ""},
        quest_log={"short_term": [], "intermediate_chunks": []},
        env_context="Cell: Seyda Neen, Arrille's Tradehouse\nTime: Evening",
        db_ref_entries=["Arrille's Tradehouse: local general store in Seyda Neen."],
        custom_lore_entries=["Imperial excise patrols increased along the Bitter Coast."],
        configs=CONFIGS,
        stealth_context=strict_privacy,
        participant_relationships="Arrille dislikes Hrisskar's gambling debts.",
    )

    assert strict_privacy in strict_prompt
    assert "STRICT PRIVACY" in strict_prompt
    assert "Speaker Name: spoken line" in strict_prompt
    assert "3 to 6" in strict_prompt
    assert "under 16 words" in strict_prompt
    assert "no [TAGS]" in strict_prompt
    assert "no *actions*" in strict_prompt
    assert dm_direction in strict_prompt
    assert sheets[0] in strict_prompt and sheets[1] in strict_prompt
    assert "Arrille dislikes Hrisskar's gambling debts." in strict_prompt
    assert "## Quest Context" not in strict_prompt  # empty sections are omitted
    assert "- Local chronicle:" not in strict_prompt
    assert "\nNone" not in strict_prompt
    assert "## Continuation" not in strict_prompt

    # Prefix-friendly continuation appends continuation directive without altering the static prefix.
    continued_prompt = dc.build_listen_scene_prompt(
        npc_names=["Arrille", "Hrisskar Flat-Foot"],
        participant_sheets=sheets,
        is_continue=True,
        custom_sys_prompt=dm_direction,
        action_log={"short_term": ["Player entered Arrille's Tradehouse."]},
        quest_log={"short_term": ["Journal: Fargoth lost his ring."]},
        env_context="Cell: Seyda Neen, Arrille's Tradehouse",
        stealth_context=eavesdrop_privacy,
    )
    assert eavesdrop_privacy in continued_prompt
    assert "EAVESDROP PRIVACY" in continued_prompt
    assert "## Continuation" in continued_prompt
    assert "deepen" in continued_prompt.lower() and "escalate" in continued_prompt.lower()
    assert "Fargoth lost his ring." in continued_prompt
    assert strict_prompt.splitlines()[:6] == continued_prompt.splitlines()[:6]

    # Compact token budget: significantly leaner than legacy prompt_generator.build_listen_prompt.
    legacy_prompt = prompt_generator.build_listen_prompt(
        npc_names=["Arrille", "Hrisskar Flat-Foot"],
        participant_sheets=sheets,
        is_continue=False,
        custom_sys_prompt=dm_direction,
        action_log={"short_term": ["Player entered Arrille's Tradehouse."], "long_term_summary": ""},
        quest_log={"short_term": [], "intermediate_chunks": []},
        env_context="Cell: Seyda Neen, Arrille's Tradehouse\nTime: Evening",
        db_ref_entries=["Arrille's Tradehouse: local general store in Seyda Neen."],
        custom_lore_entries=["Imperial excise patrols increased along the Bitter Coast."],
        world_id="test_world",
        configs=CONFIGS,
        stealth_context=strict_privacy,
        participant_relationships="Arrille dislikes Hrisskar's gambling debts.",
    )
    assert len(strict_prompt) < len(legacy_prompt)
    assert len(strict_prompt) < 3500

    # Solo speaker uses concise solo private-mutter framing.
    solo_prompt = dc.build_listen_scene_prompt(
        npc_names=["Fargoth"],
        participant_sheets=["- Fargoth (Bosmer Commoner): nervous about his missing ring."],
        stealth_context=strict_privacy,
    )
    assert "alone" in solo_prompt.lower()
    assert "Fargoth" in solo_prompt
    assert "STRICT PRIVACY" in solo_prompt


def test_build_scene_description_prompt_is_lean_atmospheric_and_grounded() -> None:
    prompt = dc.build_scene_description_prompt(
        dm_prompt="Adopt a grounded, atmospheric Third Era chronicler voice.",
        custom_sys_prompt="Emphasize dusk fog rolling off the Bitter Coast.",
        env_context="Cell: Seyda Neen\nWeather: Foggy\nNearby: Fargoth, Imperial Guard",
        action_log={
            "short_term": ["Booska walked toward the lighthouse.", "Booska walked toward the lighthouse."],
            "long_term_summary": "Booska recently disembarked the prison ship.",
        },
        quest_log={
            "short_term": ["Journal: Deliver the package to Caius Cosades in Balmora."],
            "intermediate_chunks": ["Fargoth thanked Booska for returning his ring."],
        },
        configs=CONFIGS,
    )

    assert "2 to 3" in prompt
    assert "Capital Wasteland" in prompt
    assert "fourth wall" in prompt.lower()
    assert "never repeat prior scene descriptions" in prompt.lower()
    assert "Cell: Seyda Neen" in prompt
    assert prompt.count("Booska walked toward the lighthouse.") == 1
    assert "Deliver the package to Caius Cosades in Balmora." in prompt
    assert "Fargoth thanked Booska for returning his ring." in prompt
    assert "Female characters become romantic" not in prompt  # romance rule excluded from scene description
    assert len(prompt) < 2500

    minimal = dc.build_scene_description_prompt(env_context="Cell: Balmora")
    assert "Cell: Balmora" in minimal
    assert "## Recent Actions" not in minimal
    assert "## Quest Context" not in minimal
    assert "## Tone & Voice" not in minimal


def test_build_baseline_personality_is_deterministic_role_grounded_and_clean() -> None:
    guard_a = dc.build_baseline_personality("Megaton Guard", race="Caucasian", class_name="Guard", faction="Megaton", cell="Megaton")
    guard_b = dc.build_baseline_personality("Megaton Guard", race="Caucasian", class_name="Guard", faction="Megaton", cell="Megaton")
    assert guard_a == guard_b  # deterministic SHA-256 seeding

    merchant = dc.build_baseline_personality("Moira Brown", race="Caucasian", class_name="Merchant", faction="",
                                             cell="Megaton, Craterside Supply")
    scientist = dc.build_baseline_personality("Madison Li", race="Asian", class_name="Scientist", faction="Rivet City Science Team",
                                              cell="Rivet City, Science Lab")
    raider = dc.build_baseline_personality("Raider", race="Hispanic", class_name="Raider", faction="Raiders",
                                           cell="Springvale School")
    settler = dc.build_baseline_personality("Wasteland Settler", race="African American", class_name="Settler", faction="",
                                            cell="Arefu")
    creature = dc.build_baseline_personality("Radscorpion", race="Creature", class_name="Creature", faction="",
                                             cell="Capital Wasteland", entity_type="Creature")

    guard_text = " ".join(guard_a).lower()
    merchant_text = " ".join(merchant).lower()
    scientist_text = " ".join(scientist).lower()
    raider_text = " ".join(raider).lower()
    settler_text = " ".join(settler).lower()
    creature_text = " ".join(creature).lower()

    assert any(k in guard_text for k in ("watch", "gate", "raider", "order", "post", "safe"))
    assert "megaton" in guard_text
    assert any(k in merchant_text for k in ("caps", "stock", "caravan", "shelves", "counter", "regular", "salvage"))
    assert any(k in scientist_text for k in ("research", "medic", "stimpak", "radaway", "pre-war", "holotape", "science"))
    assert any(k in raider_text for k in ("guard", "chem", "fence", "score", "regulator", "exit"))
    assert any(k in settler_text for k in ("water", "brahmin", "scrap", "dust", "caps", "pipes", "weather"))
    assert any(k in creature_text for k in ("nest", "burrow", "sting", "hunt", "territory", "instinct", "prey"))
    assert len({guard_a[0], merchant[0], scientist[0], raider[0], settler[0], creature[0]}) == 6

    # Sweep across roles, backgrounds, robots and creatures: every profile is grounded in its location.
    samples = [
        ("Brotherhood Paladin", "Caucasian", "Paladin", "Brotherhood of Steel", "Citadel", "NPC"),
        ("Gob", "Ghoul", "Bartender", "", "Megaton, Moriarty's Saloon", "NPC"),
        ("Talon Company Merc", "Caucasian", "Mercenary", "Talon Company", "Vernon Square", "NPC"),
        ("Confessor Cromwell", "Caucasian", "Preacher", "Children of Atom", "Megaton", "NPC"),
        ("Slaver", "African American", "Slaver", "Paradise Falls", "Paradise Falls", "NPC"),
        ("Scavenger", "Hispanic", "Scavenger", "", "Minefield", "NPC"),
        ("Protectron", "Creature", "Creature", "", "Vault 101", "Creature"),
        ("Feral Ghoul", "Creature", "Creature", "", "Metro Tunnels", "Creature"),
        ("Super Mutant Brute", "Creature", "Creature", "", "Super-Duper Mart", "Creature"),
        ("Mirelurk", "Creature", "Creature", "", "Anacostia Crossing", "Creature"),
    ]
    for name, race, cls, fac, cell, etype in samples:
        summary, goals = dc.build_baseline_personality(
            name, race=race, class_name=cls, faction=fac, cell=cell, entity_type=etype
        )
        combined = f"{summary} {goals}".lower()
        assert summary and goals
        assert "homeless" not in combined
        assert "beg for" not in combined and "begging" not in combined
        assert cell.lower() in combined


def test_without_the_npc_engine_no_rule_is_dropped() -> None:
    """The engine replaces the tone rules with its standard; with the engine off nothing may go missing."""
    library = dc.rule_library(CONFIGS)
    assert "- NO NARRATION IN DIALOGUE: Spoken dialogue only." in library[dc.CORE]
    assert "- Dialogue & Tone: Speak like a living person." in library[dc.CORE]


def test_with_the_npc_engine_its_standard_replaces_the_tone_rules(monkeypatch, npc_engine_off) -> None:
    engine = dc._npc_mind
    if engine is None:
        pytest.skip("the NPC engine is not installed")
    root = Path(__file__).resolve().parents[2]
    # Engine state stays in a temp folder in tests (tests/conftest.py).
    mind = npc_engine_off or engine.configure("fallout3", root, root, "sentient_core")
    monkeypatch.setattr(engine, "_MIND", mind)

    library = dc.rule_library(CONFIGS)
    assert not any("NO NARRATION" in rule or "Dialogue & Tone" in rule for rule in library[dc.CORE])
    assert "- A BRAND NEW RULE: Always applies." in library[dc.CORE]  # rules a player adds always reach NPCs
    prompt = _start().system_prompt
    assert "- Spoken words only: no actions in asterisks or brackets, no lists, no narration" in prompt
    assert "NO NARRATION IN DIALOGUE" not in prompt
