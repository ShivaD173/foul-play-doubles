import pytest

from config import FoulPlayConfig
from data.pkmn_sets import PokemonSpread, _SmogonSets
from fp.battle import Battle, Pokemon, StatRange
from fp.battle_modifier import heal_or_damage, switch, update_speed_range
from fp.search.poke_engine_helpers import pokemon_to_poke_engine_pkmn


@pytest.fixture
def champions(monkeypatch):
    monkeypatch.setattr(
        FoulPlayConfig, "pokemon_format", "gen9championsvgc2026regmcbo3"
    )


def test_champions_spread_filter_and_native_stats(champions):
    p = Pokemon("pawmot", 50)
    p.add_move("doubleshock")
    p.speed_range = StatRange(172, 172)
    spread = PokemonSpread("jolly", (2, 32, 0, 0, 0, 32), 1)
    assert spread.spread_makes_sense(p)
    p.set_spread(spread.nature, spread.evs)
    native = pokemon_to_poke_engine_pkmn(p)
    assert (native.maxhp, native.attack, native.speed) == (147, 167, 172)


def test_revived_mega_loses_paralysis_and_keeps_speed(champions):
    battle = Battle("revival")
    battle.user.name, battle.opponent.name = "p1", "p2"
    gholdengo = Pokemon("gholdengo", 50, "timid", (7, 0, 0, 27, 0, 32))
    mon = Pokemon("froslass", 50, "timid", (2, 0, 0, 32, 0, 32))
    mon.forme_change("Froslass-Mega, L50, F")
    mon.is_mega = True
    mon.nickname = "Froslass"
    mon.status, mon.hp, mon.fainted = "par", 0, True
    battle.opponent.reserve = [mon]
    heal_or_damage(
        battle, "|-heal|p2: Froslass|50/100|[from] move: Revival Blessing".split("|")
    )
    switch(battle, "|switch|p2b: Froslass|Froslass-Mega, L50, F|50/100".split("|"))
    assert battle.opponent.slot_b.active is mon
    assert mon.hp > 0 and not mon.fainted and mon.status is None
    assert mon.is_mega and mon.stats["speed"] == 189
    update_speed_range(battle, mon, gholdengo, other_pkmn_faster_than=False)
    assert mon.speed_range.min == 149


def test_champions_usage_and_fallback_spreads(champions):
    sets = _SmogonSets()
    sets.pkmn_mode = FoulPlayConfig.pokemon_format
    mon = Pokemon("gholdengo", 50)
    mon.item = "lifeorb"
    assert sets._pokemon_set_makes_sense(
        mon, PokemonSpread("timid", (7, 0, 0, 27, 0, 32), 1)
    )
    assert mon.evs == (11,) * 6
    fallback = sets.get_pokemon_from_sets(mon.name)
    assert fallback and all(max(s.evs) <= 32 and sum(s.evs) <= 66 for s in fallback)


def test_regular_gen9_keeps_ev_and_iv_calculation(monkeypatch):
    monkeypatch.setattr(FoulPlayConfig, "pokemon_format", "gen9vgc2025regi")
    p = Pokemon(
        "pawmot", 50, "jolly", (4, 252, 0, 0, 0, 252), ivs=(31, 31, 31, 31, 31, 0)
    )
    assert (p.max_hp, p.stats["attack"], p.stats["speed"]) == (146, 167, 155)
