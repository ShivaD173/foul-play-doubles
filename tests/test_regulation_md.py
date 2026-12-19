"""Champions M-D protocol and native engine regressions."""

import sys
from unittest.mock import Mock

import pytest
from poke_engine import State, generate_instructions, monte_carlo_tree_search

from config import FoulPlayConfig, _FoulPlayConfig
from data import pokedex
from data.pkmn_sets import _SmogonSets
from fp.battle import Pokemon
from fp.battle_modifier import boost, form_change, mega, update_ability
from fp.search.poke_engine_helpers import battle_to_poke_engine_state
from tests.test_mega_search_state import battle

FORMAT = "gen9championsvgc2026regmd"
FORMS = [
    ("tatsugiri", "Tatsugiri-Curly-Mega"),
    ("tatsugiridroopy", "Tatsugiri-Droopy-Mega"),
    ("tatsugiristretchy", "Tatsugiri-Stretchy-Mega"),
]


@pytest.fixture(autouse=True)
def md(monkeypatch):
    monkeypatch.setattr(FoulPlayConfig, "pokemon_format", FORMAT + "bo3")


@pytest.mark.parametrize("mode", [FORMAT, FORMAT + "bo3"])
def test_live_neural_config(monkeypatch, mode):
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "run.py",
            "--pokemon-format",
            mode,
            "--neural-checkpoint",
            "model.pt",
            "--websocket-uri",
            "ws://localhost",
            "--ps-username",
            "bot",
            "--ps-password",
            "",
            "--bot-mode",
            "search_ladder",
        ],
    )
    config = _FoulPlayConfig()
    config.configure()
    assert config.pokemon_format == mode


def build(name, ability, item, move="protect"):
    p = Pokemon(name, 50, "timid", (2, 0, 0, 32, 0, 32))
    p.item, p.ability = item, ability
    p.add_move(move)
    return p


def step(state, move, other="none", foe="none"):
    results = generate_instructions(state, move, other, foe, "none")
    assert results
    return state.apply_instructions(results[0])


@pytest.mark.parametrize("name,form", FORMS)
def test_tatsugiri_live_and_native_agree(name, form):
    b = battle()
    mon = build(name, "commander", "tatsugirinite")
    b.user.slot_a.active = mon
    key = form.lower().replace("-", "")
    assert {
        k for k in _SmogonSets._lookup_names_for_pokemon(mon) if k.endswith("mega")
    } == {key}
    state = battle_to_poke_engine_state(b)
    options = monte_carlo_tree_search(state, duration_ms=1).side_one
    assert any(row.move_choice[0] == "protect,mega" for row in options)
    evolved = step(state, "protect,mega")
    slot = evolved.side_one.slot_a
    native = evolved.side_one.pokemon[0]
    assert native.mega_evolved and native.id.lower() == key
    assert native.ability == native.base_ability == "SPECIALORDER"
    assert slot.special_attack_boost == 1
    assert (
        native.attack,
        native.defense,
        native.special_attack,
        native.special_defense,
        native.speed,
    ) == (76, 110, 187, 145, 158)
    reentered = step(step(evolved, "charizard"), key)
    assert reentered.side_one.slot_a.special_attack_boost == 1
    assert reentered.side_one.pokemon[0].ability == "SPECIALORDER"

    b.opponent.slot_a.active = build(name, "commander", "tatsugirinite")
    form_change(b, f"|detailschange|p2a: Tatsugiri|{form}, L50, M".split("|"))
    mega(b, "|-mega|p2a: Tatsugiri|Tatsugiri|Tatsugirinite".split("|"))
    assert b.opponent.slot_a.active.ability == "specialorder"
    update_ability(b, "|-ability|p2a: Tatsugiri|Special Order|boost".split("|"))
    boost(b, "|-boost|p2a: Tatsugiri|spa|1".split("|"))
    live = State.from_string(battle_to_poke_engine_state(b).to_string()).side_two
    assert live.pokemon[0].id == native.id
    assert live.pokemon[0].ability == native.ability
    assert live.slot_a.special_attack_boost == 1


def test_startup_rejects_unpatched_engine(monkeypatch):
    from fp.search import poke_engine_helpers as helpers

    helpers.check_md_engine()
    constructor = helpers.PokeEnginePokemon

    def old_engine(**kwargs):
        if "item" in kwargs:
            kwargs["item"] = "unknownitem"
        return constructor(**kwargs)

    monkeypatch.setattr(helpers, "PokeEnginePokemon", old_engine)
    with pytest.raises(RuntimeError, match="make neural"):
        helpers.check_md_engine()


def test_special_order_respects_cap_and_mirror_herb():
    b = battle()
    b.user.slot_a.active = mon = build("tatsugiri", "stormdrain", "tatsugirinite")
    b.opponent.slot_a.active.item = "mirrorherb"
    after = step(battle_to_poke_engine_state(b), "protect,mega")
    assert after.side_two.slot_a.special_attack_boost == 1
    assert after.side_two.slot_a.attack_boost == 0
    assert after.side_two.pokemon[0].item == "NONE"
    mon.boosts["special-attack"] = 6
    after = step(battle_to_poke_engine_state(b), "protect,mega")
    assert after.side_one.slot_a.special_attack_boost == 6
    assert after.side_two.slot_a.special_attack_boost == 0


@pytest.mark.parametrize(
    "name,item,expected",
    [
        ("heatran", "heatranite", "heatranmega"),
        ("latias", "latiasite", "latiasmega"),
        ("latios", "latiosite", "latiosmega"),
        ("greninjabond", "greninjite", "greninjamega"),
        ("meowsticf", "meowsticite", "meowsticfmega"),
        ("meowstic", "meowsticite", "meowsticmmega"),
    ],
)
def test_mega_forms(name, item, expected):
    b = battle()
    b.user.slot_a.active = build(name, "none", item)
    after = step(battle_to_poke_engine_state(b), "protect,mega")
    mon = after.side_one.pokemon[0]
    assert mon.id.lower() == expected
    assert mon.base_ability.lower() == pokedex[expected]["abilities"][
        "0"
    ].lower().replace(" ", "")


def test_commander_is_not_a_target_and_blocks_mega_and_switch():
    b = battle()
    b.user.slot_a.active = t = build("tatsugiri", "commander", "tatsugirinite")
    b.user.slot_b.active = d = build("dondozo", "unaware", "none", "orderup")
    t.volatile_statuses.append("commanding")
    d.volatile_statuses.append("commanded")
    state = battle_to_poke_engine_state(b)
    choices = monte_carlo_tree_search(state, duration_ms=1).side_one
    assert choices and all(
        row.move_choice[0] == "No Move" and "switch" not in row.move_choice[1]
        for row in choices
    )
    after = step(state, "none", "none", "tackle,1,a")
    assert after.side_one.pokemon[0].hp == t.hp
    assert after.side_one.pokemon[1].hp < d.hp
    assert step(state, "none", "orderup,2,a").side_one.slot_b.attack_boost == 1
    t.hp = 0
    assert (
        step(
            battle_to_poke_engine_state(b), "none", "orderup,2,a"
        ).side_one.slot_b.attack_boost
        == 0
    )


def test_missing_first_usage_report(monkeypatch, tmp_path):
    monkeypatch.setattr("data.pkmn_sets.SMOGON_CACHE_DIR", tmp_path)
    monkeypatch.setattr(
        "data.pkmn_sets.requests.get", Mock(return_value=Mock(status_code=404))
    )
    sets = _SmogonSets()
    b = battle()
    b.opponent.reserve = [build("tatsugiri", "commander", "tatsugirinite")]
    sets.initialize(FORMAT + "bo3", b)
    assert sum(sets.get_random_spread(b.opponent.reserve[0]).evs) <= 66
    assert not list(tmp_path.iterdir())


def test_md_dex_matches_showdown():
    import json
    import os
    from pathlib import Path
    import subprocess

    sim = os.environ.get("SHOWDOWN_MD_SIM")
    if not sim:
        pytest.skip("Set SHOWDOWN_MD_SIM to the M-D Showdown dist/sim")
    fp_neural = pytest.importorskip("fp_neural")
    import numpy as np

    reference = json.loads(
        subprocess.check_output(
            ["node", Path(__file__).with_name("regulation_md_reference.cjs"), sim]
        )
    )
    b = battle()

    def evaluate(field, ids, features, history, actions, players):
        return np.ones(len(players) + len(actions) // 5, dtype=np.float32)

    # Verify input vocabulary separately from the mechanics of Mega Evolution.
    for name, ability, item in reference["species"]:
        b.user.slot_a.active = build(name, ability, item or "none")
        state = battle_to_poke_engine_state(b)
        fp_neural.search([state.to_string()], evaluate, iterations=1, milliseconds=0)
    for item in reference["items"]:
        b.user.slot_a.active = build("tatsugiri", "stormdrain", item)
        state = battle_to_poke_engine_state(b)
        encoded = State.from_string(state.to_string())
        assert encoded.side_one.pokemon[0].item.lower() == item
        fp_neural.search([encoded.to_string()], evaluate, iterations=1, milliseconds=0)
    for form in reference["megas"]:
        name = form["name"]
        b.user.slot_a.active = build(form["base"], form["original"], form["item"])
        state = battle_to_poke_engine_state(b)
        native = step(state, "protect,mega").side_one.pokemon[0]
        assert native.mega_evolved and native.id.lower() == name
        assert native.base_ability.lower() == form["ability"], name
        assert pokedex[name]["weightkg"] == form["weight"], name
        hp, atk, defense, spa, spd, speed = form["stats"]
        assert [
            native.maxhp,
            native.attack,
            native.defense,
            native.special_attack,
            native.special_defense,
            native.speed,
        ] == [
            hp + 77,
            (atk + 20) * 9 // 10,
            defense + 20,
            spa + 52,
            spd + 20,
            (speed + 52) * 11 // 10,
        ], name


def test_costar_copies_ally_stages_live_and_on_switch_in():
    from fp.battle_modifier import copy_boost

    b = battle()
    b.user.slot_a.active = build("dondozo", "unaware", "none")
    b.user.slot_a.active.boosts.update({"attack": 2, "speed": -1})
    b.user.reserve[0] = build("flamigo", "costar", "none")
    after = step(battle_to_poke_engine_state(b), "none", "flamigo")
    assert after.side_one.slot_b.attack_boost == 2
    assert after.side_one.slot_b.speed_boost == -1

    b.user.slot_b.active = b.user.reserve[0]
    copy_boost(
        b, "|-copyboost|p1b: Flamigo|p1a: Dondozo|[from] ability: Costar".split("|")
    )
    b.user.slot_a.active.boosts.clear()
    assert b.user.slot_b.active.boosts["attack"] == 2
    assert b.user.slot_b.active.boosts["speed"] == -1


def test_commander_no_spread_penalty_for_only_target():
    b = battle()
    b.user.slot_a.active = t = build("tatsugiri", "commander", "tatsugirinite")
    b.user.slot_b.active = d = build("dondozo", "unaware", "none")
    b.opponent.slot_a.active = build("sylveon", "pixilate", "none", "hypervoice")
    t.volatile_statuses.append("commanding")
    d.volatile_statuses.append("commanded")
    result = step(battle_to_poke_engine_state(b), "none", "none", "hypervoice")
    assert result.side_one.pokemon[0].hp == t.hp
    assert result.side_one.pokemon[1].hp < d.hp
    t.volatile_statuses.clear()
    t.hp = 0
    control = step(battle_to_poke_engine_state(b), "none", "none", "hypervoice")
    assert result.side_one.pokemon[1].hp == control.side_one.pokemon[1].hp
