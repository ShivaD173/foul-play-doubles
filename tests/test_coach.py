import asyncio
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from poke_engine import MctsResult, MctsSideResult

from config import FoulPlayConfig, SaveReplay, _FoulPlayConfig
from fp import coach, run_battle
from fp.battle import Battle
from fp.search import main
from tests.test_open_team_sheets import sheet
from tests.test_own_team_knowledge import request


@pytest.mark.parametrize("flag", ["--coach", "--advice", None])
def test_coach_is_opt_in(monkeypatch, flag):
    args = [
        "run.py",
        "--websocket-uri",
        "ws://localhost",
        "--ps-username",
        "Bot",
        "--ps-password",
        "",
        "--bot-mode",
        "search_ladder",
        "--pokemon-format",
        "gen9championsvgc2026regmdbo3",
    ]
    if flag:
        args.append(flag)
    monkeypatch.setattr(sys, "argv", args)
    config = _FoulPlayConfig()
    config.configure()
    assert config.coach == bool(flag)
    assert config.log_level == ("WARNING" if flag else "DEBUG")


def results(*actions):
    rows = [MctsSideResult(pair, 0.0, visits) for pair, visits in actions]
    return [(MctsResult(rows, [], sum(row.visits for row in rows)), 1.0, 0)]


def test_preview_sums_both_lead_orders(monkeypatch, capsys):
    battle = Battle("battle-test")
    battle.team_preview = True
    battle.user.reserve = [
        SimpleNamespace(name=name)
        for name in (
            "whimsicott",
            "regidrago",
            "rillaboom",
            "gholdengo",
            "raichu",
            "arcanine",
        )
    ]
    monkeypatch.setattr(
        main,
        "search_team_preview",
        Mock(
            return_value=results(
                (("whimsicott,raichu", "regidrago,arcanine"), 100),
                (("regidrago,raichu", "whimsicott,arcanine"), 90),
            )
        ),
    )
    asyncio.run(coach.advise(battle))
    assert capsys.readouterr().out.splitlines()[1:] == [
        "  100.00%  Lead Whimsicott + Regidrago  |  Bring Rillaboom + Gholdengo in back"
    ]


def test_preview_shows_other_leads_even_with_one_eligible_lineup(monkeypatch, capsys):
    battle = Battle("battle-test")
    battle.team_preview = True
    battle.user.reserve = [
        SimpleNamespace(name=n)
        for n in (
            "froslass",
            "regieleki",
            "primarina",
            "sneasler",
            "farigiraf",
            "incineroar",
        )
    ]
    sample = results(
        (("froslass,primarina", "regieleki,farigiraf"), 100),
        (("froslass,primarina", "regieleki,sneasler"), 65),
        (("sneasler,froslass", "primarina,farigiraf"), 45),
        (("regieleki,froslass", "sneasler,primarina"), 40),
        (("sneasler,farigiraf", "regieleki,incineroar"), 30),
        (("incineroar,primarina", "farigiraf,regieleki"), 20),
        (("sneasler,primarina", "farigiraf,incineroar"), 0),
    )
    monkeypatch.setattr(main, "search_team_preview", Mock(return_value=sample))
    asyncio.run(coach.advise(battle))
    policy, alternatives = capsys.readouterr().out.split("Other leads |")
    assert "100.00%  Lead Froslass + Regieleki" in policy
    assert "Lead Froslass" not in alternatives
    assert "MCTS visit share" in alternatives
    assert alternatives.splitlines()[1:] == [
        "   23.33%  Lead Regieleki + Sneasler  |  Bring Farigiraf + Incineroar in back",
        "   15.00%  Lead Sneasler + Primarina  |  Bring Regieleki + Incineroar in back",
        "    6.67%  Lead Incineroar + Farigiraf  |  Bring Froslass + Sneasler in back",
    ]


def test_preview_reranks_unique_lineups_before_cutoff():
    first = ("whimsicott,raichu", "regidrago,arcanine")
    different_back = ("whimsicott,raichu", "regidrago,gholdengo")
    different_leads = ("whimsicott,raichu", "rillaboom,arcanine")
    grouped = coach._group_preview(
        [
            (different_back, 0.28),
            (first, 0.25),
            (different_leads, 0.20),
            (("whimsicott,arcanine", "regidrago,raichu"), 0.15),
            (("regidrago,arcanine", "whimsicott,raichu"), 0.12),
        ]
    )
    assert grouped == [(first, 0.52), (different_back, 0.28), (different_leads, 0.20)]


def test_manual_battle_uses_actual_team_and_never_sends_choices(monkeypatch, capsys):
    battle = Battle("battle-test")
    battle.generation = "gen9"
    battle.user.name, battle.opponent.name = "p1", "p2"
    preview = request()
    # Leave the recommended leads on the bench or at home.
    team = preview["side"]["pokemon"]
    brought = [team[i].copy() for i in (0, 2, 4, 5)]
    brought[1]["active"] = True
    turn = dict(
        rqid=2,
        side={"pokemon": brought},
        active=[{"moves": [{"id": m} for m in p["moves"]]} for p in brought[:2]],
    )
    turn["active"][0]["canMegaEvo"] = True
    replacement = dict(rqid=4, forceSwitch=[False, True], side={"pokemon": brought})

    def message(req):
        return ">battle-test\n|request|" + json.dumps(req)

    messages = [
        message(preview),
        ">battle-test\n|switch|p1a: Sparky|Raichu, L50|135/135\n"
        "|switch|p1b: Arcanine|Arcanine, L50|100/100\n"
        "|switch|p2a: Pawmot|Pawmot, L50|100/100\n"
        "|switch|p2b: Gholdengo|Gholdengo, L50|100/100\n|turn|1",
        message(turn),
        ">battle-test\n|error|[Invalid choice] Invalid target",
        message({"rqid": 3, "wait": True}),
        ">battle-test\n|faint|p1b: Arcanine",
    ]
    brought[1]["condition"] = "0 fnt"
    messages.extend([message(replacement), ">battle-test\n|win|Bot"])
    # The player waits for each report before sending their choice.
    incoming = asyncio.Queue()
    incoming.put_nowait(messages[0])
    turns = iter([messages[1:3], messages[3:-1], messages[-1:]])

    def show_advice(*args, **kwargs):
        print(*args, **kwargs)
        for frame in next(turns):
            incoming.put_nowait(frame)

    monkeypatch.setattr(coach, "print", show_advice, raising=False)
    client = SimpleNamespace(
        receive_message=incoming.get,
        send_message=AsyncMock(),
        leave_battle=AsyncMock(),
    )
    monkeypatch.setattr(FoulPlayConfig, "coach", True)
    monkeypatch.setattr(FoulPlayConfig, "save_replay", SaveReplay.never, raising=False)
    monkeypatch.setattr(FoulPlayConfig, "username", "Bot", raising=False)
    msg = ">battle-test\n|clearpoke|\n|showteam|p2|" + sheet()
    monkeypatch.setattr(
        run_battle, "start_battle_common", AsyncMock(return_value=(battle, msg))
    )
    for name in ("load_speed_ranges", "save_speed_ranges"):
        monkeypatch.setattr(run_battle.SmogonSets, name, lambda _: None)
    monkeypatch.setattr(
        main,
        "search_team_preview",
        Mock(return_value=results((("gholdengo,raichu", "garchomp,dragonite"), 100))),
    )
    search = Mock(
        side_effect=[
            results(
                (("zapcannon,2,b,mega", "protect"), 100),
                (("switch dragonite", "protect"), 85),
                (("fakeout,2,a", "protect"), 84),
            ),
            results((("No Move", "switch rillaboom"), 100)),
        ]
    )
    monkeypatch.setattr(main, "search_turn", search)
    asyncio.run(
        asyncio.wait_for(
            run_battle.pokemon_battle(
                client, "gen9championsvgc2026regmdbo3", "game-bestof3-test", False, []
            ),
            4,
        )
    )
    client.send_message.assert_not_awaited()
    assert search.call_count == 2
    for call in search.call_args_list:
        user = call.args[0].user
        assert user.slot_a.active.name == "raichu"
        assert user.slot_b.active.name == "arcanine"
        assert {p.name for p in user.reserve} == {"dragonite", "rillaboom"}
    assert not battle.user.slot_a.last_selected_move.move
    assert not battle.user.slot_b.last_selected_move.move
    out = capsys.readouterr().out
    assert "Lead Gholdengo + Garchomp" in out
    assert "Bring Arcanine + Rillaboom in back" in out
    assert "81.76%  Raichu (Mega) → Zap Cannon → Gholdengo (foe 2)" in out
    assert "18.24%  Raichu → switch to Dragonite" in out
    assert "Fake Out" not in out
    assert "Turn 1 (forced switch)" in out
    assert "100.00%  Raichu → pass  |  Arcanine → switch to Rillaboom" in out


@pytest.mark.parametrize("coach", [True, False])
def test_ready_check_is_manual_only_in_coach_mode(monkeypatch, coach):
    import run

    args = [
        "run.py",
        "--websocket-uri",
        "ws://localhost",
        "--ps-username",
        "Bot",
        "--ps-password",
        "",
        "--bot-mode",
        "search_ladder",
        "--pokemon-format",
        "gen9championsvgc2026regmcbo3",
    ]
    monkeypatch.setattr(sys, "argv", args + (["--coach"] if coach else []))
    monkeypatch.setattr(run, "FoulPlayConfig", _FoulPlayConfig())
    monkeypatch.setattr(run, "init_logging", Mock())
    monkeypatch.setattr(run, "apply_mods", Mock())
    monkeypatch.setattr(run, "load_team", Mock(return_value=("team", [], "test")))
    client = AsyncMock()
    client.receive_message.return_value = ">game-bestof3-test\n|init|battle"
    monkeypatch.setattr(run.PSWebsocketClient, "create", AsyncMock(return_value=client))
    games = AsyncMock(side_effect=[("Bot", False, SimpleNamespace()) for _ in range(2)])
    monkeypatch.setattr(run, "pokemon_battle", games)
    asyncio.run(run.run_foul_play())
    assert games.await_count == 2
    client.search_for_match.assert_awaited_once()
    if coach:
        client.send_message.assert_not_awaited()
    else:
        client.send_message.assert_awaited_once_with(
            "game-bestof3-test", ["/msgroom game-bestof3-test,/confirmready"]
        )
