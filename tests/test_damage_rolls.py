"""Damage integration tests for the Champions M-D engine and spread filter."""

import json
import os
from pathlib import Path
import subprocess

import pytest
from poke_engine import calculate_damage, generate_instructions

import constants
from config import FoulPlayConfig
from data.pkmn_sets import PokemonSpread, SmogonSets
from fp.battle import LastUsedMove, Pokemon
from fp.battle_modifier import (
    _champions_hp_range,
    _observed_damage_range,
    get_damage_dealt,
    update_dataset_possibilities,
)
from fp.search.poke_engine_helpers import battle_to_poke_engine_state
from tests.test_mega_search_state import battle

GLIDE = ("1", "b", "2", "b", "grassyglide", "none")
VOICE = ("2", "b", "1", "b", "hypervoice", "none")
MOONBLAST = ("2", "b", "1", "b", "moonblast", "none")
REAL = (28, 0, 23, 14, 0, 1)


@pytest.fixture
def matchup(monkeypatch):
    monkeypatch.setattr(
        FoulPlayConfig, "pokemon_format", "gen9championsvgc2026regmdbo3"
    )
    b = battle()
    b.user.slot_a.active = Pokemon("whimsicott", 50)
    b.opponent.slot_a.active = Pokemon("froslass", 50)
    b.user.slot_b.active = r = Pokemon(
        "rillaboom", 50, "adamant", (24, 15, 0, 0, 14, 13)
    )
    b.opponent.slot_b.active = p = Pokemon("primarina", 50, "modest", REAL)
    r.item, r.ability = "assaultvest", "grassysurge"
    p.item, p.ability, p.known_nature = "leftovers", "liquidvoice", "modest"
    r.add_move("grassyglide")
    p.add_move("hypervoice")
    p.add_move("moonblast")
    b.field, b.field_turns_remaining = constants.GRASSY_TERRAIN, 4
    b.weather, b.weather_turns_remaining = constants.SNOW, 3
    return b


def test_blizzard_in_snow_with_rage_powder_or_sand_stream(matchup):
    b = matchup
    b.field, b.field_turns_remaining = None, 0
    b.user.slot_a.active = eleki = Pokemon(
        "regieleki", 50, "modest", (0, 0, 22, 32, 0, 12)
    )
    eleki.item, eleki.ability = "choicespecs", "transistor"
    eleki.add_move("thunderbolt")
    b.user.slot_b.active = lass = Pokemon(
        "froslassmega", 50, "timid", (14, 0, 9, 20, 0, 23)
    )
    lass.is_mega, lass.ability = True, "snowwarning"
    lass.add_move("blizzard")
    b.opponent.slot_a.active = tea = Pokemon(
        "sinistcha", 50, "bold", (32, 0, 4, 0, 30, 0)
    )
    tea.ability = "hospitality"
    tea.add_move("ragepowder")
    b.opponent.slot_b.active = Pokemon("milotic", 50, "modest", (32, 0, 17, 8, 5, 4))
    b.opponent.reserve[0] = sand = Pokemon(
        "tyranitarmega", 50, "jolly", (18, 16, 0, 0, 0, 32)
    )
    sand.is_mega, sand.ability = True, "sandstream"
    state = battle_to_poke_engine_state(b)

    def outcomes(response):
        return generate_instructions(
            state, "thunderbolt,2,b", "blizzard", response, "none"
        )

    branches = outcomes("ragepowder")
    assert sum(x.percentage for x in branches) == pytest.approx(100)
    for branch in branches:
        foes = state.apply_instructions(branch).side_two.pokemon
        assert foes[0].hp == 0
        assert 0 < foes[1].hp < foes[1].maxhp

    hits = sum(
        x.percentage
        for x in outcomes("tyranitarmega")
        if state.apply_instructions(x).side_two.pokemon[2].hp < sand.hp
    )
    assert hits == pytest.approx(70)


def test_terrain_damage_and_maxima_api(matchup):
    state = battle_to_poke_engine_state(matchup)
    assert calculate_damage(state, *GLIDE) == [146, 218]
    assert calculate_damage(state, *GLIDE, critical_hit=False) == [
        122,
        126,
        126,
        128,
        128,
        132,
        132,
        134,
        134,
        138,
        138,
        140,
        140,
        144,
        144,
        146,
    ]
    assert calculate_damage(state, *GLIDE, critical_hit=True) == [
        186,
        186,
        188,
        192,
        192,
        194,
        198,
        200,
        200,
        204,
        206,
        210,
        210,
        212,
        216,
        218,
    ]
    assert (
        calculate_damage(state, *GLIDE[:4], "seismictoss", "none", critical_hit=False)
        == [50] * 16
    )


def test_rolls_that_exactly_reach_target_hp_count_as_kos(matchup):
    matchup.opponent.slot_b.active.hp = 134
    state = battle_to_poke_engine_state(matchup)
    outcomes = generate_instructions(state, "none", "grassyglide,2,b", "none", "none")
    ko = sum(
        outcome.percentage
        for outcome in outcomes
        if state.apply_instructions(outcome).side_two.pokemon[1].hp == 0
    )
    assert ko == 100 * 9 / 16
    assert sum(outcome.percentage for outcome in outcomes) == 100


def test_own_hp_uses_exact_loss_and_recognizes_overkill(matchup):
    def damage(condition):
        (hit,) = get_damage_dealt(
            matchup,
            "|move|p2b: Primarina|Moonblast|p1b: Rillaboom".split("|"),
            ["|-damage|p1b: Rillaboom|" + condition],
        )
        return _observed_damage_range(hit, 199, False)

    assert damage("135/199") == (64, 64)
    matchup.user.slot_b.active.hp = 64
    assert damage("0 fnt") == (64, float("inf"))


def test_champions_hp_range_inverts_display():
    for max_hp in (101, 175, 183, 256):
        for percent in range(101):
            values = [
                hp
                for hp in range(max_hp + 1)
                if (max(1, 100 * hp // max_hp) if hp else 0) == percent
            ]
            assert _champions_hp_range(percent, max_hp) == (min(values), max(values))


@pytest.mark.parametrize("end, expected", [(7, True), (4, False), (0, True)])
def test_filter_uses_discrete_rolls_and_capped_knockouts(
    matchup, monkeypatch, end, expected
):
    b = matchup
    prim = b.opponent.slot_b.active
    prim.hp = prim.max_hp * 0.75
    b.user.slot_b.last_used_move = LastUsedMove("rillaboom", "grassyglide", 4)
    condition = f"{end}/100" if end else "0 fnt"
    (dd,) = get_damage_dealt(
        b,
        "|move|p1b: Rillaboom|Grassy Glide|p2b: Primarina".split("|"),
        ["|-damage|p2b: Primarina|" + condition],
    )
    if end == 7:
        assert _observed_damage_range(dd, 183, True) == (124, 126)
    if end == 4:
        # 129-131 HP is inside the endpoints but between reachable rolls.
        assert _observed_damage_range(dd, 183, True) == (129, 131)
    spread = PokemonSpread("modest", REAL, 1)
    offensive = PokemonSpread("modest", (20, 0, 0, 25, 1, 19), 1)
    alternate = PokemonSpread("modest", (22, 0, 24, 4, 0, 16), 1)
    pool = [spread, offensive, alternate]
    monkeypatch.setattr(SmogonSets, "pkmn_sets", {"primarina": pool})
    update_dataset_possibilities(b, dd, "damage_received")
    assert (spread in pool) == expected
    assert (offensive in pool) == (end == 0)
    assert (alternate in pool) == (end != 7)


@pytest.mark.skipif(
    not os.environ.get("SHOWDOWN_MD_SIM"), reason="Optional Showdown reference"
)
def test_compare_champions_rolls(matchup):
    reference = json.loads(
        subprocess.check_output(
            [
                "node",
                Path(__file__).with_name("damage_reference.cjs"),
                os.environ["SHOWDOWN_MD_SIM"],
            ],
            timeout=20,
        )
    )
    b = matchup
    r = b.user.slot_b.active
    p = b.opponent.slot_b.active

    def compare(label, move):
        state = battle_to_poke_engine_state(b)
        for crit in [False, True]:
            assert (
                calculate_damage(state, *move, critical_hit=crit)
                == reference[label][crit]
            ), (label, crit)

    compare("glide", GLIDE)
    compare("voice", VOICE)
    compare("moonblast", MOONBLAST)
    b.weather = constants.RAIN
    compare("rain", VOICE)
    b.opponent.side_conditions[constants.REFLECT] = 5
    compare("reflect", GLIDE)
    r.item = "lifeorb"
    compare("orb", GLIDE)
    r.boosts[constants.ATTACK] = -1
    p.boosts[constants.DEFENSE] = 1
    compare("stages", GLIDE)
