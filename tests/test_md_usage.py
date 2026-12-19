from threading import Event
from time import monotonic
from unittest.mock import Mock

import pytest
import requests

from data import pikalytics
from config import FoulPlayConfig
from data.pkmn_sets import _SmogonSets
from fp.battle import Pokemon
from tests.test_mega_search_state import battle

PAGE = """
<title>Primarina Build: VGC 2026 Champions Reg M-D Moves &amp; Teams | Pikalytics</title>
<div id="dex_spreads_wrapper">
<div class="pokedex-sp-line"><span class="pokedex-sp-stat pokedex-sp-hp"><b>21</b> HP</span>
<span class="pokedex-sp-stat pokedex-sp-def"><b>24</b> Def</span>
<span class="pokedex-sp-stat pokedex-sp-spa"><b>5</b> SpA</span>
<span class="pokedex-sp-stat pokedex-sp-spe"><b>16</b> Spe</span></div>
<div class="pokedex-inline-right">8.8%</div>
</div>
<div id="dex_natures_wrapper">
<div class="pokedex-inline-text-offset">Modest</div>
<div class="pokedex-inline-right">81.6%</div>
<div class="pokedex-inline-text-offset">Quiet</div>
<div class="pokedex-inline-right">10.5%</div>
</div>
"""


def test_ranked_spreads_are_separate_from_nature_usage():
    spreads, natures = pikalytics.parse_usage(PAGE, "primarina")
    assert spreads == pytest.approx({"21,0,24,5,0,16": 0.088})
    assert natures == pytest.approx({"modest": 0.816, "quiet": 0.105})
    assert not pikalytics.parse_usage(PAGE, "sneasler")[0]
    for bad in (
        PAGE.replace("M-D", "M-C"),
        PAGE.replace(">21<", ">22<"),
        PAGE.replace(">21<", ">33<").replace(">24<", ">12<"),
        PAGE.replace("pokedex-sp-def", "pokedex-sp-unknown"),
    ):
        assert not pikalytics.parse_usage(bad, "primarina")[0]


def report(species):
    data = {
        species: {
            "Spreads": {"Timid:2/0/0/32/0/32": 10},
            "Raw count": 10,
            "Teammates": {},
            "Checks and Counters": {},
        }
    }
    response = Mock(status_code=200)
    response.json.return_value = {"data": data}
    return response


def test_preview_downloads_share_one_timeout_and_keep_cached_spreads(
    monkeypatch, tmp_path
):
    monkeypatch.setattr("data.pkmn_sets.SMOGON_CACHE_DIR", tmp_path)
    monkeypatch.setattr(FoulPlayConfig, "search_time_ms", 300, raising=False)
    b = battle()
    b.opponent.reserve = [Pokemon("primarina", 50), Pokemon("froslass", 50)]
    cache = tmp_path / f"pikalytics-{pikalytics.FORMAT}-primarina.json"
    cache.write_text('[{"21,0,24,5,0,16": 0.088}, {"modest": 1.0}]')
    release = Event()

    def slow_report(url, timeout):
        release.wait(3)
        return report("Froslass")

    fetch = Mock(side_effect=slow_report)
    monkeypatch.setattr(requests, "get", fetch)
    sets = _SmogonSets()
    b.preview_started_at = monotonic()
    try:
        sets.initialize(pikalytics.FORMAT, b)
        assert monotonic() - b.preview_started_at < 1
        fetch.assert_called_once()
        assert 0 < fetch.call_args.kwargs["timeout"] <= 0.1
        assert sets.pkmn_sets["primarina"][0].evs == (21, 0, 24, 5, 0, 16)
        assert "froslass" not in sets.pkmn_sets
    finally:
        release.set()


@pytest.mark.parametrize("suffix", ["", "bo3"])
def test_md_usage_priority_and_cached_sheet_change(monkeypatch, tmp_path, suffix):
    monkeypatch.setattr("data.pkmn_sets.SMOGON_CACHE_DIR", tmp_path)
    mode = pikalytics.FORMAT + suffix
    b = battle()
    primary, ranked, older = [
        Pokemon(name, 50) for name in ("regieleki", "primarina", "froslass")
    ]
    b.opponent.reserve = [primary, ranked, older]
    ranked.known_nature = "bold"
    calls = []

    def fetch(url, timeout):
        calls.append(url)
        if url.endswith(mode + "-0.json"):
            return report("Regieleki")
        if url.endswith(mode.replace("regmd", "regmc") + "-0.json"):
            return report("Froslass")
        if url.endswith("/Primarina"):
            return Mock(status_code=200, content=PAGE.encode())
        assert url.endswith("/Froslass")
        raise requests.Timeout()

    monkeypatch.setattr(requests, "get", fetch)
    sets = _SmogonSets()
    sets.initialize(mode, b)
    assert len(calls) == 4
    assert sets.pkmn_sets["regieleki"][0].nature == "timid"
    assert sets.pkmn_sets["froslass"][0].nature == "timid"
    (choice,) = sets.pkmn_sets["primarina"]
    assert choice.nature == "bold"
    assert choice.evs == (21, 0, 24, 5, 0, 16)
    assert choice.count == pytest.approx(0.088)
    b.opponent.reserve = [ranked]
    ranked.known_nature = None
    sets.initialize(mode, b)
    assert len(calls) == 4
    assert {s.nature: s.count for s in sets.pkmn_sets["primarina"]} == pytest.approx(
        {"modest": 0.816 * 0.088, "quiet": 0.105 * 0.088}
    )


def test_unpublished_report_uses_ranked_data_and_refreshes(monkeypatch, tmp_path):
    monkeypatch.setattr("data.pkmn_sets.SMOGON_CACHE_DIR", tmp_path)
    b = battle()
    b.opponent.reserve = [Pokemon("primarina", 50)]
    sets = _SmogonSets()
    get = Mock(
        side_effect=[
            Mock(status_code=404),
            Mock(status_code=404),
            Mock(status_code=200, content=PAGE.encode()),
            Mock(status_code=200, content=PAGE.replace("8.8%", "12%").encode()),
        ]
    )
    monkeypatch.setattr(requests, "get", get)
    sets.initialize(pikalytics.FORMAT, b)
    assert sets.pkmn_sets["primarina"][0].count == pytest.approx(0.816 * 0.088)
    sets.initialize(pikalytics.FORMAT, b)
    assert get.call_count == 3
    monkeypatch.setattr(pikalytics, "time", lambda: float("inf"))
    sets.initialize(pikalytics.FORMAT, b)
    assert sets.pkmn_sets["primarina"][0].count == pytest.approx(0.816 * 0.12)
